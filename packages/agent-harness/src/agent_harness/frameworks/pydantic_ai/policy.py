"""The `policy` port under Pydantic AI's loop: our rules at its hooks.

    PRE_MODEL    `before_model_request`: a block ends the turn with the safe reply
    PRE_TOOL     `before_tool_execute`: a block is the call's failed result, the
                 model told why (`ToolFailed`), and the calls beside it unaffected
    POST_TOOL    `after_tool_execute`: a block replaces the result
    POST_MODEL   the run's output validator (`run`): a block ends the turn

The rules and the enforcement (`Screen`, over `policy.enforce`) are ours and
unchanged; only where they are reached is Pydantic AI's. `Record` comes after:
the bookkeeping a result owes our loop's record, and the result rendered as the
model reads it.
"""

from __future__ import annotations

from typing import Any

from pydantic_ai import RunContext
from pydantic_ai import messages as pa
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition

from agent_harness import policy as pol
from agent_harness.contracts import TerminationReason, ToolCall, ToolResult
from agent_harness.frameworks.pydantic_ai.tools import as_context
from agent_harness.frameworks.pydantic_ai.turn import Stopped, Turn
from agent_harness.loop import freshness, plan
from agent_harness.loop.ends import stopped


def _ours(call: pa.ToolCallPart, args: Any) -> ToolCall:
    return ToolCall(id=call.tool_call_id, name=call.tool_name, arguments=dict(args))


def latest_user_text(messages: list[pa.ModelMessage]) -> str:
    """What the customer last said: what a `PRE_MODEL` rule is about."""
    for message in reversed(messages):
        for part in reversed(getattr(message, "parts", [])):
            if isinstance(part, pa.UserPromptPart) and isinstance(part.content, str):
                return part.content
    return ""


def refuse(t: Turn, verdict: pol.Verdict) -> Stopped:
    reason = TerminationReason.REFUSED
    return Stopped(stopped(t.span, t.trace, reason, pol.SAFE_REPLY, verdict.rule, verdict.reason))


class Policy(AbstractCapability[Turn]):
    async def before_model_request(
        self, ctx: RunContext[Turn], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        t = ctx.deps
        text = latest_user_text(request_context.messages)
        verdict = t.screen.at(pol.Position.PRE_MODEL, tuple(t.seen_results), text=text)
        if verdict.blocked:
            raise refuse(t, verdict)
        return request_context

    async def before_tool_execute(
        self, ctx: RunContext[Turn], *, call: pa.ToolCallPart, tool_def: ToolDefinition, args: Any
    ) -> Any:
        t = ctx.deps
        ours = _ours(call, args)
        refused = t.screen.permitted([(ours, t.minted[ours.id])], tuple(t.seen_results))
        if ours.id in refused:
            t.seen_results.append(refused[ours.id])
            raise ToolFailed(as_context(refused[ours.id], ours.id))
        return args

    async def after_tool_execute(
        self,
        ctx: RunContext[Turn],
        *,
        call: pa.ToolCallPart,
        tool_def: ToolDefinition,
        args: Any,
        result: Any,
    ) -> Any:
        t = ctx.deps
        return t.screen.admitted(_ours(call, args), result, tuple(t.seen_results))


class Record(AbstractCapability[Turn]):
    """After policy: what a result owes the run's record (our loop's `_act`)."""

    async def before_tool_execute(
        self, ctx: RunContext[Turn], *, call: pa.ToolCallPart, tool_def: ToolDefinition, args: Any
    ) -> Any:
        # A read is true of some moment between asking and answering; asking is
        # the only bound a freshness window can be measured from (AHC-0107).
        ctx.deps.asked[call.tool_call_id] = ctx.deps.now()
        return args

    async def after_tool_execute(
        self,
        ctx: RunContext[Turn],
        *,
        call: pa.ToolCallPart,
        tool_def: ToolDefinition,
        args: Any,
        result: Any,
    ) -> str:
        t, ours = ctx.deps, _ours(call, args)
        admitted: ToolResult = result
        if not admitted.is_error:
            t.keys.settled(plan.signature(ours.name, ours.arguments))
            row = freshness.key_of(ours.arguments)
            if freshness.reads(t.registry, ours.name):
                asked = t.asked.get(ours.id, t.now())
                t.fresh.remember(t.registry, ours, asked, admitted.structured)
                t.trace.reads.append((ours.name, row))
            else:
                t.trace.effects.append((ours.name, row))
        t.seen_results.append(admitted)
        return as_context(admitted, ours.id)


__all__ = ["Policy", "Record", "latest_user_text", "refuse"]
