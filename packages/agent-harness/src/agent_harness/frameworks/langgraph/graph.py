"""Our ports as a LangGraph graph: the model node, the tools node and the answer node.

    START -> model -> tools -> model ...      the model asked for tools
                  \-> answer -> END           the model is done
                          \-> model           a concern still owed, sent back once

    model         our `LLMClient` through `steps.ask`: deadline, caller, context,
                  cost meter, ceiling, fan-out, oscillation and keys (the `model`
                  and `cost_ledger` ports); `PRE_MODEL` before the call
    tools         the `tool_runtime` port and `PRE_TOOL` / `POST_TOOL` policy over
                  the whole step, as our loop acts: refused calls cost nothing,
                  a stale irreversible call is read again instead (AHC-0107),
                  writes keep their order inside `dispatch`
    answer        `POST_MODEL` policy and the concerns still owed (AHC-0118)
    approval      a tool raises `ApprovalRequested`; the exception leaves the
                  graph and the turn ends `handed_on`. LangGraph's `interrupt` is
                  not used: it needs a checkpointer holding the pending wait, and
                  the wait is the `approval` port's (DBOS or Temporal).

LangGraph holds the transcript (the `messages` channel) and runs the steps.
"""

from __future__ import annotations

from operator import add
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from agent_harness import context as ctx
from agent_harness import policy as pol
from agent_harness import telemetry as tel
from agent_harness.contracts import (
    Message,
    TerminationReason,
    ToolCall,
)
from agent_harness.frameworks import steps
from agent_harness.frameworks.turn import Stopped, Turn
from agent_harness.loop import freshness, plan
from agent_harness.loop.dispatch import dispatch
from agent_harness.loop.ends import CALLER_LEFT, PASS_ON, UNANSWERED, stopped


class State(TypedDict, total=False):
    messages: Annotated[list[Message], add]
    answer: str | None


Run = Runtime[Turn]


def _refuse(t: Turn, verdict: pol.Verdict) -> Stopped:
    reason = TerminationReason.REFUSED
    return Stopped(stopped(t.span, t.trace, reason, pol.SAFE_REPLY, verdict.rule, verdict.reason))


def _latest_user_text(messages: list[Message]) -> str:
    return next((m.content for m in reversed(messages) if m.role == "user"), "")


async def model(state: State, runtime: Run) -> State:
    t, history = runtime.context, state["messages"]
    step = t.trace.steps
    t.trace.steps = step + 1
    await steps.in_time(t)
    with tel.span("agent.step", **{tel.STEP: step, tel.RUN_ID: t.run_id}) as step_span:
        verdict = t.screen.at(
            pol.Position.PRE_MODEL, tuple(t.seen_results), text=_latest_user_text(history)
        )
        if verdict.blocked:
            raise _refuse(t, verdict)
        answered = await steps.ask(t, history, step_span)
        steps.account(t, answered)
        if answered.stop_reason == "length":
            reason = TerminationReason.OUTPUT_LENGTH_REACHED
            raise Stopped(stopped(t.span, t.trace, reason, PASS_ON))
        if answered.wants_tools:
            steps.within_ceiling(t)
            steps.plan_calls(t, answered.tool_calls, step)
    return {"messages": [answered.as_assistant()], "answer": None}


def after_model(state: State) -> str:
    return "tools" if state["messages"][-1].tool_calls else "answer"


async def answer(state: State, runtime: Run) -> State:
    t, reply = runtime.context, state["messages"][-1]
    missing = [c for c, order, names in t.owed if not _dealt_with(t, order, names)]
    if missing and not t.sent_back:
        t.sent_back = True
        note = "Also raised and not yet dealt with: " + "; ".join(missing)
        return {"messages": [Message(role="system", content=note, provenance="operator")]}
    if missing:
        raise Stopped(stopped(t.span, t.trace, TerminationReason.CONCERNS_UNANSWERED, UNANSWERED))
    verdict = t.screen.at(pol.Position.POST_MODEL, tuple(t.seen_results), text=reply.content)
    if verdict.blocked:
        raise _refuse(t, verdict)
    return {"answer": reply.content}


def after_answer(state: State) -> str:
    return "model" if state.get("answer") is None else END


def _dealt_with(t: Turn, order: str, names: tuple[str, ...]) -> bool:
    return any(name in names and order in args for name, args in t.trace.tool_calls)


async def tools(state: State, runtime: Run) -> State:
    t = runtime.context
    planned = [(c, t.minted[c.id]) for c in state["messages"][-1].tool_calls]
    # The tools have not started, and need not start for nobody (AHC-0096).
    if await t.caller_gone():
        raise Stopped(stopped(t.span, t.trace, TerminationReason.CALLER_GONE, CALLER_LEFT))
    held = await freshness.refresh(
        planned,
        fresh=t.fresh,
        registry=t.registry,
        tools=t.tools,
        identity=t.identity,
        run_id=t.run_id,
        iteration=len(t.trace.tool_calls),
        now=t.now(),
        span=t.span,
    )
    if held.messages:
        t.seen_results.extend(held.results)
        return {"messages": list(held.messages)}
    refused = t.screen.permitted(planned, tuple(t.seen_results))
    allowed = [pair for pair in planned if pair[0].id not in refused]
    asked = t.now()
    results = await dispatch(t.tools, allowed, t.identity, t.local_tools, t.registry, t.fan_out)
    answered = dict(zip([c.id for c, _ in allowed], results, strict=True))
    out: list[Message] = []
    for call, _ in planned:
        result = refused.get(call.id) or t.screen.admitted(
            call, answered[call.id], tuple(t.seen_results)
        )
        _record(t, call, result, asked)
        out.append(ctx.tool_message(result, tool_call_id=call.id))
    return {"messages": out}


def _record(t: Turn, call: ToolCall, result: Any, asked: int) -> None:
    """What a result owes the run's record (our loop's `_act`)."""
    if not result.is_error:
        t.keys.settled(plan.signature(call.name, call.arguments))
        row = freshness.key_of(call.arguments)
        if freshness.reads(t.registry, call.name):
            t.fresh.remember(t.registry, call, asked, result.structured)
            t.trace.reads.append((call.name, row))
        else:
            t.trace.effects.append((call.name, row))
    t.seen_results.append(result)


def build() -> Any:
    g = StateGraph(State, context_schema=Turn)
    g.add_node("model", model)
    g.add_node("tools", tools)
    g.add_node("answer", answer)
    g.add_edge(START, "model")
    g.add_conditional_edges("model", after_model, ["tools", "answer"])
    g.add_edge("tools", "model")
    g.add_conditional_edges("answer", after_answer, ["model", END])
    return g.compile()


__all__ = ["State", "build"]
