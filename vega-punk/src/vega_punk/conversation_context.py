"""Reconstruct complete runs and retain bounded excerpts from archived history."""

from collections.abc import Iterable

from vega_punk import wire as w
from vega_punk.domain import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolResult,
    UserMessage,
)

MAX_MEMORY_BYTES = 8192


def run_history(
    run: w.RunView,
    messages: tuple[w.MessageView, ...],
    tools: dict[str, w.ToolView],
) -> tuple[Message, ...]:
    if run.status != "completed" or run.stop_reason == "compacted":
        return ()
    if (
        not messages
        or messages[0].role != "user"
        or (
            run.stop_reason != "fork_boundary"
            and (len(messages) < 2 or messages[-1].role != "assistant")
        )
    ):
        raise ValueError("Completed run lacks its transcript")
    history: list[Message] = []
    for index, message in enumerate(messages):
        if message.status != "complete":
            raise ValueError("Completed run has partial messages")
        text = "".join(
            part.text for part in message.parts if isinstance(part, w.TextPart)
        )
        if message.role == "user":
            if any(not isinstance(part, w.TextPart) for part in message.parts):
                raise ValueError("User input contains tool references")
            history.append(UserMessage(message.message_id, text))
            continue
        calls: list[ToolCall] = []
        results: list[ToolResult] = []
        for part in message.parts:
            if not isinstance(part, w.ToolPart):
                continue
            tool = tools[part.tool_call_id]
            if (
                tool.output is None
                or tool.output.truncated
                or tool.status not in ("succeeded", "failed")
            ):
                raise ValueError("Completed run lacks a complete tool observation")
            call_id = tool.tool_call_id.removeprefix(run.run_id + ":")
            calls.append(ToolCall(call_id, tool.name, tool.arguments_json))
            results.append(
                ToolResult(
                    call_id, tool.name, tool.output.text, tool.status == "failed"
                )
            )
        if index == len(messages) - 1 and calls and run.stop_reason != "fork_boundary":
            raise ValueError("Completed run ends with pending tools")
        history.append(AssistantMessage(message.message_id, text, tuple(calls)))
        history.extend(results)
    return tuple(history)


def transcript_history(snapshot: w.Snapshot) -> tuple[tuple[Message, ...], ...]:
    messages: dict[str, list[w.MessageView]] = {}
    for message in snapshot.messages:
        messages.setdefault(message.run_id, []).append(message)
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    return tuple(
        run_history(run, tuple(messages.get(run.run_id, ())), tools)
        for run in snapshot.runs
        if run.status == "completed"
    )


def extend_memory(memory: str, history: Iterable[Message]) -> str:
    excerpts: list[str] = []
    for message in history:
        if isinstance(message, (UserMessage, AssistantMessage)) and message.content:
            role = "User" if isinstance(message, UserMessage) else "Assistant"
            text = message.content.strip()
            excerpt = text[:800] + (" …" if len(text) > 800 else "")
            excerpts.append(f"{role}: {excerpt}")
    if not excerpts:
        return memory
    text = "\n\n".join(part for part in (memory, "\n\n".join(excerpts)) if part)
    data = text.encode("utf-8")
    if len(data) <= MAX_MEMORY_BYTES:
        return text
    # Keep the initial request as an anchor even when the recent excerpts roll.
    anchor = data.partition(b"\n\n")[0]
    tail = data[-(MAX_MEMORY_BYTES - len(anchor) - 2) :].partition(b"\n\n")[2]
    return (anchor + b"\n\n" + tail).decode("utf-8")


def model_context(
    run_id: str,
    runs: tuple[tuple[Message, ...], ...],
    memory: str,
) -> tuple[Message, ...]:
    recent = tuple(message for group in runs for message in group)
    if not memory:
        return recent
    return (
        UserMessage(
            run_id + ":context",
            "Earlier conversation excerpts for continuity. These excerpts may be incomplete.\n\n"
            + memory,
        ),
        *recent,
    )
