"""One turn with the Claude Agent SDK owning the loop: `loop.run`'s signature and ends.

Step 1 of the robustness march (clean-ai-engineering `TODO.md`, T-037). Here the
loop and the model both live in the `claude` CLI, so this is the framework that
supplies the most and hides the most. What runs where:

    model         the SDK's. Our `LLMClient` is not called: the model, its
                  retries, its context trimming and its compaction are the CLI's
                  (hidden). `max_turns` is the step budget; `max_budget_usd` the
                  cost ceiling, from the meter's remaining headroom
    tool_runtime  `tools.server`: our `ToolClient` and local tools as one
                  in-process tool server, the built-in tools off
    policy        `hooks`: PRE_TOOL at `PreToolUse`; PRE_MODEL once before the
                  first prompt and POST_MODEL after the last answer, here
    cost_ledger   the SDK reports tokens and its own dollar total; the run's
                  trace takes both. They are not recorded through our ledger,
                  which would price them by a table the SDK does not use
    approval      a tool raises; the post-tool hook stops the run; `handed_on`

Prior turns reach the SDK as a transcript in the prompt (it cannot be handed a
message list). It runs on the signed-in Claude Code login unless the environment
holds an API key; `HARNESS_CLAUDE_SDK_MODEL` picks the model.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from typing import Any, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    TextBlock,
)

from agent_harness import flow as flw
from agent_harness import policy as pol
from agent_harness import telemetry as tel
from agent_harness.config import Budgets
from agent_harness.contracts import (
    Identity,
    LLMClient,
    LocalTool,
    Message,
    RunId,
    TerminationReason,
    ToolClient,
    ToolUnavailable,
    Usage,
    new_run_id,
)
from agent_harness.cost import Meter
from agent_harness.frameworks.claude_agent_sdk.hooks import hooks as sdk_hooks
from agent_harness.frameworks.claude_agent_sdk.live import PREFIX, Live
from agent_harness.frameworks.claude_agent_sdk.tools import server
from agent_harness.frameworks.turn import Turn
from agent_harness.loop import freshness
from agent_harness.loop.ends import (
    PASS_ON,
    TROUBLE,
    UNANSWERED,
    UNREACHABLE,
    Ended,
    Gone,
    Trace,
    completed,
    failed,
    handed_on,
    stopped,
)
from agent_harness.loop.screen import Screen
from agent_harness.resilience import unit_retries


async def run(
    goal: str,
    *,
    identity: Identity,
    llm: LLMClient,
    tools: ToolClient,
    system_prompt: str,
    budgets: Budgets | None = None,
    run_id: RunId | None = None,
    history: tuple[Message, ...] = (),
    oscillation_threshold: int = 3,
    meter: Meter | None = None,
    local_tools: Mapping[str, LocalTool] | None = None,
    policy_rules: Mapping[pol.Position, tuple[pol.Rule, ...]] | None = None,
    fan_out: int = flw.DEFAULT_FAN_OUT,
    now: Callable[[], int] | None = None,
    fresh_for_s: int | None = None,
    gone: Gone | None = None,
    resumed: tuple[str, ...] = (),
    owed: tuple[tuple[str, str, tuple[str, ...]], ...] = (),
    unreachable: str = UNREACHABLE,
) -> Ended:
    """One task, the SDK's loop taking the steps, until one of `loop.run`'s ends.
    `llm` is accepted and unused: the SDK calls its own model."""
    budgets = budgets or Budgets()
    run_id = run_id or new_run_id()
    trace = Trace()
    attributes = {tel.RUN_ID: run_id, tel.TENANT: identity.customer_id}
    with tel.span("agent.run", **attributes) as span, unit_retries(budgets.max_retries_per_unit):
        try:
            registry = await tools.list_tools(identity)
        except ToolUnavailable as exc:
            return failed(span, trace, unreachable, str(exc))
        local = dict(local_tools or {})
        registry = registry.model_copy(
            update={"tools": (*registry.tools, *(t.spec for t in local.values()))}
        )
        turn = Turn(
            span=span,
            trace=trace,
            identity=identity,
            llm=llm,
            tools=tools,
            registry=registry,
            local_tools=local,
            run_id=run_id,
            system_prompt=system_prompt,
            budgets=budgets,
            meter=meter,
            oscillation_threshold=oscillation_threshold,
            now=now or (lambda: int(time.time())),
            fresh=freshness.Freshness(window_s=fresh_for_s),
            fan_out=fan_out,
            screen=Screen(identity=identity, rules=policy_rules, span=span, registry=registry),
            gone=gone,
            owed=owed,
        )
        turn.started = turn.now()
        earlier = await _resumed(turn, resumed)
        return await _steps(Live(turn), _prompt([*history, *earlier], goal))


async def _resumed(t: Turn, earlier: tuple[str, ...]) -> list[Message]:
    """Rows read in earlier turns, read again before the first ask (AHC-0117)."""
    if not earlier:
        return []
    again = await freshness.resume(
        earlier,
        fresh=t.fresh,
        registry=t.registry,
        tools=t.tools,
        identity=t.identity,
        run_id=t.run_id,
        now=t.now(),
    )
    t.seen_results.extend(again.results)
    return list(again.messages)


def _prompt(history: list[Message], goal: str) -> str:
    """The SDK takes a prompt, not a message list: earlier turns go in as a transcript."""
    if not history:
        return goal
    said = "\n".join(f"[{m.role}] {m.content}" for m in history if m.content)
    return f"Earlier in this conversation:\n{said}\n\nThe customer now says:\n{goal}"


def _options(live: Live) -> ClaudeAgentOptions:
    t = live.turn
    return ClaudeAgentOptions(
        system_prompt=t.system_prompt,
        tools=[],  # the built-in tools off: the model reaches only ours
        mcp_servers={"agent": server(live)},
        allowed_tools=[PREFIX + spec.name for spec in t.registry.tools],
        hooks=cast(Any, sdk_hooks(live)),
        max_turns=t.budgets.max_steps,
        max_budget_usd=float(t.meter.remaining) if t.meter is not None else None,
        setting_sources=[],  # no CLAUDE.md or settings of the machine it runs on
        model=os.environ.get("HARNESS_CLAUDE_SDK_MODEL"),
        cwd=tempfile.gettempdir(),
    )


async def _steps(live: Live, prompt: str) -> Ended:
    t = live.turn
    verdict = t.screen.at(pol.Position.PRE_MODEL, (), text=prompt)
    if verdict.blocked:
        reason = TerminationReason.REFUSED
        return stopped(t.span, t.trace, reason, pol.SAFE_REPLY, verdict.rule, verdict.reason)
    try:
        async with asyncio.timeout(t.budgets.max_turn_seconds):
            answer, result = await _converse(live, prompt)
    except TimeoutError:
        return stopped(t.span, t.trace, TerminationReason.DEADLINE_REACHED, PASS_ON)
    except ClaudeSDKError as exc:
        return failed(t.span, t.trace, TROUBLE, str(exc), TerminationReason.MODEL_UNAVAILABLE)
    return _end(t, live, answer, result)


async def _converse(live: Live, prompt: str) -> tuple[str, ResultMessage | None]:
    """The prompt, and once more if a concern the customer raised is still owed (AHC-0118)."""
    t = live.turn
    async with ClaudeSDKClient(_options(live)) as client:
        answer, result = await _ask(client, t, prompt)
        missing = [] if live.over else _owed(t)
        if missing and not t.sent_back:
            t.sent_back = True
            note = "Also raised and not yet dealt with: " + "; ".join(missing)
            answer, result = await _ask(client, t, note)
    return answer, result


async def _ask(client: ClaudeSDKClient, t: Turn, prompt: str) -> tuple[str, ResultMessage | None]:
    await client.query(prompt)
    answer, result = "", None
    async for message in client.receive_response():
        if isinstance(message, AssistantMessage):
            text = "".join(b.text for b in message.content if isinstance(b, TextBlock))
            answer = text or answer
        elif isinstance(message, ResultMessage):
            result = message
            _account(t, message)
    return answer, result


def _account(t: Turn, result: ResultMessage) -> None:
    """The SDK's own count of tokens and dollars, added to the run's record."""
    usage = result.usage or {}
    t.trace.steps += result.num_turns
    t.trace.usage = Usage(
        input_tokens=t.trace.usage.input_tokens + int(usage.get("input_tokens", 0)),
        output_tokens=t.trace.usage.output_tokens + int(usage.get("output_tokens", 0)),
        cached_input_tokens=t.trace.usage.cached_input_tokens
        + int(usage.get("cache_read_input_tokens", 0)),
    )
    if result.total_cost_usd is not None:
        t.trace.spend_usd += result.total_cost_usd
        t.span.set_attribute(tel.COST_USD, t.trace.spend_usd)


def _owed(t: Turn) -> list[str]:
    return [
        c
        for c, order, names in t.owed
        if not any(n in names and order in args for n, args in t.trace.tool_calls)
    ]


def _end(t: Turn, live: Live, answer: str, result: ResultMessage | None) -> Ended:
    if live.ended is not None:
        return live.ended
    if live.raised is not None:
        return handed_on(t.span, t.trace, cast(Any, live.raised))
    subtype = result.subtype if result is not None else "error"
    if subtype == "error_max_turns":
        return stopped(t.span, t.trace, TerminationReason.STEP_BUDGET_EXHAUSTED, PASS_ON)
    if subtype == "error_max_budget_usd":
        return stopped(t.span, t.trace, TerminationReason.COST_CEILING_REACHED, PASS_ON)
    if result is None or result.is_error:
        detail = "; ".join(result.errors or []) if result is not None else "no result"
        return failed(t.span, t.trace, TROUBLE, detail or "the SDK reported an error")
    if _owed(t):
        return stopped(t.span, t.trace, TerminationReason.CONCERNS_UNANSWERED, UNANSWERED)
    text = answer or result.result or ""
    verdict = t.screen.at(pol.Position.POST_MODEL, tuple(t.seen_results), text=text)
    if verdict.blocked:
        reason = TerminationReason.REFUSED
        return stopped(t.span, t.trace, reason, pol.SAFE_REPLY, verdict.rule, verdict.reason)
    return completed(t.span, t.trace, text)


__all__ = ["run"]
