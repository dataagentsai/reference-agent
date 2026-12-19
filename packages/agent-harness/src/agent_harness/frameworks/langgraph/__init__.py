"""One turn with LangGraph's `StateGraph` owning the loop: `loop.run`'s signature and ends.

Step 1 of the robustness march (clean-ai-engineering `TODO.md`, T-036): the same
agent, the loop owner swapped by `--loop langgraph` in the tests. The graph is in
`graph.py`; what runs where is its docstring. The step budget is LangGraph's own
`recursion_limit` (two super-steps per model call: the model, then the tools or
the answer), and reaching it is told as our loop tells it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from langgraph.errors import GraphRecursionError

from agent_harness import context as ctx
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
from agent_harness.frameworks.langgraph.graph import build
from agent_harness.frameworks.turn import Stopped, Turn
from agent_harness.loop import freshness
from agent_harness.loop.ends import (
    PASS_ON,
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
    """One task, LangGraph's graph taking the steps, until one of `loop.run`'s ends."""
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
        messages = [*history, *earlier, ctx.user_message(goal)]
        return await _steps(turn, messages)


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


async def _steps(t: Turn, messages: list[Message]) -> Ended:
    config = {"recursion_limit": 2 * t.budgets.max_steps}
    try:
        done = await build().ainvoke({"messages": messages}, context=t, config=config)
    except Stopped as ended:
        return ended.ended
    except GraphRecursionError:
        return stopped(t.span, t.trace, TerminationReason.STEP_BUDGET_EXHAUSTED, PASS_ON)
    except (ApprovalRequested, ActionDeclined) as raised:
        return handed_on(t.span, t.trace, raised)
    return completed(t.span, t.trace, done["answer"])


__all__ = ["run"]
