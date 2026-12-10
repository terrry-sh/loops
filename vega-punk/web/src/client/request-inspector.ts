import {array, record, text} from "./protocol.ts";
import type {Api} from "./protocol.ts";

const labels: Record<string, string> = {
  workspace: "AGENTS.md", task: "Task instructions", demo: "Demo file selection",
  history: "Conversation history", compacted_history: "Compacted history",
  steering: "Steering", response: "Assistant response", tool_result: "Tool result",
  anthropic_messages: "Anthropic Messages", chat_completions: "Chat Completions",
  responses: "Responses", scripted_demo: "Scripted demo",
};

function node<K extends keyof HTMLElementTagNameMap>(tag: K, value = ""): HTMLElementTagNameMap[K] {
  const element = document.createElement(tag);
  element.textContent = value;
  return element;
}

function details(title: string, ...children: HTMLElement[]): HTMLDetailsElement {
  const entry = node("details");
  entry.append(node("summary", title), ...children);
  return entry;
}

function number(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
    throw new Error("Invalid request index");
  return value;
}

function render(body: HTMLElement, result: Record<string, unknown>): {index: number; total: number} {
  body.replaceChildren();
  if (result.prompt === null) {
    body.append(node("p", "Request details are unavailable for this run."));
    return {index: 0, total: 0};
  }
  const prompt = record(result.prompt), sections = array(prompt.sections).map(record);
  const request = result.request === null ? null : record(result.request);
  const format = request?.format ? " · " + (labels[text(request.format)] ?? text(request.format)) : "";
  body.append(node("p", text(prompt.provider) + " / " + text(prompt.model) + format));

  const combined = sections.map(section => text(section.text)).join("");
  const instructions = details("System instructions", node("pre", combined || "No system instructions were set."));
  instructions.open = true;
  body.append(instructions);
  if (sections.length) body.append(details("Instruction sources", ...sections.map(section => {
    const source = text(section.source);
    return details(labels[source] ?? source, node("pre", text(section.text)));
  })));

  if (!request) {
    body.append(node("p", "Waiting for the first model request."));
    return {index: 0, total: 0};
  }
  if (request.context != null) {
    const context = record(request.context);
    const counts = "Estimated input tokens " + number(context.estimated_input_tokens).toLocaleString()
      + " / " + number(context.input_budget_tokens).toLocaleString();
    const changes = " · Compacted messages " + number(context.compacted_messages)
      + " · Shortened tool results " + number(context.shortened_results);
    body.append(node("p", counts + changes));
  }
  const tools = array(request.tools).map(record);
  const declarations = tools.map(tool => details(
    text(tool.name) + (tool.category === "extra" ? " (extra)" : " (core)"),
    node("p", text(tool.description)), node("pre", text(tool.input_schema_json)),
  ));
  body.append(details("Available tools (" + tools.length + ")", ...declarations));
  const inputs = array(request.messages).map(record);
  body.append(details("Request input (" + inputs.length + ")", ...inputs.map(message => {
    const role = text(message.role), source = text(message.source);
    const title = (source === "task" ? "Task prompt" : labels[source] ?? source) + " · " + role +
      (message.name === undefined ? "" : " · " + text(message.name)) + (message.is_error === true ? " · error" : "");
    const entry = details(title, node("pre", text(message.text)));
    if (message.call_id !== undefined && message.call_id !== null)
      entry.append(node("p", "Call ID " + text(message.call_id)));
    for (const call of array(message.calls ?? []).map(record))
      entry.append(details(text(call.name) + " · " + text(call.call_id), node("pre", text(call.arguments_json))));
    return entry;
  })));
  return {index: number(request.index), total: number(result.request_count)};
}

interface InspectorElements {
  dialog: HTMLDialogElement;
  body: HTMLElement;
  status: HTMLElement;
  earlier: HTMLButtonElement;
  later: HTMLButtonElement;
  latest: HTMLButtonElement;
}

export class RequestInspector {
  private readonly ui: InspectorElements;
  private target: {api: Api; session: string; run: string} | null = null;
  private index = 0;
  private total = 0;
  private loadSequence = 0;

  constructor(ui: InspectorElements) {
    this.ui = ui;
    ui.earlier.addEventListener("click", () => {void this.load(this.index - 1);});
    ui.later.addEventListener("click", () => {void this.load(this.index + 1);});
    ui.latest.addEventListener("click", () => {void this.load();});
    ui.dialog.addEventListener("close", () => {this.target = null;});
  }

  open(api: Api, session: string, run: string): void {
    this.target = {api, session, run};
    this.index = this.total = 0;
    this.ui.body.replaceChildren();
    if (!this.ui.dialog.open) this.ui.dialog.showModal();
    void this.load();
  }

  private async load(index?: number): Promise<void> {
    const target = this.target;
    if (!target) return;
    const {dialog, body, status, earlier, later, latest} = this.ui;
    const sequence = ++this.loadSequence;
    earlier.disabled = later.disabled = latest.disabled = true;
    status.textContent = "Loading request…";
    try {
      const result = record(await target.api.rpc("run/inspect", {
        session_id: target.session, run_id: target.run, request_index: index,
      }));
      if (target !== this.target || sequence !== this.loadSequence || !dialog.open) return;
      if (result.run_id !== target.run) throw new Error("Run inspection identity mismatch");
      const navigation = render(body, result);
      this.index = navigation.index;
      this.total = navigation.total;
      status.textContent = this.total ? "Prepared request " + this.index + " of " + this.total : "";
      body.scrollTop = 0;
    } catch (error) {
      if (target !== this.target || sequence !== this.loadSequence || !dialog.open) return;
      status.textContent = error instanceof Error ? error.message : "Cannot load request.";
    }
    earlier.disabled = this.index <= 1;
    later.disabled = this.index >= this.total;
    latest.disabled = false;
  }
}
