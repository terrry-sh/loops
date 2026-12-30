"""Build run instruction provenance and record prepared model inputs."""

from typing import Literal

import msgspec

from vega_punk import wire as w
from vega_punk.domain import AssistantMessage, Message, UserMessage
from vega_punk.images import describe
from vega_punk.services import ModelStarted


def instruction_sections(project: str, task: str) -> tuple[w.InstructionSection, ...]:
    sections: list[w.InstructionSection] = []
    if project:
        sections.append(
            w.InstructionSection(
                source="workspace",
                text="Workspace instructions from AGENTS.md:\n" + project,
            )
        )
    if task:
        sections.append(
            w.InstructionSection(source="task", text=("\n\n" if project else "") + task)
        )
    return tuple(sections)


def _inspect_message(
    message: Message, index: int, event: ModelStarted
) -> w.InspectedMessage:
    if isinstance(message, UserMessage):
        source: Literal["steering", "task", "compacted_history", "history"]
        if message.message_id in event.steering_ids:
            source = "steering"
        elif message.message_id in (
            event.run_id + ":context",
            event.run_id + ":window",
            event.run_id + ":summary",
        ):
            source = "compacted_history"
        elif index >= event.history_count:
            source = "task"
        else:
            source = "history"
        return w.InspectedMessage(
            role="assistant" if message.signature else "user",
            source=source,
            text=describe(message.content, message.images),
        )
    if isinstance(message, AssistantMessage):
        return w.InspectedMessage(
            role="assistant",
            source="history" if index < event.history_count else "response",
            text=message.content,
            calls=tuple(
                w.InspectedCall(
                    call_id=call.call_id,
                    name=call.name,
                    arguments_json=call.arguments_json,
                )
                for call in message.tool_calls
            ),
        )
    return w.InspectedMessage(
        role="tool",
        source="history" if index < event.history_count else "tool_result",
        text=message.content,
        call_id=message.call_id,
        name=message.name,
        is_error=message.is_error,
    )


def _last_tools(requests: tuple[w.RequestDelta, ...]) -> tuple[w.InspectedTool, ...]:
    for request in reversed(requests):
        if request.tools is not None:
            return request.tools
    return ()


def record_request(trace: w.RunTrace, event: ModelStarted) -> w.RunTrace:
    request = event.request
    if request is None or event.request_index != len(trace.requests) + 1:
        raise RuntimeError("Model inspection received an invalid request boundary")
    if not event.compaction and request.instructions != "".join(
        section.text for section in trace.prompt.sections
    ):
        raise RuntimeError("Prepared instructions differ from the recorded prompt")
    offset = event.previous_message_count
    messages = tuple(
        _inspect_message(message, index, event)
        for index, message in enumerate(request.messages[offset:], start=offset)
    )
    tools = tuple(
        w.InspectedTool(
            name=tool.name,
            description=tool.description,
            input_schema_json=tool.input_schema_json,
            category=tool.category,
        )
        for tool in request.tools
    )
    delta = w.RequestDelta(
        format=event.format,
        messages=messages,
        tools=None if tools == _last_tools(trace.requests) else tools,
        keep_messages=offset if event.replace_messages else None,
        instructions=(
            request.instructions + "\n" + request.summary_instructions
            if request.summary_instructions
            else request.instructions
        )
        if event.compaction
        else None,
        context=w.ContextView(
            estimated_input_tokens=event.context.estimated_input_tokens,
            input_budget_tokens=event.context.input_budget_tokens,
            compacted_messages=event.context.compacted_messages,
            shortened_results=event.context.shortened_results,
        )
        if event.context is not None
        else None,
    )
    return msgspec.structs.replace(trace, requests=trace.requests + (delta,))


def inspect_run(params: w.InspectRun, trace: w.RunTrace | None) -> w.RunInspection:
    if trace is None:
        return w.RunInspection(run_id=params.run_id)
    count = len(trace.requests)
    index = params.request_index if params.request_index is not None else count
    if index > count:
        raise w.ProtocolError("not_found", "This model request has not been recorded")
    selected = None
    if index:
        requests = trace.requests[:index]
        messages: list[w.InspectedMessage] = []
        for step in requests:
            if step.keep_messages is not None:
                del messages[step.keep_messages :]
            messages.extend(step.messages)
        selected = w.InspectedRequest(
            index=index,
            format=requests[-1].format,
            messages=tuple(messages),
            tools=_last_tools(requests),
            context=requests[-1].context,
            instructions=requests[-1].instructions,
        )
    return w.RunInspection(
        run_id=trace.run_id, prompt=trace.prompt, request_count=count, request=selected
    )
