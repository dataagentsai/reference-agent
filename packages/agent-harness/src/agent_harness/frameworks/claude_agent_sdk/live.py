"""What one SDK run shares between its hooks, its tools and `run`.

The SDK's loop runs in the `claude` CLI process and calls back into ours through
hooks and an in-process tool server. Those callbacks reach the same `Turn` the
other loop owners use, plus this: how the run must end, if a callback decided it
must, and the calls a hook let through that the tool handler has yet to run.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent_harness.contracts import IdempotencyKey, ToolCall
from agent_harness.frameworks.turn import Turn
from agent_harness.loop.ends import Ended

PREFIX = "mcp__agent__"
"""How the SDK names a tool of the in-process server called `agent`."""


@dataclass
class Live:
    turn: Turn
    ended: Ended | None = None
    """Set by a callback that ends the turn; `run` returns it."""
    raised: Exception | None = None
    """`ApprovalRequested` or `ActionDeclined` from a tool: told as `handed_on`."""
    admitted: list[tuple[ToolCall, IdempotencyKey]] = field(default_factory=list)
    """Calls the pre-tool hook allowed, in the order it saw them, for the handler to run."""

    @property
    def over(self) -> bool:
        return self.ended is not None or self.raised is not None

    def take(self, name: str, arguments: dict[str, object]) -> tuple[ToolCall, IdempotencyKey]:
        for i, (call, _) in enumerate(self.admitted):
            if call.name == name and dict(call.arguments) == arguments:
                return self.admitted.pop(i)
        raise LookupError(f"{name} ran without the pre-tool hook admitting it")


__all__ = ["PREFIX", "Live"]
