import { Api, RpcError, array, consumeSse, notification, record, snapshot, text } from "../client/protocol";
import type { Snapshot, Summary } from "../client/protocol";
import { listSessions, deleteSession, type BranchAction } from "../client/sessions";
import { restartNotice, storageInfo } from "../client/recovery";
import { modelInfo, type ModelInfo } from "../client/model";

export function stored(key: string, value?: string) {
  try {
    if (value !== undefined) sessionStorage.setItem(key, value);
    return sessionStorage.getItem(key) ?? "";
  } catch { return value ?? ""; }
}
export function message(error: unknown) {
  return error instanceof Error ? error.message : "Request failed";
}
function savedTabs(): string[] {
  try { return array(JSON.parse(stored("vega-tabs"))).map(text); }
  catch { return []; }
}
const initialize = { supported_versions: [1], client: { name: "vega-punk-web", version: "0.2.0" } };
export interface Attachment { name: string; url: string; size: number }
const blank = () => ({ images: [] as Attachment[], reading: false, prompt: "", instructions: "", plan: false });

class Session {
  api = $state.raw<Api>();
  instance = "";
  workspace = $state("");
  storage = $state("");
  model = $state.raw<ModelInfo>();
  extensions = $state.raw<string[]>([]);
  sessions = $state<Summary[]>([]);
  tabs = $state<string[]>([]);
  selected = $state("");
  current = $state.raw<Snapshot>();
  drafts = $state<Record<string, ReturnType<typeof blank>>>({});
  draft = $derived(this.drafts[this.selected]);
  phase = $state<"Disconnected" | "Connecting" | "Connected" | "Reconnecting" | "Reconnect required">("Disconnected");
  online = $derived(this.phase === "Connected");
  busy = $state(false);
  ready = $derived(this.online && !this.busy);
  branchAction = $state<BranchAction>();
  notice = $state("");
  commands = $state.raw<{slash: string; description: string}[]>([]);

  async reloadConfig(show = true) {
    const api = this.api;
    if (!api || !this.has("extensions")) return;
    try {
      const data = record(await api.rpc("config/reload", {}));
      if (this.api !== api) return;
      this.commands = array(data.commands).map(value => {
        const item = record(value);
        return {slash: text(item.slash), description: text(item.description)};
      });
      const tools = array(data.tools).map(text);
      if (this.model) this.model = {...this.model, allowEdits: data.file_edits === true, allowCommands: data.host_commands === true};
      if (data.warning) this.notice = text(data.warning);
      else if (show) this.notice = `Reloaded ${this.commands.length} commands and ${tools.length} tools`;
    } catch (error) {
      this.commands = [];
      this.notice = message(error);
    }
  }
  error = $state("");
  panel = $state<"Activity" | "Changes" | "History" | "Inspect" | "">("");
  run = $state("");
  private stream?: AbortController;
  private subscription = "";
  private epoch = 0;

  has(name: string) { return this.extensions.includes("vega." + name); }
  show(panel: typeof this.panel, run = "") {
    this.run = run;
    this.panel = panel;
  }

  disconnect() {
    this.epoch++;
    this.stream?.abort();
    this.closeSubscription(this.api, this.subscription);
    this.subscription = "";
  }
  private closeSubscription(api: Api | undefined, id: string) {
    if (api && id) void api.rpc("subscription/close", { subscription_id: id }).catch(() => {});
  }

  async connect(token: string) {
    this.disconnect();
    const epoch = this.epoch;
    this.error = "";
    this.phase = "Connecting";
    const api = new Api(token);
    try {
      const info = record(await api.rpc("initialize", initialize));
      const extensions = array(info.extensions).map(text);
      if (info.protocol_version !== 1 || !extensions.includes("vega.snapshot_notifications"))
        throw new Error("Unsupported backend protocol");
      const storage = storageInfo(info);
      const instance = text(info.server_instance_id);
      const restart = restartNotice(stored("vega-instance"), instance, storage.durable);
      const sessions = await listSessions(api);
      if (epoch !== this.epoch) return;
      this.model = modelInfo(info);
      this.workspace = text(record(array(info.workspaces)[0]).label);
      this.extensions = extensions;
      this.storage = storage.note;
      this.instance = instance;
      this.api = api;
      this.sessions = sessions;
      stored("vega-token", token);
      stored("vega-instance", instance);
      if (restart.clearSession) {
        stored("vega-session", "");
        stored("vega-tabs", "[]");
        this.drafts = {};
      }
      this.notice = restart.message;
      this.commands = [];
      void this.reloadConfig(false);
      this.tabs = savedTabs().filter(id => sessions.some(s => s.session_id === id));
      const selected = sessions.find(s => s.session_id === stored("vega-session"));
      const explicitlyClosed = stored("vega-tabs") === "[]" && !stored("vega-session") && !restart.clearSession;
      this.select(explicitlyClosed ? "" : selected?.session_id ?? this.tabs.at(-1) ?? sessions.at(-1)?.session_id ?? "");
    } catch (error) {
      if (epoch !== this.epoch) return;
      this.phase = "Disconnected";
      this.error = message(error);
    }
  }

  // Background tabs only need the server's summary. They never own a run.
  async refresh() {
    const api = this.api, epoch = this.epoch;
    if (!api || !this.ready) return;
    try {
      const rows = await listSessions(api);
      if (epoch !== this.epoch || !this.ready) return;
      this.sessions = rows;
      this.tabs = this.tabs.filter(id => rows.some(row => row.session_id === id));
      if (this.selected && !this.tabs.includes(this.selected)) this.select(this.tabs.at(-1) ?? "");
    } catch (error) {
      if (epoch === this.epoch && error instanceof RpcError && error.kind === "unauthorized")
        void this.connect(api.token);
    }
  }

  close(id: string) {
    this.tabs = this.tabs.filter(t => t !== id);
    stored("vega-tabs", JSON.stringify(this.tabs));
    if (id === this.selected) this.select(this.tabs.at(-1) ?? "");
  }

  select(id: string) {
    this.disconnect();
    this.show("");
    this.current = undefined;
    this.selected = stored("vega-session", id);
    this.phase = "Connected";
    if (id && !this.tabs.includes(id)) this.tabs.push(id);
    stored("vega-tabs", JSON.stringify(this.tabs));
    if (!id || !this.api) return;
    this.drafts[id] ??= blank();
    this.stream = new AbortController();
    void this.observe(this.api, id, this.stream.signal);
  }

  private accept(next: Snapshot) {
    this.current = next;
    const summary = this.sessions.find(s => s.session_id === next.session_id);
    if (summary) {
      summary.title = next.title;
      summary.active = !!next.active_run_id;
    }
  }

  // Reattach for a complete Python-owned snapshot after any gap or lost stream.
  private async observe(api: Api, id: string, signal: AbortSignal) {
    while (!signal.aborted) {
      try {
        const result = record(await api.rpc("session/attach", { session_id: id }));
        const sub = text(result.subscription_id);
        if (signal.aborted) { this.closeSubscription(api, sub); return; }
        this.subscription = sub;
        if (result.server_instance_id !== this.instance) return void this.connect(api.token);
        const initial = snapshot(result.snapshot);
        if (initial.session_id !== id) throw new Error("Wrong session returned");
        this.accept(initial);
        this.phase = "Connected";
        const response = await fetch(text(result.events_path), { headers: api.headers, signal });
        if (!response.ok || !response.body) throw new Error("Event stream unavailable");
        await consumeSse(response.body, event => {
          if (!signal.aborted && this.current) this.accept(notification(event, this.instance, sub, this.current));
        });
        if (!signal.aborted) throw new Error("Stream closed");
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof RpcError && ["unauthorized", "not_found", "storage_unavailable"].includes(error.kind))
          return void this.connect(api.token);
        this.phase = "Reconnecting";
        this.closeSubscription(api, this.subscription);
        this.subscription = "";
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    }
  }

  async mutate(method: string, params: object) {
    if (!this.api || !this.ready) return;
    const epoch = this.epoch;
    this.busy = true;
    this.notice = "";
    try {
      const result = await this.api.rpc(method, {
        server_instance_id: this.instance, mutation_id: crypto.randomUUID(), ...params,
      });
      if (epoch === this.epoch) return record(result);
    } catch (error) {
      if (epoch === this.epoch) {
        this.notice = error instanceof RpcError ? error.message : "Outcome unknown. Checking the session without retrying.";
        this.select(this.selected);
      }
    } finally { this.busy = false; }
    // The backend may have created a session even if its reply was lost.
    if (method === "session/create" || method === "session/fork") void this.refresh();
  }

  async create(through?: number, messageId?: string, before = false) {
    const parentId = this.selected;
    const result = through === undefined
      ? await this.mutate("session/create", { workspace_id: "workspace" })
      : await this.mutate("session/fork", { session_id: this.selected, through, ...(messageId ? { message_id: messageId, before_message: before } : {}) });
    if (!result) return;
    const id = text(result.session_id);
    this.sessions.push({ session_id: id, title: "New session", active: false, ...(through !== undefined ? {parent_id: parentId} : {}) });
    this.select(id);
  }

  async rename(session_id: string, expected_seq: number, title: string) {
    return this.mutate("session/rename", { session_id, expected_seq, title });
  }

  async compact() {
    const view = this.current;
    if (!view || view.active_run_id) return;
    await this.mutate("run/start", { session_id: view.session_id, expected_seq: view.seq, input: [{ type: "text", text: "/compact" }] });
  }

  async remove(target: Snapshot) {
    if (!this.api || !this.ready || target.session_id !== this.selected || this.current?.active_run_id) return;
    this.busy = true;
    this.disconnect();
    this.show("");
    try {
      const result = await deleteSession(this.api, this.instance, target, crypto.randomUUID());
      this.sessions = result.sessions;
      if (result.removed) {
        delete this.drafts[target.session_id];
        this.tabs = this.tabs.filter(id => id !== target.session_id);
      }
      this.select(result.removed ? this.tabs.at(-1) ?? this.sessions.at(-1)?.session_id ?? "" : target.session_id);
      this.notice = result.message;
    } catch (error) {
      this.phase = "Reconnect required";
      this.notice = message(error);
    } finally { this.busy = false; }
  }

  async submit(kind: "send" | "queue") {
    const view = this.current, draft = this.draft, model = this.model;
    if (!view || !draft || !model || view.question) return;
    const content = draft.prompt;
    const images = draft.images;
    if (draft.reading || (!content.trim() && !images.length)) return;
    const rewind = /^\/undo(?:\s+([0-9]{1,15}))?$/.exec(content.trim());
    if (kind === "send" && (rewind || ["/tree", "/redo"].includes(content.trim()))) {
      draft.prompt = "";
      this.branchAction = rewind
        ? { kind: "undo", firstRun: rewind[1] ? Number(rewind[1]) : undefined }
        : { kind: content.trim() === "/tree" ? "tree" : "redo" };
      return;
    }
    const input = [
      ...images.map(image => ({type: "image", media_type: image.url.slice(5, image.url.indexOf(";")), data: image.url.split(",")[1]})),
      ...(content.trim() ? [{type: "text", text: content}] : []),
    ];
    const params = { session_id: view.session_id, input };
    const extensions = {"vega.run": {instructions: draft.instructions, plan: draft.plan}};
    const result = kind === "queue"
      ? await this.mutate("session/follow_ups", { ...params, action: "add", run_id: view.active_run_id, extensions })
      : view.active_run_id
        ? await this.mutate("run/steer", { ...params, run_id: view.active_run_id })
        : await this.mutate("run/start", { ...params, expected_seq: view.seq, extensions });
    if (result) {
      if (draft.prompt === content) draft.prompt = "";
      if (draft.images === images) draft.images = [];
    }
  }

  async download(through: number) {
    if (!this.api) return;
    const id = this.selected;
    try {
      const blob = await this.api.exportSession(id, through);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `vega-${id.slice(0, 8)}-run-${through}.jsonl`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 15000);
    } catch (error) { this.notice = message(error); }
  }
}

export const session = new Session();
