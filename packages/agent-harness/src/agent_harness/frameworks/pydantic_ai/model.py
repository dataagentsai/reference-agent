"""Our model client as Pydantic AI's `Model`: the `model` port, where its loop calls it.

A step of Pydantic AI's loop is one `request`. Everything our loop does around a
model call that is not a policy or a cost concern happens here, in the order our
loop does it: the deadline and the caller leaving; the context assembled from the
transcript Pydantic AI holds (`context.assembled`, the same trimming); the call
through our `LLMClient` (so `ResilientLLM`'s retries and breaker stay ours, and
Pydantic AI never retries a model call); then, for an answer that asks for tools,
the cost ceiling, the fan-out bound, oscillation and the idempotency keys, all
decided before any tool runs. A step that must end the turn raises `Stopped`.
"""

from __future__ import annotations

from pydantic_ai import messages as pa
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from agent_harness import context as ctx
from agent_harness import telemetry as tel
from agent_harness.contracts import (
    Message,
    ModelResponse,
    TerminationReason,
    ToolCall,
)
from agent_harness.frameworks import steps
from agent_harness.frameworks.pydantic_ai.turn import Stopped, Turn
from agent_harness.loop.ends import (
    PASS_ON,
    stopped,
)


def from_messages(messages: list[pa.ModelMessage]) -> list[Message]:
    """Pydantic AI's transcript as ours: the inverse of `llm.pydantic_ai.to_messages`.
    A prompt to retry with no tool (an answer sent back) is an operator note, as
    our loop writes one."""
    out: list[Message] = []
    for message in messages:
        if isinstance(message, pa.ModelResponse):
            text = "".join(p.content for p in message.parts if isinstance(p, pa.TextPart))
            calls = tuple(
                ToolCall(id=p.tool_call_id, name=p.tool_name, arguments=p.args_as_dict())
                for p in message.parts
                if isinstance(p, pa.ToolCallPart)
            )
            out.append(Message(role="assistant", content=text, tool_calls=calls))
            continue
        for part in message.parts:
            out.extend(_request_part(part))
    return out


def _request_part(part: pa.ModelRequestPart) -> list[Message]:
    if isinstance(part, pa.UserPromptPart) and isinstance(part.content, str):
        return [ctx.user_message(part.content)]
    if isinstance(part, pa.SystemPromptPart):
        return [Message(role="system", content=part.content)]
    if isinstance(part, pa.ToolReturnPart):
        return [
            Message(
                role="tool",
                content=str(part.content),
                tool_call_id=part.tool_call_id,
                tool_name=part.tool_name,
                provenance="tool",
            )
        ]
    if isinstance(part, pa.RetryPromptPart) and part.tool_name is None:
        return [Message(role="system", content=str(part.content), provenance="operator")]
    if isinstance(part, pa.RetryPromptPart):
        text = part.content if isinstance(part.content, str) else str(part.content)
        return [
            Message(
                role="tool",
                content=text,
                tool_call_id=part.tool_call_id,
                tool_name=part.tool_name,
                provenance="tool",
            )
        ]
    return []


def to_response(answered: ModelResponse) -> pa.ModelResponse:
    parts: list[pa.ModelResponsePart] = [pa.TextPart(answered.text)] if answered.text else []
    parts += [
        pa.ToolCallPart(c.name, dict(c.arguments), tool_call_id=c.id) for c in answered.tool_calls
    ]
    return pa.ModelResponse(
        parts=parts,
        model_name=answered.model,
        usage=RequestUsage(
            input_tokens=answered.usage.input_tokens,
            output_tokens=answered.usage.output_tokens,
            cache_read_tokens=answered.usage.cached_input_tokens,
        ),
        provider_details={"attempt": answered.attempt, "finish_reason": answered.stop_reason},
    )


class PortModel(Model):
    """One `LLMClient`, as the model Pydantic AI's loop calls, bound to one turn."""

    def __init__(self, turn: Turn) -> None:
        super().__init__()
        self.turn = turn

    @property
    def model_name(self) -> str:
        return "llm-client-port"

    @property
    def system(self) -> str:
        return "agent-harness"

    async def request(
        self,
        messages: list[pa.ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> pa.ModelResponse:
        t = self.turn
        step = t.trace.steps
        t.trace.steps = step + 1
        await steps.in_time(t)
        with tel.span("agent.step", **{tel.STEP: step, tel.RUN_ID: t.run_id}) as step_span:
            answered = await steps.ask(t, from_messages(messages), step_span)
            steps.account(t, answered)
            if answered.stop_reason == "length":
                raise Stopped(
                    stopped(t.span, t.trace, TerminationReason.OUTPUT_LENGTH_REACHED, PASS_ON)
                )
            if answered.wants_tools:
                steps.within_ceiling(t)
                steps.plan_calls(t, answered.tool_calls, step)
        return to_response(answered)


__all__ = ["PortModel", "from_messages", "to_response"]
