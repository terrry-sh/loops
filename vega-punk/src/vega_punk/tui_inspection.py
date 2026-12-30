"""In-process terminal viewer for a run's recorded provider inputs."""

from itertools import chain

from vega_punk import wire as w
from vega_punk.tui_views import Rows

_CONTROLS = {
    code: f"\\x{code:02x}"
    for code in chain(range(0x20), range(0x7F, 0xA0))
    if code not in (ord("\n"), ord("\t"))
}
_LABELS = {
    "workspace": "AGENTS.md",
    "task": "Task instructions",
    "history": "Conversation history",
    "compacted_history": "Compacted history",
    "steering": "Steering",
    "response": "Assistant response",
    "tool_result": "Tool result",
    "anthropic_messages": "Anthropic Messages",
    "chat_completions": "Chat Completions",
    "responses": "Responses",
    "bedrock_converse": "Bedrock Converse",
    "embedded": "Embedded model",
}


def render_inspection(inspection: w.RunInspection) -> Rows:
    prompt = inspection.prompt
    if prompt is None:
        return [("muted", "Request details are unavailable for this run.")]

    request = inspection.request
    model = f"{prompt.provider} / {prompt.model} · {prompt.reasoning}"
    if request and request.format:
        model += " · " + _LABELS[request.format]
    rows: Rows = [("title", model)]
    if request and request.context:
        context = request.context
        rows.extend(
            [
                (
                    "plain",
                    f"Estimated input tokens · {context.estimated_input_tokens:,} / {context.input_budget_tokens:,}",
                ),
                (
                    "muted",
                    f"Compacted messages · {context.compacted_messages:,} · Shortened tool results · {context.shortened_results:,}",
                ),
            ]
        )

    if request and request.instructions is not None:
        instructions = request.instructions
        sources = "Semantic compaction"
    else:
        instructions = "".join(section.text for section in prompt.sections)
        sources = ", ".join(_LABELS[section.source] for section in prompt.sections)
    rows.extend([("gap", ""), ("title", "System instructions")])
    if sources:
        rows.append(("muted", f"Sources · {sources}"))
    rows.append(("plain", instructions or "No system instructions were set."))

    if request is None:
        rows.append(("muted", "Waiting for the first model request."))
    else:
        rows.extend(
            [("gap", ""), ("title", f"Request input ({len(request.messages)})")]
        )
        for message in request.messages:
            label = (
                "Task prompt" if message.source == "task" else _LABELS[message.source]
            )
            label += f" · {message.role}"
            if message.name:
                label += " · " + message.name
            if message.is_error:
                label += " · error"
            rows.append(("error" if message.is_error else "tool", label))
            if message.call_id:
                rows.append(("muted", "Call ID " + message.call_id))
            if message.text:
                rows.append(("plain", message.text))
            for call in message.calls:
                rows.append(
                    ("output", f"{call.name} · {call.call_id}\n{call.arguments_json}")
                )
            rows.append(("gap", ""))

        rows.append(("title", f"Available tools ({len(request.tools)})"))
        for tool in request.tools:
            rows.extend(
                [
                    ("tool", f"{tool.name} ({tool.category})"),
                    ("plain", tool.description),
                    ("output", tool.input_schema_json),
                    ("gap", ""),
                ]
            )
    return [(style, text.translate(_CONTROLS)) for style, text in rows]
