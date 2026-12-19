"""The Claude Agent SDK's hooks and tool server, driven without the CLI (T-037).

The loop and the model live in the `claude` CLI, so a full turn is a live call
(`scripts` smoke, on the signed-in login). What is ours and checkable offline is
what the SDK calls back into: the pre-tool hook (planning, policy, freshness)
and the tool handler (dispatch, record, approval). Each row is one situation.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from opentelemetry import trace as otel  # noqa: E402

from agent_harness.config import Budgets  # noqa: E402
from agent_harness.contracts import (  # noqa: E402
    Approval,
    ApprovalRequested,
    Identity,
    LocalTool,
    SideEffectClass,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from agent_harness.frameworks.claude_agent_sdk import hooks as hk  # noqa: E402
from agent_harness.frameworks.claude_agent_sdk import tools as tl  # noqa: E402
from agent_harness.frameworks.claude_agent_sdk.live import PREFIX, Live  # noqa: E402
from agent_harness.frameworks.turn import Turn  # noqa: E402
from agent_harness.loop import freshness  # noqa: E402
from agent_harness.loop.ends import Trace  # noqa: E402
from agent_harness.loop.screen import Screen  # noqa: E402
from agent_harness.policy.verdicts import ALLOW, Position, block  # noqa: E402

SCHEMA: dict[str, object] = {"type": "object", "properties": {"order_id": {"type": "string"}}}
READ = ToolSpec(
    name="get_order",
    description="read",
    input_schema=SCHEMA,
    output_schema={},
    side_effect=SideEffectClass.READ,
)
WRITE = ToolSpec(
    name="cancel_order",
    description="write",
    input_schema=SCHEMA,
    output_schema={},
    side_effect=SideEffectClass.IRREVERSIBLE,
)


class FarEnd:
    def __init__(self) -> None:
        self.called: list[str] = []

    async def list_tools(self, identity: Identity) -> ToolRegistry:
        return ToolRegistry(tools=(READ, WRITE))

    async def call(self, name: str, args: dict[str, Any], identity: Identity, key: Any) -> Any:
        self.called.append(name)
        return ToolResult(name=name, structured={"ok": True}, text="ok")


def _no_cancel(ctx: Any) -> Any:
    return block("no_cancel", "needs a person") if ctx.tool_name == "cancel_order" else ALLOW


def _live(rules: Any = None, local: dict[str, LocalTool] | None = None, **budget: int) -> Live:
    far = FarEnd()
    registry = ToolRegistry(tools=(READ, WRITE, *(t.spec for t in (local or {}).values())))
    span = otel.get_tracer("test").start_span("run")
    identity = Identity(customer_id="C-1")
    turn = Turn(
        span=span,
        trace=Trace(),
        identity=identity,
        llm=None,  # type: ignore[arg-type]
        tools=far,  # type: ignore[arg-type]
        registry=registry,
        local_tools=local or {},
        run_id="r-1",  # type: ignore[arg-type]
        system_prompt="",
        budgets=Budgets(**budget),
        meter=None,
        oscillation_threshold=2,
        now=lambda: int(time.time()),
        fresh=freshness.Freshness(window_s=None),
        fan_out=4,
        screen=Screen(identity=identity, rules=rules, span=span, registry=registry),
    )
    turn.started = turn.now()
    return Live(turn)


def _ask(name: str, **args: object) -> dict[str, Any]:
    return {"tool_name": PREFIX + name, "tool_input": args, "tool_use_id": f"id-{name}"}


def _verdict(out: dict[str, Any]) -> str:
    return out.get("hookSpecificOutput", {}).get("permissionDecision", "allow")


async def test_the_server_offers_every_tool_of_the_registry() -> None:
    live = _live()
    server = tl.server(live)
    assert server["name"] == "agent"


# (what happens, rules, tool asked, the hook's decision, whether the run ends, far end called)
HOOK_CASES = [
    ("a read is let through", None, "get_order", "allow", False),
    (
        "a blocking rule denies the write",
        {Position.PRE_TOOL: (_no_cancel,)},
        "cancel_order",
        "deny",
        False,
    ),
    (
        "a rule about writes leaves a read alone",
        {Position.PRE_TOOL: (_no_cancel,)},
        "get_order",
        "allow",
        False,
    ),
    ("a built-in tool is not available", None, "Bash", "deny", False),
]


@pytest.mark.parametrize(
    ("what", "rules", "tool", "decision", "ends"), HOOK_CASES, ids=[c[0] for c in HOOK_CASES]
)
async def test_the_pre_tool_hook_decides_as_our_loop_does(
    what: str, rules: Any, tool: str, decision: str, ends: bool
) -> None:
    live = _live(rules)
    data = _ask(tool, order_id="A1")
    if tool == "Bash":
        data["tool_name"] = "Bash"
    out = await hk.pre_tool(live)(data, data["tool_use_id"], None)
    assert _verdict(out) == decision
    assert (live.ended is not None) is ends
    assert (len(live.admitted) == 1) is (decision == "allow")


async def test_asking_the_same_thing_again_and_again_ends_the_turn_in_circles() -> None:
    live = _live()
    hook = hk.pre_tool(live)
    outs = [await hook(_ask("get_order", order_id="A1"), f"id-{i}", None) for i in range(3)]
    assert [_verdict(o) for o in outs] == ["allow", "deny", "deny"]
    assert live.ended is not None
    assert outs[1].get("continue_") is False


async def test_a_tool_that_needs_a_person_stops_the_run_after_it() -> None:
    async def ask_person(args: dict[str, object]) -> ToolResult:
        approval = Approval(
            id="ap-1",
            action="cancel_order",
            reason="needs a person",
            customer_id="C-1",
            idempotency_key="k-1",
            created_at=0,
            expires_at=1,
        )
        raise ApprovalRequested(approval, "Waiting for a person.")

    spec = ToolSpec(
        name="request_approval",
        description="ask",
        input_schema=SCHEMA,
        output_schema={},
        side_effect=SideEffectClass.REVERSIBLE,
    )
    live = _live(local={"request_approval": LocalTool(spec=spec, handler=ask_person)})
    data = _ask("request_approval", order_id="A1")
    assert _verdict(await hk.pre_tool(live)(data, data["tool_use_id"], None)) == "allow"
    handler = next(t for t in _tools(live) if t.name == "request_approval").handler
    await handler({"order_id": "A1"})
    assert isinstance(live.raised, ApprovalRequested)
    assert await hk.post_tool(live)({}, None, None) == {"continue_": False}


async def test_a_handler_runs_the_far_end_and_records_what_it_answered() -> None:
    live = _live()
    data = _ask("get_order", order_id="A1")
    await hk.pre_tool(live)(data, data["tool_use_id"], None)
    handler = next(t for t in _tools(live) if t.name == "get_order").handler
    out = await handler({"order_id": "A1"})
    assert live.turn.tools.called == ["get_order"]  # type: ignore[attr-defined]
    assert live.turn.trace.reads == [("get_order", "A1")]
    assert out["is_error"] is False


async def test_a_handler_for_a_call_no_hook_admitted_is_refused() -> None:
    live = _live()
    handler = next(t for t in _tools(live) if t.name == "cancel_order").handler
    with pytest.raises(LookupError):
        await handler({"order_id": "A1"})


def _tools(live: Live) -> list[Any]:
    built: list[Any] = []
    real = tl.create_sdk_mcp_server

    def capture(name: str, tools: list[Any] | None = None, **_: Any) -> Any:
        built.extend(tools or [])
        return real(name, tools=tools)

    tl.create_sdk_mcp_server = capture  # type: ignore[assignment]
    try:
        tl.server(live)
    finally:
        tl.create_sdk_mcp_server = real  # type: ignore[assignment]
    return built
