"""The `policy` port under the SDK's loop: our rules at its hooks, plus the planning.

    PRE_MODEL    once, before the first prompt (`run`): the SDK calls its model
                 inside the CLI, so a rule cannot stand before each later call
    PRE_TOOL     the `PreToolUse` hook: a block is the call's denial, the model
                 told why, and the calls beside it unaffected
    POST_TOOL    inside the tool handler (`tools`), before the result is returned
    POST_MODEL   after the run's last answer (`run`)

`PreToolUse` also does what our loop does between the model's answer and the
tools: the fan-out bound, oscillation, the idempotency key, the caller leaving,
and a stale irreversible call read again instead of run (AHC-0107). A hook that
ends the turn returns `continue: false`, which stops the SDK's loop.
"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import HookMatcher

from agent_harness import context as ctx
from agent_harness import telemetry as tel
from agent_harness.contracts import IdempotencyKey, TerminationReason, ToolCall
from agent_harness.frameworks.claude_agent_sdk.live import PREFIX, Live
from agent_harness.loop import freshness, plan
from agent_harness.loop.ends import CALLER_LEFT, IN_CIRCLES, PASS_ON, Ended, stopped


def _deny(reason: str, *, end: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    if end:
        out["continue_"] = False
    return out


def _end(live: Live, ended: Ended) -> dict[str, Any]:
    live.ended = ended
    return _deny("The turn has ended.", end=True)


async def _planned(live: Live, call: ToolCall) -> Ended | IdempotencyKey:
    """The bounds our loop applies between the model's answer and the tools, then the key."""
    t = live.turn
    if await t.caller_gone():
        return stopped(t.span, t.trace, TerminationReason.CALLER_GONE, CALLER_LEFT)
    bound = plan.over_fan_out(1, len(t.trace.tool_calls), t.budgets)
    if bound is not None:
        t.span.set_attribute(tel.TOOL_CALL_BOUND, bound)
        return stopped(t.span, t.trace, TerminationReason.TOOL_CALL_BUDGET_EXHAUSTED, PASS_ON)
    made = plan.signature(call.name, call.arguments)
    t.trace.tool_calls.append(made)
    if plan.circling(t.trace.signature_counts(), made, t.oscillation_threshold):
        return stopped(t.span, t.trace, TerminationReason.OSCILLATION_DETECTED, IN_CIRCLES)
    return t.keys.mint(made, run_id=t.run_id, step=t.trace.steps, iteration=len(t.trace.tool_calls))


async def _reread(live: Live, call: ToolCall, key: IdempotencyKey) -> str | None:
    """What a stale irreversible call's row now reads, or nothing when none was stale."""
    t = live.turn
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
        return None
    t.seen_results.extend(held.results)
    return "\n".join(m.content for m in held.messages if m.role == "tool")


def pre_tool(live: Live) -> Any:
    async def hook(data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        t = live.turn
        name = str(data["tool_name"])
        if not name.startswith(PREFIX):
            return _deny("That tool is not available.")
        if live.over:
            return _deny("The turn has ended.", end=True)
        call = ToolCall(
            id=str(tool_use_id or data["tool_use_id"]),
            name=name.removeprefix(PREFIX),
            arguments=dict(data["tool_input"]),
        )
        key = await _planned(live, call)
        if isinstance(key, tuple):
            return _end(live, key)
        reread = await _reread(live, call, key)
        if reread is not None:
            return _deny(f"Not done: what it acts on was read again, and now reads:\n{reread}")
        refused = t.screen.permitted([(call, key)], tuple(t.seen_results))
        if call.id in refused:
            t.seen_results.append(refused[call.id])
            return _deny(ctx.tool_message(refused[call.id], tool_call_id=call.id).content)
        live.admitted.append((call, key))
        return {}

    return hook


def post_tool(live: Live) -> Any:
    async def hook(data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        """A tool that asked for a person stops the run here."""
        return {"continue_": False} if live.over else {}

    return hook


def hooks(live: Live) -> dict[str, list[HookMatcher]]:
    return {
        "PreToolUse": [HookMatcher(hooks=[pre_tool(live)])],
        "PostToolUse": [HookMatcher(hooks=[post_tool(live)])],
    }


__all__ = ["hooks"]
