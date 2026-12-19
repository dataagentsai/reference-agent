"""The `cost_ledger` port under Pydantic AI's loop.

The meter is ours and so is the ledger behind it; where Pydantic AI's loop
reaches them is our `Model.request`, the one place every model call passes, with
the attempt `ResilientLLM` reports. Pydantic AI's own `UsageLimits.cost_limit` is
not used: it would need its price table, and the ceiling is the meter's, checked
between calls as our loop checks it (a single call may overshoot, bounded by
`max_output_tokens`).
"""

from __future__ import annotations

from agent_harness import telemetry as tel
from agent_harness.contracts import ModelResponse, TerminationReason
from agent_harness.frameworks.pydantic_ai.turn import Stopped, Turn
from agent_harness.loop import spend
from agent_harness.loop.ends import PASS_ON, stopped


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


__all__ = ["account", "within_ceiling"]
