"""Our tool surface as a Pydantic AI toolset: the `tool_runtime` port and the approval tools.

The tools are the turn's: the registry listed for this identity before the run
started (MCP behind our own `ToolClient`), plus the agent's local tools, the
approval-requesting ones among them. Every call goes through our `dispatch`
with the key minted when the model asked for it, so the far end recognises a
retry as it does under our loop.

**Writes in order.** A tool that is not a read is `sequential` (a barrier in
Pydantic AI's executor): reads still run together, and no two writes overlap or
reorder, which is the rule `dispatch` keeps.

**An approval ends the turn.** A local tool that needs a person raises
`ApprovalRequested` (or `ActionDeclined`), which leaves Pydantic AI's loop
unchanged and is told by `run` as our loop tells it. Pydantic AI's own deferred
approvals are not used: the wait is our approval workflow's (the `approval`
port, DBOS or Temporal), and two places holding one pending approval is the
second source of truth the measure forbids.

**Freshness** (AHC-0107) is per call here, where our loop checks a whole step:
an irreversible call against a row last read outside its window does not run;
the row is read again and the call is answered with what it now says, so the
model decides again against what is true.
"""

from __future__ import annotations

from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from agent_harness import context as ctx
from agent_harness.contracts import SideEffectClass, TerminationReason, ToolCall, ToolResult
from agent_harness.frameworks.pydantic_ai.turn import Stopped, Turn
from agent_harness.loop import freshness
from agent_harness.loop.dispatch import dispatch
from agent_harness.loop.ends import CALLER_LEFT, stopped

ANY_ARGUMENTS = SchemaValidator(core_schema.dict_schema())
"""Arguments go to the far end as the model wrote them; the far end validates
them, as under our loop, so a bad argument is the far end's answer, not a retry."""


class PortTools(AbstractToolset[Turn]):
    @property
    def id(self) -> str:
        return "agent-harness-tools"

    async def get_tools(self, ctx: RunContext[Turn]) -> dict[str, ToolsetTool[Turn]]:
        return {
            spec.name: ToolsetTool(
                toolset=self,
                tool_def=ToolDefinition(
                    name=spec.name,
                    description=spec.description,
                    parameters_json_schema=dict(spec.input_schema),
                    sequential=spec.side_effect is not SideEffectClass.READ,
                ),
                max_retries=0,
                args_validator=ANY_ARGUMENTS,
            )
            for spec in ctx.deps.registry.tools
        }

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Turn], tool: ToolsetTool[Turn]
    ) -> ToolResult:
        t = ctx.deps
        call = ToolCall(id=ctx.tool_call_id or "", name=name, arguments=tool_args)
        key = t.minted[call.id]
        # The tool has not started, and need not start for nobody (AHC-0096).
        if await t.caller_gone():
            raise Stopped(stopped(t.span, t.trace, TerminationReason.CALLER_GONE, CALLER_LEFT))
        await _fresh_or_reread(t, call, key)
        (result,) = await dispatch(t.tools, [(call, key)], t.identity, t.local_tools, t.registry, 1)
        return result


async def _fresh_or_reread(t: Turn, call: ToolCall, key: Any) -> None:
    held = await freshness.refresh(
        [(call, key)],
        fresh=t.fresh,
        registry=t.registry,
        tools=t.tools,
        identity=t.identity,
        run_id=t.run_id,
        iteration=len(t.trace.tool_calls),
        now=t.now(),
        span=t.span,
    )
    if not held.messages:
        return
    t.seen_results.extend(held.results)
    reread = "\n".join(m.content for m in held.messages if m.role == "tool")
    raise ToolFailed(f"Not done: what it acts on was read again, and now reads:\n{reread}")


def as_context(result: ToolResult, call_id: str) -> str:
    """A result as the model reads it: fenced and labelled (`context.tool_message`)."""
    return ctx.tool_message(result, tool_call_id=call_id).content


__all__ = ["PortTools", "as_context"]
