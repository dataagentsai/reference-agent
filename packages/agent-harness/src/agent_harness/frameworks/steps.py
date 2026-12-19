"""What every framework's loop does around a model call, as our loop does it.

The deadline and the caller leaving, the context assembled and the call through
our `LLMClient`, the cost meter and ceiling, and the fan-out bound, oscillation
and idempotency keys decided before any tool runs. A loop owner calls these from
its own model step; what ends a turn raises `Stopped`.
"""

from __future__ import annotations

from typing import Any

from agent_harness import context as ctx
from agent_harness import telemetry as tel
from agent_harness.contracts import (
    Message,
    ModelMalformed,
    ModelRequest,
    ModelResponse,
    ModelUnavailable,
    TerminationReason,
    ToolCall,
)
from agent_harness.frameworks.turn import Stopped, Turn
from agent_harness.loop import plan, spend
from agent_harness.loop.ends import (
    CALLER_LEFT,
    IN_CIRCLES,
    PASS_ON,
    TROUBLE,
    failed,
    stopped,
)


def account(t: Turn, answered: ModelResponse) -> None:
    """Tokens always; money when a meter is wired; the attempt to the ledger."""
    t.trace.usage, spent, call_cost = spend.account(
        t.trace.usage, answered.usage, meter=t.meter, attempt=answered.attempt
    )
    if spent is not None:
        t.trace.spend_usd = spent
        t.span.set_attribute(tel.COST_CALL_USD, call_cost)
        t.span.set_attribute(tel.COST_USD, spent)


def within_ceiling(t: Turn) -> None:
    """Past the ceiling, no tool the answer asked for runs."""
    if t.meter is not None and t.meter.exceeded:
        reason = TerminationReason.COST_CEILING_REACHED
        raise Stopped(stopped(t.span, t.trace, reason, PASS_ON))


async def in_time(t: Turn) -> None:
    """The deadline, and the caller leaving, which ends a turn as surely (AHC-0096)."""
    if t.now() - t.started > t.budgets.max_turn_seconds:
        raise Stopped(stopped(t.span, t.trace, TerminationReason.DEADLINE_REACHED, PASS_ON))
    if await t.caller_gone():
        raise Stopped(stopped(t.span, t.trace, TerminationReason.CALLER_GONE, CALLER_LEFT))


async def ask(t: Turn, history: list[Message], step_span: Any) -> ModelResponse:
    try:
        built = ctx.assembled(system=t.system_prompt, history=history)
    except ctx.BrokenTranscript as exc:
        raise Stopped(failed(t.span, t.trace, TROUBLE, str(exc))) from exc
    step_span.set_attribute(tel.CONTEXT_CHARS, built.chars)
    step_span.set_attribute(tel.CONTEXT_EXCHANGES, built.exchanges)
    step_span.set_attribute(tel.CONTEXT_TRIMMED, built.trimmed)
    request = ModelRequest(
        messages=built.messages,
        tools=ctx.model_tools(t.registry),
        max_tokens=t.budgets.max_output_tokens,
    )
    try:
        answered = await t.llm.complete(request)
    except ModelUnavailable as exc:
        tel.counters.model_calls.add(1, {"outcome": "unavailable"})
        ended = failed(t.span, t.trace, TROUBLE, str(exc), TerminationReason.MODEL_UNAVAILABLE)
        raise Stopped(ended) from exc
    except ModelMalformed as exc:
        t.trace.malformed += 1
        t.span.set_attribute(tel.MODEL_MALFORMED, t.trace.malformed)
        tel.counters.model_calls.add(1, {"outcome": "malformed"})
        raise Stopped(failed(t.span, t.trace, TROUBLE, exc.reason)) from exc
    tel.counters.model_calls.add(1, {"outcome": "answered"})
    return answered


def plan_calls(t: Turn, calls: tuple[ToolCall, ...], step: int) -> None:
    """Keys and oscillation in the order the model emitted the calls, after the
    fan-out bounds, before anything runs (our loop's `_plan`)."""
    bound = plan.over_fan_out(len(calls), len(t.trace.tool_calls), t.budgets)
    if bound is not None:
        t.span.set_attribute(tel.TOOL_CALL_BOUND, bound)
        reason = TerminationReason.TOOL_CALL_BUDGET_EXHAUSTED
        raise Stopped(stopped(t.span, t.trace, reason, PASS_ON))
    for call in calls:
        made = plan.signature(call.name, call.arguments)
        t.trace.tool_calls.append(made)
        if plan.circling(t.trace.signature_counts(), made, t.oscillation_threshold):
            reason = TerminationReason.OSCILLATION_DETECTED
            raise Stopped(stopped(t.span, t.trace, reason, IN_CIRCLES))
        iteration = len(t.trace.tool_calls)
        t.minted[call.id] = t.keys.mint(made, run_id=t.run_id, step=step, iteration=iteration)


__all__ = ["account", "ask", "in_time", "plan_calls", "within_ceiling"]
