"""A lazy agent run expressed as Eppect generators with awaited lifecycle events."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, Never
from uuid import uuid4

from eppect import (
    Effect,
    Err,
    Exit,
    ExitSuccess,
    Result,
    fail,
    for_each,
    from_awaitable,
)

if TYPE_CHECKING:
    from vega_punk.extension_tools import Actions

from vega_punk.context_budget import (
    estimate_request_tokens,
    fit_context,
    fixed_request_tokens,
)
from vega_punk.domain import (
    AssistantMessage,
    CompactionCheckpoint,
    ContextBudget,
    ContextWindowExceeded,
    HookError,
    IncompleteResponse,
    InvalidModelReply,
    Message,
    ModelError,
    ModelReply,
    ModelRequest,
    ModelUsage,
    RequestLimitReached,
    RunError,
    RunRequest,
    RunResult,
    ToolCall,
    ToolDefinition,
    ToolResult,
    UserMessage,
)
from vega_punk.effects import Gen, fn
from vega_punk.semantic_compaction import (
    Compacted,
    LoadedHistory,
    auto_threshold,
    limit_tool_results,
    projected,
    select_prefix,
    summarize,
    summary_messages,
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
    actions: Actions | None = None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    """Each execution gets fresh identities, conversation state, and a generator."""
    identity = run_id or uuid4().hex
    state = _State(
        identity,
        request.history
        + (UserMessage(identity + ":user", request.prompt, images=request.images),),
    )

    @fn
    def finished(outcome: Exit[RunResult, RunError]) -> Gen[None, Never, EventsKey]:
        if actions:
            status = (
                "completed"
                if isinstance(outcome, ExitSuccess)
                else "cancelled"
                if outcome.cause.has_interrupts_only
                else "failed"
            )
            yield from from_awaitable(lambda: actions.finish(status))
        yield from emit(RunFinished(identity, outcome))

    # Effect finalization protects terminal delivery during cancellation.
    run = _run(request, state, take_steering, prepare, load_history, actions)
    if additional_usage is not None:
        run = run.map(
            lambda result: replace(result, usage=result.usage.add(additional_usage()))
        )
    return (yield from run.on_exit(finished))


@fn
def _manual_compaction(
    request: RunRequest,
    state: _State,
    loaded: LoadedHistory | None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    checkpoint = request.checkpoint
    tail = tail_after(request.history, checkpoint)
    if tail:
        compacted = yield from summarize(
            tail, checkpoint, request, request.max_model_requests, state.run_id, 0
        )
        if loaded is not None:
            compacted = loaded.stamp(compacted)
        checkpoint = compacted.checkpoint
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
        compact_only=True,
    )


@dataclass(frozen=True, slots=True)
class _Prepared:
    value: ModelRequest
    history_count: int
    context: ContextBudget | None
    checkpoint: CompactionCheckpoint | None
    compacted: Compacted | None


@fn
def _prepare_request(
    request: RunRequest,
    state: _State,
    history: tuple[Message, ...],
    tools: tuple[ToolDefinition, ...],
    checkpoint: CompactionCheckpoint | None,
    loaded: LoadedHistory | None,
    *,
    recovery: bool,
) -> Gen[_Prepared, RunError, AgentRequirements]:
    value = ModelRequest(request.instructions, history, tools)
    context = None
    compacted: Compacted | None = None
    history_count = len(request.history)
    if request.compaction is not None:
        assert request.context_window_tokens is not None
        budget = request.context_window_tokens - request.output_reserve_tokens
        value = replace(value, messages=projected(history, checkpoint, state.run_id))
        threshold = auto_threshold(request)
        original_size = estimate_request_tokens(value)
        if request.compaction.auto and (recovery or original_size > threshold):
            tail = tail_after(history, checkpoint)
            fixed = fixed_request_tokens(value)
            keep = min(
                request.compaction.keep_recent_tokens,
                max(0, threshold - fixed - request.output_reserve_tokens),
            )
            cut = select_prefix(tail, 0 if recovery else keep)
            if cut:
                compacted = yield from summarize(
                    tail[:cut],
                    checkpoint,
                    request,
                    request.max_model_requests - state.requests - 1,
                    state.run_id,
                    state.requests,
                    recovery=recovery,
                )
                if loaded is not None:
                    compacted = loaded.stamp(compacted)
                checkpoint = compacted.checkpoint
                value = replace(
                    value, messages=projected(history, checkpoint, state.run_id)
                )
        removed = len(history) - len(tail_after(history, checkpoint))
        history_count = max(0, history_count - removed) + (
            len(summary_messages(checkpoint, state.run_id)) if checkpoint else 0
        )
        size = estimate_request_tokens(value)
        shortened = 0
        if recovery and size > original_size // 2:
            value, shortened = limit_tool_results(
                value, min(budget, original_size // 2)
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
    return _Prepared(value, history_count, context, checkpoint, compacted)


def _can_recover(
    request: RunRequest,
    history: tuple[Message, ...],
    prepared: _Prepared,
    remaining: int,
) -> bool:
    if request.compaction is None or not request.compaction.auto:
        return False
    if select_prefix(tail_after(history, prepared.checkpoint), 0):
        # Reserve one request for summarization and one for the retry.
        return remaining >= 2
    return remaining >= 1 and any(
        isinstance(m, ToolResult) for m in prepared.value.messages
    )


@fn
def _generate(
    state: _State,
    prepared: _Prepared,
    previous_messages: tuple[Message, ...],
    steering_ids: frozenset[str],
    message_id: str,
    *,
    retry: bool,
) -> Gen[
    tuple[Result[ModelReply, ModelError], str | None], Never, ModelKey | EventsKey
]:
    """Record the actual projection and keep one streaming placeholder across a retry."""
    value = prepared.value
    prefix = 0
    if prepared.compacted is None:
        for prior, current in zip(previous_messages, value.messages):
            if prior != current:
                break
            prefix += 1
    limiter = yield from ModelLimiter.read()
    if limiter is not None:
        yield from limiter.take()
    model = yield from ModelKey.read()
    yield from emit(
        ModelStarted(
            state.run_id,
            state.requests + 1,
            value,
            model.request_format if isinstance(model, DescribedModel) else None,
            prefix,
            prepared.history_count,
            steering_ids,
            prepared.compacted is not None or prefix < len(previous_messages),
            prepared.context,
        )
    )
    events = yield from EventsKey.read()
    if isinstance(model, StreamingModel):
        progress = _TextProgress(state.run_id, message_id, events)
        if not retry:
            yield from events.emit(MessageStarted(state.run_id, message_id))
        response = yield from model.stream(value, progress.push).result()
        return response, progress.content
    return (yield from model.generate(value).result()), None


@fn
def _run(
    request: RunRequest,
    state: _State,
    take_steering: TakeSteering | None,
    prepare: Effect[None] | None,
    load_history: Effect[LoadedHistory] | None,
    actions: Actions | None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    yield from emit(RunStarted(state.run_id))
    if actions:
        reason = yield from from_awaitable(actions.start)
        if reason:
            return (yield from fail(HookError(reason)))
    loaded: LoadedHistory | None = None
    if load_history is not None:
        loaded = yield from load_history
        request = replace(request, history=loaded.messages)
        state = replace(state, messages=loaded.messages + state.messages[-1:])
    if request.compact_only:
        return (yield from _manual_compaction(request, state, loaded))
    if prepare is not None:
        yield from prepare
    checkpoint = request.checkpoint
    final_text: str | None = None
    previous_messages: tuple[Message, ...] = ()
    steering_ids: frozenset[str] = frozenset()
    recovered = False
    retry_id: str | None = None
    steering: tuple[UserMessage, ...] = ()
    while True:
        at_limit = state.requests >= request.max_model_requests
        boundary: SteeringBoundary = (
            "end_turn" if final_text is not None else "next_request"
        )
        if at_limit:
            boundary = "request_limit"
        # Poll after a complete assistant/tool group, including a text-only stop.
        if retry_id is None:
            steering = (yield from take_steering(boundary)) if take_steering else ()
        if final_text is not None and (at_limit or not steering):
            return RunResult(
                state.run_id,
                state.messages,
                state.requests,
                final_text,
                state.usage,
                checkpoint,
            )
        if at_limit:
            return (yield from fail(RequestLimitReached(request.max_model_requests)))
        tools = yield from ToolsKey.read()
        history = state.messages + steering
        prepared = yield from _prepare_request(
            request,
            state,
            history,
            tools.definitions,
            checkpoint,
            loaded,
            recovery=retry_id is not None,
        )
        value, checkpoint = prepared.value, prepared.checkpoint
        if prepared.compacted is not None:
            state = replace(
                state,
                requests=state.requests + prepared.compacted.requests,
                usage=state.usage.add(prepared.compacted.usage),
            )
        steering_ids = steering_ids.union(message.message_id for message in steering)
        message_id = retry_id or uuid4().hex
        response, streamed = yield from _generate(
            state,
            prepared,
            previous_messages,
            steering_ids,
            message_id,
            retry=retry_id is not None,
        )
        previous_messages = value.messages
        if isinstance(response, Err):
            # Keep the pending message and steering batch on a pre-output rejection.
            if (
                response.error.context_overflow
                and not recovered
                and not streamed
                and _can_recover(
                    request,
                    history,
                    prepared,
                    request.max_model_requests - state.requests - 1,
                )
            ):
                recovered = True
                retry_id = message_id
                state = replace(state, requests=state.requests + 1)
                continue
            return (yield from fail(response.error))
        retry_id = None
        reply = response.value
        if streamed is not None:
            if reply.finish_reason != "length" and reply.content != streamed:
                return (
                    yield from fail(
                        InvalidModelReply("Streamed text differs from completed reply")
                    )
                )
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
        if isinstance(tools, ToolRegistry) and tools.actions:
            # Calls within the same reply cannot have seen each other's observations.
            tools.actions.seen.update(tools.actions.discovered)
            tools.actions.discovered.clear()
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
