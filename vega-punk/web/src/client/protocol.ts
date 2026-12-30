export type RunStatus = "running" | "cancelling" | "completed" | "cancelled" | "failed";
export interface Usage { input_tokens: number; output_tokens: number; cache_creation_input_tokens: number; cache_read_input_tokens: number }
export interface Run { plan: boolean; todos: {text: string; status: string}[]; run_id: string; status: RunStatus; stop_reason: string | null; error: string | null; usage: Usage | null }
export type Part = { type: "text"; part_id: string; text: string } | { type: "tool_call"; part_id: string; tool_call_id: string };
export type MessageStatus = "streaming" | "complete" | "interrupted" | "failed";
export interface ImageRef { image_id: string; width: number; height: number }
export interface Message { images: ImageRef[]; status: MessageStatus; message_id: string; run_id: string; role: "user" | "assistant"; parts: Part[] }
export interface Tool { tool_call_id: string; name: string; status: string; arguments_json: string; output: string | null; error: string | null }
export interface SteeringInput { imageCount: number; run_id: string; text: string; status: "pending" | "undelivered" }
export interface PendingQuestion { approval: boolean; question_id: string; run_id: string; question: string; options: string[] }
export interface FollowUp { imageCount: number; follow_up_id: string; text: string }
export interface Transcript { messages: Message[]; tools: Tool[]; steering: SteeringInput[] }
export interface Snapshot extends Transcript { selection?: {provider: string; model: string; reasoning: string}; session_id: string; seq: number; title: string; active_run_id: string | null; runs: Run[]; archived_runs: number; question: PendingQuestion | null; follow_ups: FollowUp[]; follow_ups_paused: boolean }
export interface ArchivedRun extends Transcript { ordinal: number; run: Run }
export interface Summary { session_id: string; title: string; active: boolean; parent_id?: string }

export function record(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error("Expected object");
  return value as Record<string, unknown>;
}
export function text(value: unknown): string {
  if (typeof value !== "string") throw new Error("Expected text");
  return value;
}
export function array(value: unknown): unknown[] {
  if (!Array.isArray(value)) throw new Error("Expected array");
  return value;
}
function nullableText(value: unknown): string | null { return value === null ? null : text(value); }
function failure(value: unknown): string | null { return value === null ? null : text(record(value).message); }
function seq(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) throw new Error("Invalid sequence");
  return value;
}
function usage(value: unknown): Usage | null {
  if (value === null || value === undefined) return null;
  const v = record(value);
  return {input_tokens: seq(v.input_tokens), output_tokens: seq(v.output_tokens),
    cache_creation_input_tokens: seq(v.cache_creation_input_tokens), cache_read_input_tokens: seq(v.cache_read_input_tokens)};
}
function run(value: unknown): Run {
  const v = record(value);
  const status = text(v.status);
  if (!["running", "cancelling", "completed", "cancelled", "failed"].includes(status)) throw new Error("Unsupported run state");
  const todos = array(v.todos ?? []).map(value => {
    const todo = record(value);
    return {text: text(todo.text), status: text(todo.status)};
  });
  return {plan: v.plan === true, todos, run_id: text(v.run_id), status: status as RunStatus, stop_reason: nullableText(v.stop_reason), error: failure(v.error), usage: usage(v.usage)};
}
function message(value: unknown): Message {
  const v = record(value), role = text(v.role);
  if (role !== "user" && role !== "assistant") throw new Error("Unsupported message role");
  const status = text(v.status);
  if (!["streaming", "complete", "interrupted", "failed"].includes(status)) throw new Error("Unsupported message status");
  const images = array(v.images ?? []).map(value => {
    const image = record(value);
    return {image_id: text(image.image_id), width: seq(image.width), height: seq(image.height)};
  });
  return {images, status: status as MessageStatus, message_id: text(v.message_id), run_id: text(v.run_id), role, parts: array(v.parts).map(item => {
    const p = record(item);
    if (p.type === "text") return {type: "text", part_id: text(p.part_id), text: text(p.text)};
    if (p.type === "tool_call") return {type: "tool_call", part_id: text(p.part_id), tool_call_id: text(p.tool_call_id)};
    throw new Error("Unsupported message part");
  })};
}
function tool(value: unknown): Tool {
  const v = record(value), status = text(v.status);
  if (!["queued", "running", "succeeded", "failed", "cancelled", "unknown"].includes(status)) throw new Error("Unsupported tool state");
  return {tool_call_id: text(v.tool_call_id), name: text(v.name), status,
    arguments_json: text(v.arguments_json), output: v.output === null ? null : text(record(v.output).text), error: failure(v.error)};
}
function steeringInput(value: unknown): SteeringInput {
  const v = record(value);
  if (v.status !== "pending" && v.status !== "undelivered") throw new Error("Unsupported steering status");
  return {imageCount: array(v.images ?? []).length, run_id: text(v.run_id), text: text(v.text), status: v.status};
}
function transcript(v: Record<string, unknown>): Transcript {
  return {messages: array(v.messages).map(message), tools: array(v.tools).map(tool),
    steering: v.steering === undefined ? [] : array(v.steering).map(steeringInput)};
}
export function snapshot(value: unknown): Snapshot {
  const v = record(value);
  const question = v.question == null ? null : record(v.question);
  const active = nullableText(v.active_run_id);
  if (question && question.run_id !== active) throw new Error("Question references an inactive run");
  const selected = v.selection == null ? undefined : record(v.selection);
  const selection = selected && {provider: text(selected.provider), model: text(selected.model), reasoning: text(selected.reasoning ?? "default")};
  return {...transcript(v), selection, session_id: text(v.session_id), seq: seq(v.seq), title: text(v.title),
    active_run_id: active, runs: array(v.runs).map(run),
    archived_runs: v.archived_runs === undefined ? 0 : seq(v.archived_runs),
    follow_ups: array(v.follow_ups ?? []).map(value => {
      const entry = record(value);
      return {imageCount: array(entry.images ?? []).length, follow_up_id: text(entry.follow_up_id), text: text(entry.text)};
    }),
    follow_ups_paused: v.follow_ups_paused === true,
    question: question ? {
      approval: question.approval === true, question_id: text(question.question_id), run_id: text(question.run_id),
      question: text(question.question), options: array(question.options).map(text),
    } : null};
}
export function historyPage(value: unknown): {entry: ArchivedRun | null; next_before: number | null} {
  const v = record(value);
  if (v.entry === null) return {entry: null, next_before: null};
  const entry = record(v.entry);
  return {
    entry: {...transcript(entry), ordinal: seq(entry.ordinal), run: run(entry.run)},
    next_before: v.next_before === null ? null : seq(v.next_before),
  };
}
export function notification(value: unknown, instance: string, subscription: string, current: Snapshot): Snapshot {
  const v = record(value), p = record(v.params);
  if (v.jsonrpc !== "2.0" || v.method !== "session/event" || p.server_instance_id !== instance ||
      p.subscription_id !== subscription || p.session_id !== current.session_id) throw new Error("Event identity mismatch");
  if (!["session/updated", "run/started", "run/updated", "message/started", "message/part_started", "message/text_delta", "message/finished", "tool/updated", "run/finished"].includes(text(p.type))) throw new Error("Unsupported event");
  if (seq(p.seq) !== current.seq + 1) throw new Error("Event gap; fresh snapshot required");
  const next = snapshot(p.snapshot);
  if (next.seq !== p.seq || next.session_id !== current.session_id) throw new Error("Snapshot mismatch");
  if (p.type === "message/text_delta") {
    const data = record(p.data), identity = text(data.message_id), partId = text(data.part_id);
    const before = current.messages.find(message => message.message_id === identity);
    const after = next.messages.find(message => message.message_id === identity);
    const oldPart = before?.parts.find(part => part.part_id === partId);
    const newPart = after?.parts.find(part => part.part_id === partId);
    if (before?.status !== "streaming" || after?.status !== "streaming" ||
        oldPart?.type !== "text" || newPart?.type !== "text" ||
        seq(data.offset_utf8) !== new TextEncoder().encode(oldPart.text).byteLength ||
        newPart.text !== oldPart.text + text(data.text)) throw new Error("Streamed text offset or content mismatch");
  }
  return next;
}

export interface SseEvent { event: string; data: string }
export class SseParser {
  private buffer = "";
  private event = "message";
  private lines: string[] = [];
  feed(chunk: string): SseEvent[] {
    this.buffer += chunk;
    if (new TextEncoder().encode(this.buffer + this.lines.join("\n")).byteLength > 1048576) throw new Error("SSE record too large");
    const events: SseEvent[] = [];
    while (true) {
      const index = this.buffer.search(/[\r\n]/);
      if (index < 0 || (this.buffer[index] === "\r" && index === this.buffer.length - 1)) break;
      const width = this.buffer[index] === "\r" && this.buffer[index + 1] === "\n" ? 2 : 1;
      const line = this.buffer.slice(0, index);
      this.buffer = this.buffer.slice(index + width);
      if (line === "") {
        if (this.lines.length) events.push({event: this.event, data: this.lines.join("\n")});
        this.event = "message"; this.lines = [];
      } else if (!line.startsWith(":")) {
        const colon = line.indexOf(":");
        const field = colon < 0 ? line : line.slice(0, colon);
        let value = colon < 0 ? "" : line.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "event") this.event = value;
        if (field === "data") this.lines.push(value);
      }
    }
    return events;
  }
}
export async function consumeSse(body: ReadableStream<Uint8Array>, onEvent: (value: unknown) => void): Promise<void> {
  const reader = body.getReader(), decoder = new TextDecoder("utf-8", {fatal: true}), parser = new SseParser();
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      for (const event of parser.feed(decoder.decode(value, {stream: true}))) {
        if (event.event === "vega") onEvent(JSON.parse(event.data) as unknown);
      }
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}
export class RpcError extends Error {
  readonly kind: string;
  constructor(message: string, kind: string) { super(message); this.kind = kind; }
}
export class Api {
  readonly token: string;
  constructor(token: string) {this.token = token;}
  get headers(): Record<string, string> { return {"Authorization": "Bearer " + this.token, "Vega-Protocol-Version": "1"}; }
  async rpc(method: string, params: object): Promise<unknown> {
    const id = crypto.randomUUID();
    const response = await fetch("/v1/rpc", {method: "POST",
      headers: {...this.headers, "Content-Type": "application/json"},
      body: JSON.stringify({jsonrpc: "2.0", id, method, params})});
    if (!response.ok) throw new RpcError("Backend returned HTTP " + response.status, response.status === 401 ? "unauthorized" : "transport_error");
    const value = record(await response.json() as unknown);
    if (value.jsonrpc !== "2.0" || value.id !== id) throw new Error("RPC response mismatch");
    if (value.error !== undefined) {
      const error = record(value.error);
      throw new RpcError(text(error.message), error.data ? text(record(error.data).kind) : "rpc_error");
    }
    return value.result;
  }
  async image(session: string, id: string): Promise<string> {
    const response = await fetch("/v1/images/" + encodeURIComponent(session) + "/" + encodeURIComponent(id), {headers: this.headers});
    if (!response.ok) throw new Error("Image unavailable");
    const blob = await response.blob();
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = reject;
      reader.readAsDataURL(blob);
    });
  }
  async exportSession(sessionId: string, through: number): Promise<Blob> {
    const response = await fetch("/v1/session/export", {method: "POST",
      headers: {...this.headers, "Content-Type": "application/json"},
      body: JSON.stringify({session_id: sessionId, through})});
    if (!response.ok) throw new Error("Cannot export this session (HTTP " + response.status + ")");
    return response.blob();
  }
}
