"""A lazy agent run expressed as Eppect generators with awaited lifecycle events."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, Never
from uuid import uuid4

from eppect import Effect, Exit, fail, for_each

from vega_punk.context_budget import (
    estimate_request_tokens,
    fit_context,
    fixed_request_tokens,
)
from vega_punk.domain import (
    AssistantMessage,
    ContextBudget,
    ContextWindowExceeded,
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
from vega_punk.semantic_compaction import (
    LoadedHistory,
    auto_threshold,
    limit_tool_results,
    projected,
    select_prefix,
    summarize,
    tail_after,
)
from vega_punk.services import (
    AgentRequirements,
    DescribedModel,
    Events,
    EventsKey,
    MessageAdded,
    MessageStarted,
    MessageTextDelta,
    ModelKey,
    ModelLimiter,
    ModelStarted,
    RunFinished,
    RunStarted,
    RunTools,
    StreamingModel,
    ToolFinished,
    ToolsKey,
    ToolStarted,
    emit,
)
from vega_punk.tools import ToolRegistry

type SteeringBoundary = Literal["next_request", "end_turn", "request_limit"]
type TakeSteering = Callable[
    [SteeringBoundary], Effect[tuple[UserMessage, ...], Never, Never]
]


@dataclass(frozen=True, slots=True)
class _State:
    run_id: str
    messages: tuple[Message, ...]
    requests: int = 0
    usage: ModelUsage = ModelUsage()
    call_ids: frozenset[str] = frozenset()


@fn
def run_agent(
    request: RunRequest,
    *,
    run_id: str | None = None,
    take_steering: TakeSteering | None = None,
    prepare: Effect[None] | None = None,
    additional_usage: Callable[[], ModelUsage] | None = None,
    load_history: Effect[LoadedHistory] | None = None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    """Each execution gets fresh identities, conversation state, and a generator."""
    identity = run_id or uuid4().hex
    state = _State(
        identity, request.history + (UserMessage(identity + ":user", request.prompt),)
    )

    def finished(outcome: Exit[RunResult, RunError]) -> Effect[None, Never, EventsKey]:
        return emit(RunFinished(identity, outcome))

    # Effect finalization protects terminal delivery during cancellation.
    run = _run(request, state, take_steering, prepare, load_history)
    if additional_usage is not None:
        run = run.map(
            lambda result: replace(result, usage=result.usage.add(additional_usage()))
        )
    return (yield from run.on_exit(finished))


@fn
def _run(
    request: RunRequest,
    state: _State,
    take_steering: TakeSteering | None,
    prepare: Effect[None] | None,
    load_history: Effect[LoadedHistory] | None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    yield from emit(RunStarted(state.run_id))
    loaded: LoadedHistory | None = None
    if load_history is not None:
        loaded = yield from load_history
        request = replace(request, history=loaded.messages)
        state = replace(state, messages=loaded.messages + state.messages[-1:])
    checkpoint = request.checkpoint
    compaction_requests = 0
    if request.compact_only:
        tail = tail_after(request.history, checkpoint)
        if tail:
            compacted = yield from summarize(
                tail, checkpoint, request, request.max_model_requests, state.run_id, 0
            )
            checkpoint = compacted.checkpoint
            if loaded is not None:
                checkpoint = replace(
                    checkpoint,
                    through_ordinal=loaded.ordinal(checkpoint.through_message_id),
                )
            state = replace(state, usage=compacted.usage, requests=compacted.requests)
        content = (
            checkpoint.summary
            if checkpoint is not None
            else "There is no conversation to compact."
        )
        message = AssistantMessage(uuid4().hex, content)
        yield from emit(MessageAdded(state.run_id, message))
        return RunResult(
            state.run_id,
            state.messages + (message,),
            state.requests,
            content,
            state.usage,
            checkpoint,
            True,
        )
    if prepare is not None:
        yield from prepare
    final_text: str | None = None
    previous_messages: tuple[Message, ...] = ()
    steering_ids: frozenset[str] = frozenset()
    while True:
        at_limit = state.requests + compaction_requests >= request.max_model_requests
        boundary: SteeringBoundary = (
            "end_turn" if final_text is not None else "next_request"
        )
        if at_limit:
            boundary = "request_limit"
        # Poll after a complete assistant/tool group, including a text-only stop.
        steering = (yield from take_steering(boundary)) if take_steering else ()
        if final_text is not None and (at_limit or not steering):
            return RunResult(
                state.run_id,
                state.messages,
                state.requests + compaction_requests,
                final_text,
                state.usage,
                checkpoint,
            )
        if at_limit:
            return (yield from fail(RequestLimitReached(request.max_model_requests)))
        tools = yield from ToolsKey.read()
        history = state.messages + steering
        value = ModelRequest(request.instructions, history, tools.definitions)
        context = None
        force_replace = False
        history_count = len(request.history)
        if request.compaction is not None:
            assert request.context_window_tokens is not None
            budget = request.context_window_tokens - request.output_reserve_tokens
            value = replace(
                value, messages=projected(history, checkpoint, state.run_id)
            )
            threshold = auto_threshold(request)
            original_size = estimate_request_tokens(value)
            if request.compaction.auto and original_size > threshold:
                tail = tail_after(history, checkpoint)
                fixed = fixed_request_tokens(value)
                keep = min(
                    request.compaction.keep_recent_tokens,
                    max(0, threshold - fixed - request.output_reserve_tokens),
                )
                cut = select_prefix(tail, keep)
                if cut:
                    compacted = yield from summarize(
                        tail[:cut],
                        checkpoint,
                        request,
                        request.max_model_requests
                        - state.requests
                        - compaction_requests
                        - 1,
                        state.run_id,
                        state.requests + compaction_requests,
                    )
                    checkpoint = compacted.checkpoint
                    if loaded is not None:
                        checkpoint = replace(
                            checkpoint,
                            through_ordinal=loaded.ordinal(
                                checkpoint.through_message_id
                            ),
                        )
                    compaction_requests += compacted.requests
                    force_replace = True
                    state = replace(state, usage=state.usage.add(compacted.usage))
                    value = replace(
                        value, messages=projected(history, checkpoint, state.run_id)
                    )
            removed = len(history) - len(tail_after(history, checkpoint))
            history_count = max(0, history_count - removed) + int(
                checkpoint is not None
            )
            size = estimate_request_tokens(value)
            if size > budget:
                if not request.compaction.auto:
                    return (yield from fail(ContextWindowExceeded(size, budget)))
                # The newest exchange may contain a single tool result larger than
                # the entire window. Preserve a bounded projection in that case.
                value, shortened = limit_tool_results(value, budget)
                size = estimate_request_tokens(value)
                if size > budget:
                    return (yield from fail(ContextWindowExceeded(size, budget)))
                context = ContextBudget(size, budget, removed, shortened)
            else:
                context = ContextBudget(size, budget, removed)
        elif request.context_window_tokens is not None:
            prepared = fit_context(
                value,
                state.run_id,
                history_count,
                request.context_window_tokens,
                request.output_reserve_tokens,
            )
            if isinstance(prepared, ContextWindowExceeded):
                return (yield from fail(prepared))
            value, history_count, context = prepared
        prefix = 0
        if not force_replace:
            for prior, current in zip(previous_messages, value.messages):
                if prior != current:
                    break
                prefix += 1
        steering_ids = steering_ids.union(message.message_id for message in steering)
        message_id = uuid4().hex
        limiter = yield from ModelLimiter.read()
        if limiter is not None:
            yield from limiter.take()
        model = yield from ModelKey.read()
        yield from emit(
            ModelStarted(
                state.run_id,
                state.requests + compaction_requests + 1,
                value,
                model.request_format if isinstance(model, DescribedModel) else None,
                prefix,
                history_count,
                steering_ids,
                force_replace or prefix < len(previous_messages),
                context,
            )
        )
        previous_messages = value.messages
        events = yield from EventsKey.read()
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
        messages = history + (message,)
        requests = state.requests + 1
        usage = state.usage.add(reply.usage)
        yield from emit(MessageAdded(state.run_id, message))
        final_text = reply.content if reply.finish_reason == "stop" else None
        reads = tools.parallel_reads if isinstance(tools, ToolRegistry) else frozenset()
        results = yield from _batch(state.run_id, message.tool_calls, reads)
        state = _State(
            state.run_id,
            messages + tuple(results),
            requests,
            usage,
            state.call_ids.union(call.call_id for call in message.tool_calls),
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
def _batch(
    run_id: str, calls: tuple[ToolCall, ...], reads: frozenset[str]
) -> Gen[list[ToolResult], Never, ToolsKey | EventsKey]:
    """Overlapping reads may finish out of order. Every other tool is a barrier."""
    results: list[ToolResult] = []
    while (start := len(results)) < len(calls):
        end = start
        while end < len(calls) and calls[end].name in reads:
            end += 1
        if end - start < 2:
            results.append((yield from _execute(run_id, calls[start])))
        else:
            group = yield from for_each(
                calls[start:end], lambda call: _execute(run_id, call), concurrency=4
            )
            results.extend(group)
    return results


@fn
def _execute(
    run_id: str, call: ToolCall
) -> Gen[ToolResult, Never, ToolsKey | EventsKey]:
    yield from emit(ToolStarted(run_id, call))
    tools = yield from ToolsKey.read()
    effect = (
        tools.execute_in_run(call, run_id)
        if isinstance(tools, RunTools)
        else tools.execute(call)
    )
    result = yield from effect
    yield from emit(ToolFinished(run_id, result))
    return result
