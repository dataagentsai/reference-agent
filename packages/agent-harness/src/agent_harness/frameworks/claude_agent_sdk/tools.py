"""Our tool surface as the SDK's in-process tool server: the `tool_runtime` port.

Every tool of the registry (the far end's, MCP behind our own `ToolClient`, and
the agent's local ones, the approval-requesting among them) is one tool of a
server called `agent`; the SDK's built-in tools are switched off, so the model
can reach nothing else. A call runs through our `dispatch` with the key the
pre-tool hook minted, so the far end recognises a retry as it does under our loop.

**An approval ends the turn.** A tool that needs a person raises
`ApprovalRequested` (or `ActionDeclined`); the handler keeps it, tells the model
the action is waiting, and the post-tool hook stops the run. The SDK's own
permission prompts (`can_use_tool`) are not used: the wait is the `approval`
port's, and two places holding one pending approval is a second source of truth.
"""

from __future__ import annotations

from typing import Any, cast

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server

from agent_harness import context as ctx
from agent_harness.contracts import (
    ActionDeclined,
    ApprovalRequested,
    SideEffectClass,
    ToolSpec,
)
from agent_harness.frameworks.claude_agent_sdk.live import Live
from agent_harness.loop import freshness, plan
from agent_harness.loop.dispatch import dispatch


def server(live: Live) -> Any:
    t = live.turn
    return create_sdk_mcp_server("agent", tools=[_tool(live, spec) for spec in t.registry.tools])


def _tool(live: Live, spec: ToolSpec) -> SdkMcpTool[Any]:
    async def handler(arguments: dict[str, Any]) -> dict[str, Any]:
        t = live.turn
        call, key = live.take(spec.name, arguments)
        asked = t.now()
        try:
            (result,) = await dispatch(
                t.tools, [(call, key)], t.identity, t.local_tools, t.registry, 1
            )
        except (ApprovalRequested, ActionDeclined) as raised:
            live.raised = raised
            return {"content": [{"type": "text", "text": "Waiting for a person."}]}
        result = t.screen.admitted(call, result, tuple(t.seen_results))
        if not result.is_error:
            t.keys.settled(plan.signature(call.name, call.arguments))
            row = freshness.key_of(call.arguments)
            if freshness.reads(t.registry, call.name):
                t.fresh.remember(t.registry, call, asked, result.structured)
                t.trace.reads.append((call.name, row))
            else:
                t.trace.effects.append((call.name, row))
        t.seen_results.append(result)
        text = ctx.tool_message(result, tool_call_id=call.id).content
        return {"content": [{"type": "text", "text": text}], "is_error": result.is_error}

    read = spec.side_effect is SideEffectClass.READ
    return SdkMcpTool(
        name=spec.name,
        description=spec.description,
        input_schema=dict(spec.input_schema),
        handler=handler,
        annotations=cast(Any, {"readOnlyHint": True} if read else None),
    )


__all__ = ["server"]
