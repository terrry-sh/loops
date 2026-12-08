import {storageInfo, restartNotice} from "./recovery.ts";
import {deleteSession, sessionList, supportsSessionDelete} from "./sessions.ts";
import {fileReceipt} from "./files.ts";
import {modelInfo, runExtensions} from "./model.ts";
import type {ModelInfo} from "./model.ts";
import {Api, RpcError, array, consumeSse, notification, record, snapshot, text} from "./protocol.ts";
import type {Snapshot, Summary, Tool} from "./protocol.ts";

function element<T extends HTMLElement>(id: string, kind: {new(): T}): T {
  const value = document.getElementById(id);
  if (!(value instanceof kind)) throw new Error("Missing element: " + id);
  return value;
}
const prompt = element("prompt", HTMLTextAreaElement), send = element("send", HTMLButtonElement);
const stop = element("cancel-run", HTMLButtonElement), newSession = element("new-session", HTMLButtonElement);
const dialog = element("connect-dialog", HTMLDialogElement), form = element("prompt-form", HTMLFormElement);
const removeSession = element("delete-session", HTMLButtonElement), deleteDialog = element("delete-dialog", HTMLDialogElement);
const confirmDelete = element("confirm-delete", HTMLButtonElement);
let deleteTarget: {snapshot: Snapshot; instance: string} | null = null;
let canDelete = false;
let model: ModelInfo | null = null;
let api: Api | null = null, instance = "", current: Snapshot | null = null, sessions: Summary[] = [];
let observation: AbortController | null = null, subscription = "", generation = 0, submitting = false, online = false;

function stored(key: string, value?: string): string {
  try { if (value !== undefined) sessionStorage.setItem(key, value); return sessionStorage.getItem(key) ?? ""; }
  catch { return value ?? ""; }
}
function notice(message: string): void {
  const box = element("notice", HTMLDivElement); box.textContent = message; box.hidden = !message;
}
function connection(connected: boolean, label: string): void {
  online = connected;
  element("connection", HTMLSpanElement).textContent = label;
  element("connection-dot", HTMLSpanElement).classList.toggle("offline", !connected);
  controls();
}
function controls(): void {
  const active = current?.active_run_id !== null && current !== null;
  prompt.disabled = !online || !current || active || submitting;
  send.disabled = !online || !current || active || submitting;
  newSession.disabled = !online || submitting;
  removeSession.hidden = !canDelete;
  removeSession.disabled = !online || !current || active || submitting;
  removeSession.title = active ? "Stop the run and wait for cleanup before deleting" : "Delete this session's history";
  confirmDelete.disabled = !online || submitting || !deleteTarget || deleteTarget.instance !== instance ||
    (current?.session_id === deleteTarget.snapshot.session_id && active);
  element("session-picker", HTMLSelectElement).disabled = !online || submitting;
  element("reconnect", HTMLButtonElement).disabled = submitting;
  document.querySelectorAll<HTMLButtonElement>(".session-button").forEach(button => { button.disabled = !online || submitting; });
  stop.hidden = !active;
  stop.disabled = !online || current?.runs.at(-1)?.status === "cancelling";
  element("conversation", HTMLElement).setAttribute("aria-busy", String(active));
}
function item<K extends keyof HTMLElementTagNameMap>(tag: K, className = "", content = ""): HTMLElementTagNameMap[K] {
  const value = document.createElement(tag); value.className = className; value.textContent = content; return value;
}
function renderSessions(): void {
  const nav = element("sessions", HTMLElement); nav.replaceChildren();
  const picker = element("session-picker", HTMLSelectElement); picker.replaceChildren();
  for (const session of sessions) {
    const button = item("button", "session-button" + (current?.session_id === session.session_id ? " selected" : ""), session.title);
    button.title = session.title; button.disabled = !online || submitting;
    button.addEventListener("click", () => { void select(session.session_id); });
    nav.append(button);
    const option = item("option", "", session.title); option.value = session.session_id;
    option.selected = current?.session_id === session.session_id; picker.append(option);
  }
}
function toolCard(tool: Tool): HTMLDetailsElement {
  const card = item("details", "tool-card"); card.dataset.toolId = tool.tool_call_id;
  const summary = item("summary");
  summary.append(item("span", "", "⌘"), item("strong", "", tool.name), item("span", "", tool.status));
  card.append(summary, item("pre", "", tool.arguments_json));
  const receipt = fileReceipt(tool.name, tool.output);
  if (receipt && tool.status === "succeeded") {
    card.append(item("p", "file-receipt", (receipt.created ? "Created " : "Edited ") + receipt.path),
      item("pre", "file-diff", receipt.diff),
      item("p", "file-receipt", "SHA-256 " + receipt.afterHash));
    if (receipt.truncated) card.append(item("p", "file-receipt", "Diff preview truncated; read the file for the full result."));
  } else if (tool.output || tool.error) card.append(item("pre", "", tool.output ?? tool.error ?? ""));
  return card;
}
function render(): void {
  if (!current) return;
  const view = current;
  const conversation = element("conversation", HTMLElement);
  const nearBottom = conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 80;
  element("session-title", HTMLElement).textContent = view.title;
  element("heading", HTMLHeadingElement).textContent = view.messages.length ? view.title : "A little context.\nA clear next step.";
  const status = element("run-status", HTMLDivElement), latest = view.runs.at(-1);
  status.textContent = latest?.status ?? "Ready";
  status.dataset.active = String(!!view.active_run_id);
  element("empty-state", HTMLDivElement).hidden = view.messages.length > 0;
  const messages = element("messages", HTMLDivElement);
  const opened = new Set(Array.from(messages.querySelectorAll<HTMLDetailsElement>("details[open]")).map(card => card.dataset.toolId));
  messages.replaceChildren();
  for (const message of view.messages) {
    const article = item("article", "message " + message.role);
    const label = item("div", "message-label");
    label.append(item("span", "avatar", message.role === "user" ? "Y" : "✦"),
      item("span", "", message.role === "user" ? "You" : "Vega-punk"));
    if (message.status !== "complete") label.append(item("span", "message-state", message.status));
    article.append(label);
    for (const part of message.parts) {
      if (part.type === "text") article.append(item("div", "message-content", part.text));
      else {
        const tool = view.tools.find(value => value.tool_call_id === part.tool_call_id);
        if (tool) { const card = toolCard(tool); card.open = opened.has(tool.tool_call_id); article.append(card); }
      }
    }
    messages.append(article);
  }
  const activity = element("activity", HTMLOListElement); activity.replaceChildren();
  for (const run of view.runs) {
    const started = item("li", "", "Run accepted"); started.append(item("small", "", run.run_id.slice(0, 8))); activity.append(started);
    for (const message of view.messages.filter(message => message.run_id === run.run_id && message.role === "assistant")) {
      activity.append(item("li", "", message.status === "streaming" ? "Model response streaming" :
        message.status === "complete" ? "Model response received" : "Model response " + message.status));
      for (const part of message.parts) if (part.type === "tool_call") {
        const tool = view.tools.find(tool => tool.tool_call_id === part.tool_call_id);
        if (tool) activity.append(item("li", "", tool.name + " · " + tool.status));
      }
    }
    if (run.status !== "running") activity.append(item("li", "", "Run " + run.status));
    if (run.error) activity.append(item("li", "", run.error));
    if (run.usage) {
      const usage = run.usage;
      activity.append(item("li", "", usage.input_tokens + " input · " + usage.output_tokens + " output tokens"));
      if (usage.cache_creation_input_tokens || usage.cache_read_input_tokens)
        activity.append(item("li", "", usage.cache_creation_input_tokens + " cache write · " + usage.cache_read_input_tokens + " cache read tokens"));
    }
  }
  element("event-count", HTMLSpanElement).textContent = view.seq + " events";
  const own = sessions.find(session => session.session_id === view.session_id);
  if (own) own.title = view.title;
  renderSessions(); controls();
  if (nearBottom) conversation.scrollTop = conversation.scrollHeight;
}
let renderFrame = 0;
function accept(value: Snapshot): void {
  current = value; stored("vega-session", value.session_id); controls();
  if (!renderFrame) renderFrame = requestAnimationFrame(() => {renderFrame = 0; render();});
}
function stopObserving(): void {
  generation++; observation?.abort(); observation = null;
  if (subscription && api) void api.rpc("subscription/close", {subscription_id: subscription}).catch(() => {});
  subscription = "";
}
async function select(identity: string): Promise<void> {
  if (!api) return;
  stopObserving();
  const ownGeneration = generation, activeApi = api;
  current = null; controls();
  observation = new AbortController();
  const signal = observation.signal;
  while (!signal.aborted && ownGeneration === generation) {
    try {
      const attached = record(await activeApi.rpc("session/attach", {session_id: identity}));
      if (signal.aborted || ownGeneration !== generation) return;
      if (attached.server_instance_id !== instance) throw new RpcError("Backend instance changed", "instance_changed");
      subscription = text(attached.subscription_id);
      accept(snapshot(attached.snapshot)); connection(true, "Backend connected");
      const response = await fetch(text(attached.events_path), {headers: activeApi.headers, signal});
      if (!response.ok || !response.body) throw new Error("Event stream unavailable");
      const ownSubscription = subscription;
      await consumeSse(response.body, value => {
        if (signal.aborted || ownGeneration !== generation || !current) return;
        accept(notification(value, instance, ownSubscription, current));
      });
      if (!signal.aborted) throw new Error("Event stream closed");
    } catch (error) {
      if (signal.aborted || ownGeneration !== generation) return;
      if (error instanceof RpcError && ["unauthorized", "instance_changed", "not_found", "storage_unavailable"].includes(error.kind)) {
        connection(false, "Reconnect required"); notice(error.message);
        if (error.kind === "unauthorized") dialog.showModal();
        else void connect(activeApi.token);
        return;
      }
      connection(false, "Reconnecting…");
      if (subscription) { void activeApi.rpc("subscription/close", {subscription_id: subscription}).catch(() => {}); subscription = ""; }
      await new Promise<void>(resolve => { const timer = setTimeout(resolve, 1000); signal.addEventListener("abort", () => {clearTimeout(timer); resolve();}, {once: true}); });
      // Reinitialize before reattaching, so a restarted process cannot reuse old state.
      try {
        const initialized = record(await activeApi.rpc("initialize", {supported_versions: [1], client: {name: "vega-punk-web", version: "0.1.0"}}));
        if (initialized.server_instance_id !== instance || initialized.storage_status === "failed") { void connect(activeApi.token); return; }
      } catch { /* The next attach retry handles an unavailable backend. */ }
    }
  }
}
async function createSession(): Promise<void> {
  if (!api || submitting) return;
  try {
    submitting = true; controls();
    const result = record(await api.rpc("session/create", {server_instance_id: instance, mutation_id: crypto.randomUUID(), workspace_id: "workspace"}));
    const identity = text(result.session_id);
    sessions.push({session_id: identity, title: "New session"});
    notice(""); void select(identity);
  } catch (error) { notice(error instanceof Error ? error.message : "Cannot create session"); }
  finally { submitting = false; controls(); }
}
async function connect(token: string): Promise<void> {
  stopObserving(); connection(false, "Connecting…");
  const candidate = new Api(token);
  try {
    const initialized = record(await candidate.rpc("initialize", {supported_versions: [1], client: {name: "vega-punk-web", version: "0.1.0"}}));
    if (initialized.protocol_version !== 1) throw new Error("Unsupported protocol version");
    if (!array(initialized.extensions).map(text).includes("vega.snapshot_notifications")) throw new Error("Backend does not support snapshot notifications");
    const storage = storageInfo(initialized);
    element("session-storage-note", HTMLDivElement).textContent = storage.note;
    canDelete = supportsSessionDelete(initialized);
    model = modelInfo(initialized);
    element("model-name", HTMLSpanElement).textContent = model.demo ? "Scripted model" : model.model;
    element("demo-badge", HTMLSpanElement).hidden = !model.demo;
    element("file-context", HTMLLabelElement).hidden = !model.demo;
    element("model-note", HTMLParagraphElement).textContent = model.demo
      ? "Runs locally · Demo model reads the selected file; it does not interpret arbitrary tasks."
      : "Agent runs locally · Prompts, conversation, and tool results are sent to Anthropic.";
    element("workspace-policy", HTMLSpanElement).textContent = model.allowCommands ? (model.allowEdits ? "Host commands + file edits enabled" : "Host commands enabled")
      : model.allowEdits ? "Workspace edits enabled" : "Read-only workspace tools";
    const nextInstance = text(initialized.server_instance_id);
    const previousInstance = stored("vega-instance");
    const recovery = restartNotice(previousInstance, nextInstance, storage.durable);
    if (recovery.clearSession) stored("vega-session", "");
    if (recovery.message) notice(recovery.message);
    instance = nextInstance; api = candidate;
    stored("vega-token", token); stored("vega-instance", instance);
    const workspace = record(array(initialized.workspaces)[0]);
    element("workspace-label", HTMLSpanElement).textContent = text(workspace.label);
    sessions = sessionList(await api.rpc("session/list", {}));
    dialog.close(); connection(true, "Backend connected");
    const saved = stored("vega-session"), selected = sessions.find(session => session.session_id === saved) ?? sessions[0];
    if (selected) void select(selected.session_id);
    else { clearSession(); notice(recovery.message || "No sessions. Choose New session to begin."); }
  } catch (error) {
    connection(false, "Backend unavailable");
    element("connect-error", HTMLParagraphElement).textContent = error instanceof Error ? error.message : "Connection failed";
    if (!dialog.open) dialog.showModal();
  }
}

function clearSession(): void {
  stopObserving(); current = null; stored("vega-session", ""); prompt.value = "";
  element("session-title", HTMLElement).textContent = "No session selected";
  element("heading", HTMLHeadingElement).textContent = "Start a new session.";
  element("messages", HTMLDivElement).replaceChildren();
  element("activity", HTMLOListElement).replaceChildren();
  element("event-count", HTMLSpanElement).textContent = "0 events";
  element("empty-state", HTMLDivElement).hidden = false;
  const status = element("run-status", HTMLDivElement);
  status.textContent = "Ready"; status.dataset.active = "false";
  renderSessions(); controls();
}
removeSession.addEventListener("click", () => {
  if (!current || !api || removeSession.disabled) return;
  deleteTarget = {snapshot: current, instance};
  element("delete-target", HTMLParagraphElement).textContent = current.title;
  controls(); deleteDialog.showModal();
});
element("keep-session", HTMLButtonElement).addEventListener("click", () => deleteDialog.close());
deleteDialog.addEventListener("close", () => { deleteTarget = null; controls(); });
element("delete-form", HTMLFormElement).addEventListener("submit", event => {
  event.preventDefault();
  const target = deleteTarget, activeApi = api;
  if (!target || !activeApi || confirmDelete.disabled) return;
  deleteDialog.close(); deleteTarget = null;
  submitting = true; stopObserving(); controls();
  void deleteSession(activeApi, target.instance, target.snapshot, crypto.randomUUID()).then(result => {
    if (api !== activeApi || instance !== target.instance) throw new Error("Backend changed. Reconnect to inspect the session.");
    sessions = result.sessions;
    if (result.removed) {
      clearSession();
      const next = sessions[0];
      if (next) void select(next.session_id);
    } else {
      void select(target.snapshot.session_id);
    }
    notice(result.message);
  }).catch(error => {
    connection(false, "Reconcile required");
    notice(error instanceof Error ? error.message : "Deletion outcome unknown. Reconnect to inspect sessions.");
  }).finally(() => {
    submitting = false; controls();
    if (!current && online) newSession.focus();
  });
});

form.addEventListener("submit", event => {
  event.preventDefault();
  if (!api || !model || !current || !online || submitting || current.active_run_id || !prompt.value.trim()) return;
  const activeApi = api, before = current, content = prompt.value;
  submitting = true; controls(); notice("");
  void activeApi.rpc("run/start", {
    server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: before.session_id, expected_seq: before.seq,
    input: [{type: "text", text: content}],
    extensions: runExtensions(model, element("instructions", HTMLInputElement).value,
      element("file-path", HTMLInputElement).value),
  }).then(() => { if (current?.session_id === before.session_id) prompt.value = ""; })
    .catch(error => {
      notice(error instanceof RpcError ? error.message : "Request outcome is unknown. Reconnecting will inspect the session; the task will not be automatically submitted again.");
      void select(before.session_id);
    }).finally(() => {submitting = false; controls();});
});
prompt.addEventListener("keydown", event => { if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {event.preventDefault(); if (!send.disabled) form.requestSubmit();} });
stop.addEventListener("click", () => {
  if (!api || !current?.active_run_id || stop.disabled) return;
  const before = current;
  stop.disabled = true;
  void api.rpc("run/cancel", {server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: before.session_id, run_id: before.active_run_id})
    .catch(error => {notice(error instanceof Error ? error.message : "Cancellation outcome unknown; inspect the session"); void select(before.session_id);});
});
element("session-picker", HTMLSelectElement).addEventListener("change", event => {
  const target = event.target;
  if (target instanceof HTMLSelectElement) void select(target.value);
});
newSession.addEventListener("click", () => {void createSession();});
element("reconnect", HTMLButtonElement).addEventListener("click", () => {if (api) void connect(api.token); else dialog.showModal();});
document.querySelectorAll<HTMLButtonElement>("[data-prompt]").forEach(button => {
  button.addEventListener("click", () => {
    prompt.value = button.dataset.prompt ?? "";
    element("file-path", HTMLInputElement).value = button.dataset.file ?? "README.md";
    prompt.focus();
  });
});
element("connect-form", HTMLFormElement).addEventListener("submit", event => {event.preventDefault(); void connect(element("access-token", HTMLInputElement).value);});
dialog.addEventListener("cancel", event => {event.preventDefault();});
window.addEventListener("pagehide", stopObserving);
const token = stored("vega-token");
if (token) void connect(token); else dialog.showModal();
