"""A lazy agent run expressed as Eppect generators with awaited lifecycle events."""

from dataclasses import dataclass
from typing import Never
from uuid import uuid4

from eppect import Effect, Exit, fail

from vega_punk.domain import (
    AssistantMessage,
    IncompleteResponse,
    InvalidModelReply,
    Message,
    ModelReply,
    ModelRequest,
    ModelUsage,
    RequestLimitReached,
    RunError,
    RunRequest,
    RunResult,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.effects import Gen, fn
from vega_punk.services import (
    AgentRequirements,
    Events,
    EventsKey,
    MessageAdded,
    MessageStarted,
    MessageTextDelta,
    ModelKey,
    ModelStarted,
    RunFinished,
    RunStarted,
    StreamingModel,
    ToolFinished,
    ToolsKey,
    ToolStarted,
    emit,
)


@dataclass(frozen=True, slots=True)
class _State:
    run_id: str
    messages: tuple[Message, ...]
    requests: int = 0
    usage: ModelUsage = ModelUsage()
    call_ids: frozenset[str] = frozenset()


@fn
def run_agent(
    request: RunRequest, *, run_id: str | None = None
) -> Gen[RunResult, RunError, AgentRequirements]:
    """Each execution gets fresh identities, conversation state, and a generator."""
    identity = run_id or uuid4().hex
    state = _State(
        identity, request.history + (UserMessage(identity + ":user", request.prompt),)
    )

    def finished(outcome: Exit[RunResult, RunError]) -> Effect[None, Never, EventsKey]:
        return emit(RunFinished(identity, outcome))

    # Effect finalization protects terminal delivery during cancellation.
    return (yield from _run(request, state).on_exit(finished))


@fn
def _run(
    request: RunRequest, state: _State
) -> Gen[RunResult, RunError, AgentRequirements]:
    yield from emit(RunStarted(state.run_id))
    while True:
        if state.requests >= request.max_model_requests:
            return (yield from fail(RequestLimitReached(request.max_model_requests)))
        tools = yield from ToolsKey.read()
        value = ModelRequest(request.instructions, state.messages, tools.definitions)
        message_id = uuid4().hex
        yield from emit(ModelStarted(state.run_id, state.requests + 1))
        events = yield from EventsKey.read()
        model = yield from ModelKey.read()
        if isinstance(model, StreamingModel):
            progress = _TextProgress(state.run_id, message_id, events)
            yield from events.emit(MessageStarted(state.run_id, message_id))
            reply = yield from model.stream(value, progress.push)
            if reply.finish_reason != "length" and reply.content != progress.content:
                return (
                    yield from fail(
                        InvalidModelReply("Streamed text differs from completed reply")
                    )
                )
        else:
            reply = yield from model.generate(value)
        error = _validate(request, state, reply)
        if error is not None:
            return (yield from fail(error))
        message = AssistantMessage(message_id, reply.content, reply.tool_calls)
        messages = state.messages + (message,)
        requests = state.requests + 1
        usage = state.usage.add(reply.usage)
        yield from emit(MessageAdded(state.run_id, message))
        if reply.finish_reason == "stop":
            return RunResult(state.run_id, messages, requests, reply.content, usage)
        # Tool order and awaited sinks are the backpressure boundary.
        results: list[ToolResult] = []
        for call in reply.tool_calls:
            results.append((yield from _execute(state.run_id, call)))
        state = _State(
            state.run_id,
            messages + tuple(results),
            requests,
            usage,
            state.call_ids.union(call.call_id for call in reply.tool_calls),
        )


@dataclass
class _TextProgress:
    run_id: str
    message_id: str
    events: Events
    content: str = ""
    offset: int = 0

    @fn
    def push(self, text: str) -> Gen[None]:
        event = MessageTextDelta(self.run_id, self.message_id, self.offset, text)
        yield from self.events.emit(event)
        self.content += text
        self.offset += len(text.encode("utf-8"))


def _validate(
    request: RunRequest, state: _State, reply: ModelReply
) -> InvalidModelReply | IncompleteResponse | None:
    if reply.finish_reason == "length":
        return IncompleteResponse()
    if reply.finish_reason == "stop":
        if reply.tool_calls:
            return InvalidModelReply("A stop reply cannot contain tool calls")
        return None
    if reply.finish_reason != "tool_calls" or not reply.tool_calls:
        return InvalidModelReply("Expected stop or a nonempty tool-call reply")
    if len(reply.tool_calls) > request.max_tool_calls_per_reply:
        return InvalidModelReply("Tool-call batch exceeds the run budget")
    ids = tuple(call.call_id for call in reply.tool_calls)
    if (
        any(not call.call_id or not call.name for call in reply.tool_calls)
        or len(set(ids)) != len(ids)
        or state.call_ids.intersection(ids)
    ):
        return InvalidModelReply(
            "Tool calls require nonempty names and unique run-local IDs"
        )
    return None


@fn
def _execute(
    run_id: str, call: ToolCall
) -> Gen[ToolResult, Never, ToolsKey | EventsKey]:
    yield from emit(ToolStarted(run_id, call))
    tools = yield from ToolsKey.read()
    result = yield from tools.execute(call)
    yield from emit(ToolFinished(run_id, result))
    return result
