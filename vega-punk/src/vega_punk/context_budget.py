"""Project a bounded model input without mutating the saved conversation."""

import re
from dataclasses import replace

import msgspec

from vega_punk.conversation_context import extend_memory
from vega_punk.domain import (
    AssistantMessage,
    ContextBudget,
    ContextWindowExceeded,
    Message,
    ModelRequest,
    ToolResult,
    UserMessage,
)

_TOKEN_BOUNDARIES = re.compile(r"[A-Za-z0-9]+|[^\w\s]")
_SUMMARY = (
    "Compacted earlier context. The saved transcript retains the original messages.\n\n"
)
_SHORTENED = "\n[Tool output shortened for this model request]"


def estimate_tokens(text: str) -> int:
    # Models use different tokenizers. Account for both byte-heavy text and
    # punctuation-heavy code without treating the estimate as a provider count.
    return max(
        (len(text.encode("utf-8")) + 2) // 3,
        sum(1 for _ in _TOKEN_BOUNDARIES.finditer(text)),
    )


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message, AssistantMessage) and any(
        c.reasoning_details or c.thought_signature for c in message.tool_calls
    ):
        # Provider continuations are opaque to the text tokenizer.
        plain = tuple(
            replace(c, reasoning_details=None, thought_signature=None)
            for c in message.tool_calls
        )
        return estimate_message_tokens(replace(message, tool_calls=plain)) + sum(
            (len(c.reasoning_details or b"") + len(c.thought_signature or "")) // 3
            for c in message.tool_calls
        )
    if isinstance(message, UserMessage) and message.images:
        pixels = sum((i.width * i.height + 749) // 750 + 85 for i in message.images)
        return pixels + estimate_message_tokens(replace(message, images=()))
    return 12 + estimate_tokens(msgspec.json.encode(message).decode())


def fixed_request_tokens(request: ModelRequest) -> int:
    return (
        64
        + estimate_tokens(request.instructions)
        + estimate_tokens(request.summary_instructions)
        + sum(
            16 + estimate_tokens(tool.name + tool.description + tool.input_schema_json)
            for tool in request.tools
        )
    )


def estimate_request_tokens(request: ModelRequest) -> int:
    return fixed_request_tokens(request) + sum(
        estimate_message_tokens(message) for message in request.messages
    )


def _groups(messages: tuple[Message, ...]) -> list[tuple[int, tuple[Message, ...]]]:
    groups: list[tuple[int, tuple[Message, ...]]] = []
    for index, message in enumerate(messages):
        if isinstance(message, ToolResult) and groups:
            start, group = groups[-1]
            groups[-1] = start, group + (message,)
        else:
            groups.append((index, (message,)))
    return groups


def clip_tool_result(message: ToolResult, budget: int) -> ToolResult:
    low, high = 0, len(message.content)
    while low < high:
        middle = (low + high + 1) // 2
        preview = replace(message, content=message.content[:middle] + _SHORTENED)
        if estimate_message_tokens(preview) <= budget:
            low = middle
        else:
            high = middle - 1
    return replace(message, content=message.content[:low] + _SHORTENED)


def _compact_summary(
    groups: tuple[Message, ...], run_id: str, budget: int
) -> UserMessage | None:
    if not groups:
        return None
    # Keep task/response excerpts, and enough tool evidence to identify a result.
    excerpts = extend_memory(
        "",
        (
            AssistantMessage(
                message.call_id,
                f"Tool {message.name} {'failed' if message.is_error else 'returned'} "
                + message.content[:220],
            )
            if isinstance(message, ToolResult)
            else message
            for message in groups
        ),
    )
    summary = UserMessage(run_id + ":window", _SUMMARY)
    if not excerpts or estimate_message_tokens(summary) > budget:
        return None
    low, high = 0, len(excerpts)
    while low < high:
        middle = (low + high + 1) // 2
        preview = replace(summary, content=_SUMMARY + excerpts[:middle])
        if estimate_message_tokens(preview) <= budget:
            low = middle
        else:
            high = middle - 1
    return replace(summary, content=_SUMMARY + excerpts[:low])


def fit_context(
    request: ModelRequest,
    run_id: str,
    history_count: int,
    window: int,
    output_reserve: int,
) -> tuple[ModelRequest, int, ContextBudget] | ContextWindowExceeded:
    budget = window - output_reserve
    fixed = fixed_request_tokens(request)
    costs = tuple(estimate_message_tokens(message) for message in request.messages)
    size = fixed + sum(costs)
    if size <= budget:
        return request, history_count, ContextBudget(size, budget)
    groups = _groups(request.messages)
    required = {len(groups) - 1}
    # Preserve the original task and the latest steering or tool exchange.
    for index, (_, group) in enumerate(groups):
        first = group[0]
        if isinstance(first, UserMessage) and first.message_id == run_id + ":user":
            required.add(index)
            break
    chosen: dict[int, tuple[Message, ...]] = {}
    shortened = 0
    remaining = budget - fixed
    for index in sorted(required):
        chosen[index] = groups[index][1]
        remaining -= sum(estimate_message_tokens(message) for message in chosen[index])
    if remaining < 0:
        results = [
            message
            for index in sorted(required)
            for message in chosen[index]
            if isinstance(message, ToolResult)
        ]
        reclaimable = (
            sum(estimate_message_tokens(message) for message in results) + remaining
        )
        if results and reclaimable > 0:
            per_result = reclaimable // len(results)
            for index in sorted(required):
                updated: list[Message] = []
                for message in chosen[index]:
                    if (
                        isinstance(message, ToolResult)
                        and estimate_message_tokens(message) > per_result
                    ):
                        clipped = clip_tool_result(message, per_result)
                        remaining += estimate_message_tokens(
                            message
                        ) - estimate_message_tokens(clipped)
                        shortened += 1
                        message = clipped
                    updated.append(message)
                chosen[index] = tuple(updated)
    if remaining < 0:
        return ContextWindowExceeded(budget - remaining, budget)
    summary_budget = min(2048, remaining // 3)
    for index in reversed(range(len(groups))):
        if index in chosen:
            continue
        start, group = groups[index]
        cost = sum(costs[start : start + len(group)])
        if cost > remaining - summary_budget:
            break
        chosen[index] = group
        remaining -= cost
    omitted = tuple(
        message
        for index, (_, group) in enumerate(groups)
        if index not in chosen
        for message in group
    )
    summary = _compact_summary(omitted, run_id, summary_budget)
    messages: tuple[Message, ...] = (summary,) if summary is not None else ()
    retained_history = len(messages)
    for index in sorted(chosen):
        group = chosen[index]
        if groups[index][0] < history_count:
            retained_history += len(group)
        messages += group
    # A compacted projection may start with an old assistant/tool unit if the
    # summary had no room. Remove leading history until a user entry starts it.
    while messages and not isinstance(messages[0], UserMessage):
        removed = _groups(messages)[0][1]
        messages = messages[len(removed) :]
        retained_history = max(0, retained_history - len(removed))
    return (
        replace(request, messages=messages),
        retained_history,
        ContextBudget(
            fixed + sum(estimate_message_tokens(message) for message in messages),
            budget,
            len(request.messages) - len(messages) + int(summary is not None),
            shortened,
        ),
    )
