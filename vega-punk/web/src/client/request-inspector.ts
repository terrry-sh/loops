import {array, record, text} from "./protocol.ts";


const labels: Record<string, string> = {
  workspace: "AGENTS.md", task: "Task instructions",
  history: "Conversation history", compacted_history: "Compacted history",
  steering: "Steering", response: "Assistant response", tool_result: "Tool result",
  anthropic_messages: "Anthropic Messages", chat_completions: "Chat Completions",
  bedrock_converse: "Bedrock Converse", responses: "Responses", embedded: "Embedded model",
};

export interface Section {
  tag: "pre" | "p" | "details";
  value: string;
  children: Section[];
  open?: boolean;
}

function node(tag: "p" | "pre", value: string): Section {
  return { tag, value, children: [] };
}

function details(value: string, ...children: Section[]): Section {
  return { tag: "details", value, children };
}

function number(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
    throw new Error("Invalid request index");
  return value;
}

export function inspect(result: Record<string, unknown>) {
  const body: Section[] = [];
  if (result.prompt === null) {
    body.push(node("p", "Request details are unavailable for this run."));
    return {body, index: 0, total: 0};
  }
  const prompt = record(result.prompt), sections = array(prompt.sections).map(record);
  const request = result.request === null ? null : record(result.request);
  const format = request?.format ? " · " + (labels[text(request.format)] ?? text(request.format)) : "";
  body.push(node("p", text(prompt.provider) + " / " + text(prompt.model) + (prompt.reasoning && prompt.reasoning !== "default" ? " · " + text(prompt.reasoning) : "") + format));

  const combined = request?.instructions != null ? text(request.instructions) : sections.map(section => text(section.text)).join("");
  const instructions = details("System instructions", node("pre", combined || "No system instructions were set."));
  instructions.open = true;
  body.push(instructions);
  if (request?.instructions != null) body.push(node("p", "Source · Semantic compaction"));
  else if (sections.length) body.push(details("Instruction sources", ...sections.map(section => {
    const source = text(section.source);
    return details(labels[source] ?? source, node("pre", text(section.text)));
  })));

  if (!request) {
    body.push(node("p", "Waiting for the first model request."));
    return {body, index: 0, total: 0};
  }
  if (request.context != null) {
    const context = record(request.context);
    const counts = "Estimated input tokens " + number(context.estimated_input_tokens).toLocaleString()
      + " / " + number(context.input_budget_tokens).toLocaleString();
    const changes = " · Compacted messages " + number(context.compacted_messages)
      + " · Shortened tool results " + number(context.shortened_results);
    body.push(node("p", counts + changes));
  }
  const tools = array(request.tools).map(record);
  const declarations = tools.map(tool => details(
    text(tool.name) + (tool.category === "extra" ? " (extra)" : " (core)"),
    node("p", text(tool.description)), node("pre", text(tool.input_schema_json)),
  ));
  body.push(details("Available tools (" + tools.length + ")", ...declarations));
  const inputs = array(request.messages).map(record);
  body.push(details("Request input (" + inputs.length + ")", ...inputs.map(message => {
    const role = text(message.role), source = text(message.source);
    const title = (source === "task" ? "Task prompt" : labels[source] ?? source) + " · " + role +
      (message.name === undefined ? "" : " · " + text(message.name)) + (message.is_error === true ? " · error" : "");
    const entry = details(title, node("pre", text(message.text)));
    if (message.call_id !== undefined && message.call_id !== null)
      entry.children.push(node("p", "Call ID " + text(message.call_id)));
    for (const call of array(message.calls ?? []).map(record))
      entry.children.push(details(text(call.name) + " · " + text(call.call_id), node("pre", text(call.arguments_json))));
    return entry;
  })));
  return {body, index: number(request.index), total: number(result.request_count)};
}
