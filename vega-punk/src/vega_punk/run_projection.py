"""Pure snapshot updates for model messages and tool observations."""

import msgspec

from vega_punk import wire as w
from vega_punk.domain import ModelUsage
from vega_punk.services import MessageAdded, MessageTextDelta, ToolFinished, ToolStarted


def messages_with(
    snapshot: w.Snapshot, view: w.MessageView
) -> tuple[w.MessageView, ...]:
    if any(message.message_id == view.message_id for message in snapshot.messages):
        return tuple(
            view if message.message_id == view.message_id else message
            for message in snapshot.messages
        )
    return snapshot.messages + (view,)


def usage_view(usage: ModelUsage, prior: w.UsageView | None = None) -> w.UsageView:
    if prior is not None:
        usage = usage.add(
            ModelUsage(
                input_tokens=prior.input_tokens,
                output_tokens=prior.output_tokens,
                cache_creation_input_tokens=prior.cache_creation_input_tokens,
                cache_read_input_tokens=prior.cache_read_input_tokens,
            )
        )
    return w.UsageView(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_creation_input_tokens=usage.cache_creation_input_tokens,
        cache_read_input_tokens=usage.cache_read_input_tokens,
    )


def text_delta(
    old: w.Snapshot, event: MessageTextDelta
) -> tuple[w.Snapshot, w.EventData]:
    view = next(m for m in old.messages if m.message_id == event.message_id)
    streamed_part = view.parts[0]
    if (
        view.status != "streaming"
        or not isinstance(streamed_part, w.TextPart)
        or len(streamed_part.text.encode("utf-8")) != event.offset_utf8
    ):
        raise RuntimeError("Invalid streamed text identity or offset")
    part = msgspec.structs.replace(streamed_part, text=streamed_part.text + event.text)
    view = msgspec.structs.replace(view, parts=(part,))
    candidate = msgspec.structs.replace(old, messages=messages_with(old, view))
    return candidate, w.EventData(
        message_id=view.message_id,
        part_id=part.part_id,
        offset_utf8=event.offset_utf8,
        text=event.text,
    )


def assistant_message(
    old: w.Snapshot, event: MessageAdded
) -> tuple[w.Snapshot, w.EventData]:
    message = event.message
    parts: list[w.TextPart | w.ToolPart] = []
    if message.content:
        parts.append(
            w.TextPart(part_id=message.message_id + ":text", text=message.content)
        )
    tools = list(old.tools)
    for call in message.tool_calls:
        key = event.run_id + ":" + call.call_id
        parts.append(w.ToolPart(part_id=key + ":ref", tool_call_id=key))
        tools.append(
            w.ToolView(
                tool_call_id=key,
                run_id=event.run_id,
                message_id=message.message_id,
                name=call.name,
                status="queued",
                arguments_json=call.arguments_json,
            )
        )
    view = w.MessageView(
        message_id=message.message_id,
        run_id=event.run_id,
        role="assistant",
        parts=tuple(parts),
    )
    tool_views: tuple[w.ToolView, ...] = tuple(tools)
    candidate = msgspec.structs.replace(
        old, messages=messages_with(old, view), tools=tool_views
    )
    return candidate, w.EventData(message=view)


def tool_update(
    old: w.Snapshot, event: ToolStarted | ToolFinished
) -> tuple[w.Snapshot, w.EventData]:
    call_id = (
        event.call.call_id if isinstance(event, ToolStarted) else event.result.call_id
    )
    key = event.run_id + ":" + call_id
    tool = next(t for t in old.tools if t.tool_call_id == key)
    if isinstance(event, ToolStarted):
        tool = msgspec.structs.replace(tool, status="running")
    else:
        output = event.result
        tool = msgspec.structs.replace(
            tool,
            status="failed" if output.is_error else "succeeded",
            output=w.TextOutput(text=output.content),
            error=w.Failure(kind="tool_error", message=output.content)
            if output.is_error
            else None,
        )
    replacements: tuple[w.ToolView, ...] = tuple(
        tool if t.tool_call_id == key else t for t in old.tools
    )
    candidate = msgspec.structs.replace(old, tools=replacements)
    if tool.name == "update_plan" and tool.status == "succeeded" and tool.output:
        todos = msgspec.json.decode(tool.output.text, type=tuple[w.Todo, ...])
        updated_run = msgspec.structs.replace(old.runs[-1], todos=todos)
        candidate = msgspec.structs.replace(
            candidate, runs=old.runs[:-1] + (updated_run,)
        )
    return candidate, w.EventData(tool=tool)
