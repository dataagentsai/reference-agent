"""One turn's state, handed to a framework's loop (as Pydantic AI's run dependencies, as
LangGraph's graph context).

The framework holds the transcript; this holds only what it does not: the run's
record (`Trace`), the idempotency keys minted for its tool calls, what the
policy has seen, and the clock and budgets the turn is held to. Nothing here is
a second copy of a message.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from opentelemetry.trace import Span

from agent_harness.config import Budgets
from agent_harness.contracts import (
    IdempotencyKey,
    Identity,
    LLMClient,
    LocalTool,
    RunId,
    ToolClient,
    ToolRegistry,
    ToolResult,
)
from agent_harness.cost import Meter
from agent_harness.loop import freshness, plan
from agent_harness.loop.ends import Ended, Gone, Trace
from agent_harness.loop.screen import Screen


class Stopped(Exception):  # noqa: N818 — a turn that ended, not an error in it
    """A turn ends from inside the framework's loop: raised by a hook, the model
    or a tool, and turned back into the `Ended` it carries around the run."""

    def __init__(self, ended: Ended) -> None:
        super().__init__(ended[0])
        self.ended = ended


@dataclass
class Turn:
    span: Span
    trace: Trace
    identity: Identity
    llm: LLMClient
    tools: ToolClient
    registry: ToolRegistry
    local_tools: dict[str, LocalTool]
    run_id: RunId
    system_prompt: str
    budgets: Budgets
    meter: Meter | None
    oscillation_threshold: int
    now: Callable[[], int]
    fresh: freshness.Freshness
    fan_out: int
    screen: Screen
    gone: Gone | None = None
    owed: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
    started: int = 0
    keys: plan.Keys = field(default_factory=plan.Keys)
    minted: dict[str, IdempotencyKey] = field(default_factory=dict)
    """The key each tool call was given when the model asked for it, by call id."""
    seen_results: list[ToolResult] = field(default_factory=list)
    asked: dict[str, int] = field(default_factory=dict)
    """When each tool call was asked, by call id: a read's freshness is measured from it."""
    sent_back: bool = False

    async def caller_gone(self) -> bool:
        return self.gone is not None and await self.gone()


__all__ = ["Stopped", "Turn"]
