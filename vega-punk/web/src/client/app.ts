import {storageInfo, restartNotice} from "./recovery.ts";
import {deleteSession, listSessions, supportsSessionDelete} from "./sessions.ts";
import {fileReceipt} from "./files.ts";
import {modelInfo, runExtensions} from "./model.ts";
import {RequestInspector} from "./request-inspector.ts";
import type {ModelInfo} from "./model.ts";
import {Api, RpcError, array, consumeSse, historyPage, notification, record, snapshot, text} from "./protocol.ts";
import type {ArchivedRun, Snapshot, Summary, Tool} from "./protocol.ts";

function element<T extends HTMLElement>(id: string, kind: {new(): T}): T {
  const value = document.getElementById(id);
  if (!(value instanceof kind)) throw new Error("Missing element: " + id);
  return value;
}
const prompt = element("prompt", HTMLTextAreaElement), send = element("send", HTMLButtonElement);
const planOnly = element("plan-only", HTMLInputElement);
const sendLabel = element("send-label", HTMLSpanElement);
const queueButton = element("queue-follow-up", HTMLButtonElement);
const resumeQueue = element("resume-follow-ups", HTMLButtonElement);
const followUps = element("follow-ups", HTMLElement);
const followUpList = element("follow-up-list", HTMLOListElement);
const stop = element("cancel-run", HTMLButtonElement), newSession = element("new-session", HTMLButtonElement);
const dialog = element("connect-dialog", HTMLDialogElement), form = element("prompt-form", HTMLFormElement);
const questionForm = element("question-form", HTMLFormElement);
const questionAnswer = element("question-answer", HTMLTextAreaElement);
const answerButton = element("answer-question", HTMLButtonElement);
const questionOptions = element("question-options", HTMLDivElement);
const removeSession = element("delete-session", HTMLButtonElement), deleteDialog = element("delete-dialog", HTMLDialogElement);
const confirmDelete = element("confirm-delete", HTMLButtonElement);
const sessionSearch = element("session-search", HTMLInputElement);
const openHistory = element("open-history", HTMLButtonElement);
const historyDialog = element("history-dialog", HTMLDialogElement);
const historyOlder = element("history-older", HTMLButtonElement);
const historyNewer = element("history-newer", HTMLButtonElement);
const inspector = new RequestInspector({
  dialog: element("request-dialog", HTMLDialogElement), body: element("request-body", HTMLDivElement),
  status: element("request-status", HTMLParagraphElement), earlier: element("request-earlier", HTMLButtonElement),
  later: element("request-later", HTMLButtonElement), latest: element("request-latest", HTMLButtonElement),
});
let historyNavigation: {sessionId: string; last: number; ordinal: number} | null = null;
let deleteTarget: {snapshot: Snapshot; instance: string} | null = null;
let canDelete = false, canSteer = false, canInspect = false;
let canReview = false;
let canQueue = false, canFork = false, canExport = false;
let model: ModelInfo | null = null;
let api: Api | null = null, instance = "", current: Snapshot | null = null, sessions: Summary[] = [];
let observation: AbortController | null = null, subscription = "", generation = 0, submitting = false, online = false;
let displayedQuestion: string | null = null;
let displayedQueue = "";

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
planOnly.addEventListener("change", controls);
function controls(): void {
  const active = current?.active_run_id !== null && current !== null;
  const question = current?.question ?? null;
  const steerable = canSteer && current?.runs.at(-1)?.status === "running";
  const demoQuestion = element("demo-question", HTMLButtonElement);
  demoQuestion.hidden = model?.demoQuestion !== true || active;
  demoQuestion.disabled = !online || !current || submitting || active;
  prompt.disabled = send.disabled = !online || !current || submitting || question !== null || (active && !steerable);
  prompt.hidden = send.hidden = question !== null;
  queueButton.hidden = !canQueue || !active || question !== null;
  queueButton.disabled = !online || submitting || current?.runs.at(-1)?.status !== "running";
  sendLabel.textContent = active && canSteer ? "Steer" : planOnly.checked ? "Make plan" : "Run task";
  prompt.placeholder = active && canSteer ? "Guide the current run…" : "Give Vega-punk a task…";
  newSession.disabled = !online || submitting;
  removeSession.hidden = !canDelete;
  removeSession.disabled = !online || !current || active || submitting;
  openHistory.hidden = !current?.archived_runs;
  openHistory.disabled = !online || submitting;
  removeSession.title = active ? "Stop the run and wait for cleanup before deleting" : "Delete this session's history";
  confirmDelete.disabled = !online || submitting || !deleteTarget || deleteTarget.instance !== instance ||
    (current?.session_id === deleteTarget.snapshot.session_id && active);
  element("session-picker", HTMLSelectElement).disabled = !online || submitting;
  sessionSearch.disabled = !online || sessions.length === 0;
  element("reconnect", HTMLButtonElement).disabled = submitting;
  document.querySelectorAll<HTMLButtonElement>(".session-button").forEach(button => { button.disabled = !online || submitting; });
  stop.hidden = !active;
  stop.disabled = !online || current?.runs.at(-1)?.status === "cancelling";
  questionForm.hidden = question === null;
  const questionId = question?.question_id ?? null;
  if (displayedQuestion !== questionId) {
    displayedQuestion = questionId;
    questionAnswer.value = "";
    element("question-text", HTMLParagraphElement).textContent = question?.question ?? "";
    questionOptions.replaceChildren(...(question?.options ?? []).map(option => {
      const button = item("button", "", option);
      button.type = "button";
      button.addEventListener("click", () => {questionAnswer.value = option; questionAnswer.focus();});
      return button;
    }));
  }
  questionAnswer.disabled = answerButton.disabled = !online || submitting || question === null;
  for (const option of questionOptions.querySelectorAll("button")) option.disabled = answerButton.disabled;
  element("conversation", HTMLElement).setAttribute("aria-busy", String(active));
  renderFollowUps();
}
function item<K extends keyof HTMLElementTagNameMap>(tag: K, className = "", content = ""): HTMLElementTagNameMap[K] {
  const value = document.createElement(tag); value.className = className; value.textContent = content; return value;
}
function renderFollowUps(): void {
  const entries = current?.follow_ups ?? [];
  followUps.hidden = !canQueue || entries.length === 0;
  element("follow-up-heading", HTMLElement).textContent = current?.follow_ups_paused ? "Paused follow-ups" : "Queued follow-ups";
  resumeQueue.hidden = !current?.follow_ups_paused || current.active_run_id !== null;
  resumeQueue.disabled = !online || submitting;
  const key = JSON.stringify([current?.session_id, entries]);
  if (key !== displayedQueue) {
    displayedQueue = key;
    followUpList.replaceChildren(...entries.map(entry => {
      const row = item("li");
      const preview = entry.text.trim().replace(/\s+/g, " ");
      row.append(item("span", "", preview.length > 160 ? preview.slice(0, 157) + "…" : preview));
      const remove = item("button", "", "Remove");
      remove.type = "button";
      remove.setAttribute("aria-label", "Remove follow-up " + preview.slice(0, 60));
      remove.addEventListener("click", () => {void updateFollowUps("remove", entry.follow_up_id);});
      row.append(remove);
      return row;
    }));
  }
  for (const button of followUpList.querySelectorAll("button")) button.disabled = !online || submitting;
}

async function updateFollowUps(action: "remove" | "resume", followUpId: string): Promise<void> {
  if (!api || !current || !online || submitting) return;
  const identity = current.session_id;
  submitting = true; controls(); notice("");
  try {
    await api.rpc("session/follow_ups", {
      server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: identity,
      action, follow_up_id: followUpId,
    });
  } catch (error) {
    notice(error instanceof Error ? error.message : "Cannot update the queue");
    void select(identity);
  } finally {
    submitting = false; controls();
  }
}
function renderSessions(): void {
  const nav = element("sessions", HTMLElement); nav.replaceChildren();
  const picker = element("session-picker", HTMLSelectElement); picker.replaceChildren();
  const query = sessionSearch.value.trim().toLocaleLowerCase();
  for (const session of sessions) {
    if (session.title.toLocaleLowerCase().includes(query)) {
      const button = item("button", "session-button" + (current?.session_id === session.session_id ? " selected" : ""), session.title);
      button.title = session.title; button.disabled = !online || submitting;
      button.addEventListener("click", () => { void select(session.session_id); });
      nav.append(button);
    }
    const option = item("option", "", session.title); option.value = session.session_id;
    option.selected = current?.session_id === session.session_id; picker.append(option);
  }
  if (query && !nav.childElementCount) nav.append(item("p", "local-note", "No matching sessions."));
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
function renderTranscript(messages: HTMLDivElement, view: Snapshot | ArchivedRun, sessionId: string): void {
  const opened = new Set(Array.from(messages.querySelectorAll<HTMLDetailsElement>("details[open]")).map(card => card.dataset.toolId));
  messages.replaceChildren();
  for (const [index, message] of view.messages.entries()) {
    const article = item("article", "message " + message.role);
    const label = item("div", "message-label");
    label.append(item("span", "avatar", message.role === "user" ? "Y" : "✦"),
      item("span", "", message.message_id.includes(":job:") ? "Background job" : message.role === "user" ? "You" : "Vega-punk"));
    if (message.status !== "complete") label.append(item("span", "message-state", message.status));
    if (view.messages[index - 1]?.run_id !== message.run_id) {
      const actions = item("div", "run-actions");
      if (canInspect) {
        const inspect = item("button", "inspect-request", "Inspect request");
        inspect.type = "button";
        inspect.addEventListener("click", () => { if (api) inspector.open(api, sessionId, message.run_id); });
        actions.append(inspect);
      }
      const ordinal = "runs" in view
        ? view.archived_runs + view.runs.findIndex(run => run.run_id === message.run_id) + 1
        : view.ordinal;
      if (!("active_run_id" in view) || view.active_run_id !== message.run_id) {
        if (canReview) {
          const changes = item("button", "inspect-request", "Changes");
          changes.type = "button";
          changes.addEventListener("click", () => { void reviewChanges(sessionId, message.run_id); });
          actions.append(changes);
        }
        if (canFork) {
          const fork = item("button", "inspect-request", "Fork here");
          fork.type = "button";
          fork.addEventListener("click", () => {void forkSession(sessionId, ordinal);});
          actions.append(fork);
        }
        if (canExport) {
          const download = item("button", "inspect-request", "Export through here");
          download.type = "button";
          download.addEventListener("click", () => {void exportSession(sessionId, ordinal);});
          actions.append(download);
        }
      }
      if (actions.childElementCount) label.append(actions);
    }
    article.append(label);
    for (const part of message.parts) {
      if (part.type === "text") article.append(item("div", "message-content", part.text));
      else {
        const tool = view.tools.find(value => value.tool_call_id === part.tool_call_id);
        if (tool) { const card = toolCard(tool); card.open = opened.has(tool.tool_call_id); article.append(card); }
      }
    }
    messages.append(article);
    if (view.messages[index + 1]?.run_id !== message.run_id) {
      const run = "runs" in view ? view.runs.find(r => r.run_id === message.run_id) : view.run;
      if (run && (run.plan || run.todos.length)) {
        const card = item("article", "message checklist");
        card.append(item("strong", "", run.plan ? "Read-only plan" : "Checklist"));
        for (const todo of run.todos) {
          const marker = todo.status === "completed" ? "✓" : todo.status === "in_progress" ? "◉" : "○";
          const row = item("div", "message-content", marker + " " + todo.text);
          row.title = todo.status.replace("_", " ");
          card.append(row);
        }
        if (run.plan && run.todos.length && "runs" in view && !view.active_run_id) {
          const edit = item("button", "inspect-request", "Draft implementation task");
          edit.type = "button";
          edit.addEventListener("click", () => {
            if (prompt.value.trim()) { notice("Clear your current draft before loading a plan."); return; }
            prompt.value = "Implement this plan:\n" + run.todos.map(t => "- " + t.text).join("\n");
            planOnly.checked = false;
            controls();
            prompt.focus();
          });
          card.append(edit);
        }
        messages.append(card);
      }
      for (const steer of view.steering.filter(item => item.run_id === message.run_id)) {
        const card = item("article", "message user");
        const steerLabel = item("div", "message-label");
        steerLabel.append(item("span", "avatar", "Y"), item("span", "", "Steering"),
          item("span", "message-state", steer.status === "pending" ? "Waiting for next model request" : "Not delivered"));
        card.append(steerLabel, item("div", "message-content", steer.text));
        messages.append(card);
      }
    }
  }
}

async function reviewChanges(sessionId: string, runId: string): Promise<void> {
  if (!api || !current || current.session_id !== sessionId || !online) return;
  const client = api, target = {session_id: sessionId, run_id: runId};
  const version = {server_instance_id: instance, expected_seq: current.seq};
  const modal = element("changes-dialog", HTMLDialogElement);
  const files = element("changes-body", HTMLDivElement);
  const note = element("changes-note", HTMLParagraphElement);
  const undoAll = element("undo-all", HTMLButtonElement);
  const close = element("close-changes", HTMLButtonElement);
  const token = crypto.randomUUID();
  modal.dataset.review = token;
  modal.showModal();
  close.focus();
  async function load(path?: string | null): Promise<void> {
    const undo = path !== undefined;
    if (undo && !window.confirm("Restore " + (path === null ? "all checkpointed files" : JSON.stringify(path)) +
        " to the state before this run’s edits? Files created by this run will be removed.")) return;
    files.replaceChildren();
    undoAll.disabled = true;
    note.textContent = undo ? "Restoring…" : "Loading changes…";
    try {
      const response = undo
        ? await client.rpc("run/undo", {...target, ...version, path})
        : await client.rpc("run/changes", target);
      if (!modal.open || modal.dataset.review !== token) return;
      const entries = array(record(response).files).map(entry => {
        const f = record(entry);
        return {path: text(f.path), status: text(f.status), kind: text(f.kind), diff: text(f.diff)};
      });
      note.textContent = entries.length === 0 ? "No checkpointed edits for this run."
        : (undo ? "Restore complete. " : "") + "Only edit tools are tracked. Shell changes are excluded.";
      const conflicts = entries.some(f => f.status === "conflict");
      if (conflicts) note.textContent += " Changed files are marked as conflicts and cannot be restored.";
      undoAll.disabled = conflicts || !entries.some(f => f.status === "ready");
      undoAll.onclick = () => { void load(null); };
      for (const file of entries) {
        const row = item("section", "change-row");
        row.append(item("strong", "", file.path + " · " + file.kind + " · " + file.status));
        if (file.status === "ready") {
          const button = item("button", "inspect-request", "Undo file");
          button.type = "button";
          button.onclick = () => { void load(file.path); };
          row.append(button);
        }
        row.append(item("pre", "file-diff", file.diff));
        files.append(row);
      }
    } catch (error) {
      if (modal.dataset.review === token) {
        note.textContent = (error instanceof Error ? error.message : "Cannot read changes") +
          " Close and reopen Changes to check the current state.";
      }
    }
  }
  await load();
}

async function forkSession(sessionId: string, through: number): Promise<void> {
  if (!api || !online || submitting) return;
  submitting = true; controls(); notice("");
  try {
    const result = record(await api.rpc("session/fork", {
      server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: sessionId, through,
    }));
    const identity = text(result.session_id);
    const title = sessions.find(session => session.session_id === sessionId)?.title ?? "Session";
    sessions.push({session_id: identity, title: title.slice(0, 51) + " (fork)"});
    historyDialog.close();
    void select(identity);
  } catch (error) {
    notice(error instanceof Error ? error.message : "Cannot fork this session");
  } finally {
    submitting = false; controls();
  }
}

async function exportSession(sessionId: string, through: number): Promise<void> {
  if (!api || !online) return;
  try {
    const blob = await api.exportSession(sessionId, through);
    const url = URL.createObjectURL(blob);
    const link = item("a");
    link.href = url;
    link.download = "vega-" + sessionId.slice(0, 8) + "-run-" + through + ".jsonl";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 15000);
  } catch (error) {
    notice(error instanceof Error ? error.message : "Cannot export this session");
  }
}

async function showArchivedRun(ordinal: number): Promise<void> {
  const navigation = historyNavigation;
  if (!api || !navigation) return;
  const status = element("history-status", HTMLParagraphElement);
  const body = element("history-messages", HTMLDivElement);
  historyOlder.disabled = historyNewer.disabled = true;
  status.textContent = "Loading archived run…";
  try {
    const page = historyPage(await api.rpc("session/history", {
      session_id: navigation.sessionId, before: ordinal + 1,
    }));
    if (historyNavigation !== navigation || !historyDialog.open) return;
    if (!page.entry) {
      body.replaceChildren();
      status.textContent = "No archived runs.";
      return;
    }
    navigation.ordinal = page.entry.ordinal;
    status.textContent = "Archived run " + navigation.ordinal + " of " + navigation.last + " · " + page.entry.run.status;
    renderTranscript(body, page.entry, navigation.sessionId);
    if (page.entry.run.error) body.append(item("p", "message-content", page.entry.run.error));
    body.scrollTop = 0;
    historyOlder.disabled = page.next_before === null;
    historyNewer.disabled = navigation.ordinal >= navigation.last;
  } catch (error) {
    if (historyNavigation !== navigation || !historyDialog.open) return;
    status.textContent = error instanceof Error ? error.message : "Cannot load archived run.";
    historyOlder.disabled = navigation.ordinal <= 1;
    historyNewer.disabled = navigation.ordinal >= navigation.last;
  }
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
  renderTranscript(element("messages", HTMLDivElement), view, view.session_id);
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
  if (own && own.title !== view.title) {
    own.title = view.title;
    renderSessions();
  }
  controls();
  if (nearBottom) conversation.scrollTop = conversation.scrollHeight;
}
let renderFrame = 0;
function accept(value: Snapshot): void {
  const switched = current?.session_id !== value.session_id;
  current = value; stored("vega-session", value.session_id); controls();
  if (switched) renderSessions();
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
    const extensions = array(initialized.extensions).map(text);
    if (!extensions.includes("vega.snapshot_notifications")) throw new Error("Backend does not support snapshot notifications");
    const storage = storageInfo(initialized);
    element("session-storage-note", HTMLDivElement).textContent = storage.note;
    canDelete = supportsSessionDelete(initialized);
    element("plan-option", HTMLLabelElement).hidden = !extensions.includes("vega.plan");
    canSteer = extensions.includes("vega.run_steer");
    canReview = extensions.includes("vega.changes");
    canInspect = extensions.includes("vega.run_inspection");
    canQueue = extensions.includes("vega.follow_ups");
    canFork = extensions.includes("vega.session_fork");
    canExport = extensions.includes("vega.session_export");
    model = modelInfo(initialized);
    element("model-name", HTMLSpanElement).textContent = model.demo ? "Scripted model" : model.model;
    element("demo-badge", HTMLSpanElement).hidden = !model.demo;
    const demoFile = model.demo && extensions.includes("vega.demo_file");
    element("file-context", HTMLLabelElement).hidden = !demoFile;
    element("file-suggestions", HTMLDivElement).hidden = model.demo && !demoFile;
    const demoActions = [];
    if (demoFile) demoActions.push("show the selected file");
    if (model.demoQuestion) demoActions.push("ask a test question");
    element("model-note", HTMLParagraphElement).textContent = !model.demo
      ? "Agent runs locally · Prompts, conversation, and tool results go to the selected provider."
      : demoActions.length
        ? "The offline demo can " + demoActions.join(" or ") + "."
        : "For the offline demo, enable a file reader or question in vega-punk config and restart.";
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
    sessions = await listSessions(api);
    dialog.close(); connection(true, "Backend connected");
    const saved = stored("vega-session"), selected = sessions.find(session => session.session_id === saved) ?? sessions.at(-1);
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
  const queued = event.submitter === queueButton;
  const demoQuestion = event.submitter === element("demo-question", HTMLButtonElement);
  if (!api || !model || !current) return;
  if (demoQuestion) {
    if (!online || submitting || !model.demoQuestion || current.active_run_id !== null) return;
  } else if ((queued ? queueButton.disabled || queueButton.hidden : send.disabled) || !prompt.value.trim()) return;
  const activeApi = api, before = current, content = demoQuestion ? "Test a watch question" : prompt.value;
  const common = {
    server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: before.session_id,
    input: [{type: "text", text: content}],
  };
  submitting = true; controls(); notice("");
  const extensions = demoQuestion
    ? {"vega.demo": {ask_question: true}}
    : runExtensions(model, element("instructions", HTMLInputElement).value,
      element("file-path", HTMLInputElement).value, planOnly.checked);
  const submission = queued
    ? activeApi.rpc("session/follow_ups", {...common, action: "add", run_id: before.active_run_id, extensions})
    : before.active_run_id === null
    ? activeApi.rpc("run/start", {
      ...common, expected_seq: before.seq, extensions,
    })
    : activeApi.rpc("run/steer", {...common, run_id: before.active_run_id});
  void submission.then(() => {
    if (!demoQuestion && current?.session_id === before.session_id && prompt.value === content) prompt.value = "";
  })
    .catch(error => {
      notice(error instanceof RpcError ? error.message : "Request outcome is unknown. Reconnecting will inspect the session; the task will not be automatically submitted again.");
      void select(before.session_id);
    }).finally(() => {submitting = false; controls();});
});
prompt.addEventListener("keydown", event => {
  if (event.key !== "Enter") return;
  if (event.altKey && !queueButton.hidden && !queueButton.disabled) {
    event.preventDefault(); form.requestSubmit(queueButton);
  } else if (event.metaKey || event.ctrlKey) {
    event.preventDefault(); if (!send.disabled) form.requestSubmit(send);
  }
});
resumeQueue.addEventListener("click", () => {
  const next = current?.follow_ups[0];
  if (next) void updateFollowUps("resume", next.follow_up_id);
});
questionForm.addEventListener("submit", event => {
  event.preventDefault();
  if (!api || !current?.question || answerButton.disabled || !questionAnswer.value.trim()) return;
  const before = current, question = current.question;
  submitting = true; controls(); notice("");
  void api.rpc("run/answer_question", {
    server_instance_id: instance, mutation_id: crypto.randomUUID(), session_id: before.session_id,
    run_id: question.run_id, question_id: question.question_id, answer: questionAnswer.value,
  }).catch(error => {
    notice(error instanceof Error ? error.message : "Could not send the answer");
    if (!(error instanceof RpcError) || error.kind !== "invalid_params") void select(before.session_id);
  }).finally(() => {submitting = false; controls();});
});
questionAnswer.addEventListener("keydown", event => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
    event.preventDefault();
    if (!answerButton.disabled) questionForm.requestSubmit();
  }
});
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
sessionSearch.addEventListener("input", renderSessions);
openHistory.addEventListener("click", () => {
  if (!current?.archived_runs || openHistory.disabled) return;
  const last = current.archived_runs;
  historyNavigation = {sessionId: current.session_id, last, ordinal: last};
  element("history-messages", HTMLDivElement).replaceChildren();
  historyDialog.showModal();
  void showArchivedRun(last);
});
historyOlder.addEventListener("click", () => {
  if (historyNavigation) void showArchivedRun(historyNavigation.ordinal - 1);
});
historyNewer.addEventListener("click", () => {
  if (historyNavigation) void showArchivedRun(historyNavigation.ordinal + 1);
});
historyDialog.addEventListener("close", () => { historyNavigation = null; });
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
