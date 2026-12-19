"""One turn with Pydantic AI's `Agent` owning the loop: `loop.run`'s signature and ends.

Step 1 of the robustness march (clean-ai-engineering `TODO.md`): the same agent,
the loop owner swapped by configuration (`harness.loop.adapter:
pydantic-ai-agent`). What runs where:

    model         `model.PortModel`: our `LLMClient`, context assembly, the
                  deadline, the fan-out bound, oscillation and the keys
    tool_runtime  `tools.PortTools`: our `ToolClient` and local tools, writes as
                  barriers, freshness per call
    policy        `policy.Policy` at Pydantic AI's hooks; POST_MODEL and the
                  concerns still owed (AHC-0118) in the output validator below
    cost_ledger   `cost`, inside the model call
    approval      an approval tool raises; the turn ends `handed_on`

Pydantic AI holds the transcript and runs the steps. The step budget is its
`UsageLimits.request_limit`; reaching it is told as our loop tells it. What it
offers and is not used, and why, is each module's docstring.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.usage import UsageLimits

from agent_harness import flow as flw
from agent_harness import policy as pol
from agent_harness import telemetry as tel
from agent_harness.config import Budgets
from agent_harness.contracts import (
    ActionDeclined,
    ApprovalRequested,
    Identity,
    LLMClient,
    LocalTool,
    Message,
    RunId,
    TerminationReason,
    ToolClient,
    ToolUnavailable,
    new_run_id,
)
from agent_harness.cost import Meter
from agent_harness.frameworks.pydantic_ai.model import PortModel
from agent_harness.frameworks.pydantic_ai.policy import Policy, Record, refuse
from agent_harness.frameworks.pydantic_ai.tools import PortTools
from agent_harness.frameworks.pydantic_ai.turn import Stopped, Turn
from agent_harness.llm.pydantic_ai import to_messages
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
    """One task, Pydantic AI's loop taking the steps, until one of `loop.run`'s ends."""
    budgets = budgets or Budgets()
    run_id = run_id or new_run_id()
    trace = Trace()
    run_attributes = {tel.RUN_ID: run_id, tel.TENANT: identity.customer_id}
    with (
        tel.span("agent.run", **run_attributes) as run_span,
        unit_retries(budgets.max_retries_per_unit),
    ):
        try:
            registry = await tools.list_tools(identity)
        except ToolUnavailable as exc:
            return failed(run_span, trace, unreachable, str(exc))
        local = dict(local_tools or {})
        registry = registry.model_copy(
            update={"tools": (*registry.tools, *(t.spec for t in local.values()))}
        )
        turn = Turn(
            span=run_span,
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
            screen=Screen(identity=identity, rules=policy_rules, span=run_span, registry=registry),
            gone=gone,
            owed=owed,
        )
        turn.started = turn.now()
        earlier = await _resumed(turn, resumed)
        return await _steps(turn, goal, [*history, *earlier])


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


def _agent(t: Turn) -> Agent[Turn, str]:
    agent: Agent[Turn, str] = Agent(
        PortModel(t),
        deps_type=Turn,
        toolsets=[PortTools()],
        capabilities=[Record(), Policy()],
        # An unknown tool is told to the model, which chooses again (AAC-0051),
        # bounded as under our loop by the step budget, not by a retry count of
        # its own. Our tools never ask for a retry: a refusal is `ToolFailed`.
        retries={"tools": t.budgets.max_steps, "output": 1},
    )

    @agent.output_validator
    def answered(ctx: RunContext[Turn], text: str) -> str:
        """Not done while a concern the customer raised has had nothing done about
        it (AHC-0118, T-093): sent back once, then a person takes it. Then the
        reply passes the output guardrail or is replaced."""
        missing = [c for c, order, names in t.owed if not _dealt_with(t, order, names)]
        if missing and not t.sent_back:
            t.sent_back = True
            raise ModelRetry("Also raised and not yet dealt with: " + "; ".join(missing))
        if missing:
            raise Stopped(
                stopped(t.span, t.trace, TerminationReason.CONCERNS_UNANSWERED, UNANSWERED)
            )
        verdict = t.screen.at(pol.Position.POST_MODEL, tuple(t.seen_results), text=text)
        if verdict.blocked:
            raise refuse(t, verdict)
        return text

    return agent


def _dealt_with(t: Turn, order: str, names: tuple[str, ...]) -> bool:
    return any(name in names and order in args for name, args in t.trace.tool_calls)


async def _steps(t: Turn, goal: str, history: list[Message]) -> Ended:
    limits = UsageLimits(request_limit=t.budgets.max_steps)
    try:
        result = await _agent(t).run(
            goal, message_history=to_messages(history) or None, deps=t, usage_limits=limits
        )
    except Stopped as ended:
        return ended.ended
    except UsageLimitExceeded:
        return stopped(t.span, t.trace, TerminationReason.STEP_BUDGET_EXHAUSTED, PASS_ON)
    except (ApprovalRequested, ActionDeclined) as raised:
        return handed_on(t.span, t.trace, raised)
    except UnexpectedModelBehavior as exc:
        return failed(t.span, t.trace, TROUBLE, str(exc))
    return completed(t.span, t.trace, result.output)


__all__ = ["run"]
