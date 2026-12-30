import {array, record, text} from "./protocol.ts";
import type {Snapshot, Summary} from "./protocol.ts";

interface SessionApi { rpc(method: string, params: object): Promise<unknown> }
export type DeleteTarget = Pick<Snapshot, "session_id" | "seq" | "active_run_id">;

export async function listSessions(api: SessionApi): Promise<Summary[]> {
  const sessions = new Map<string, Summary>();
  let cursor: string | null = null;
  do {
    const page = record(await api.rpc("session/list", cursor === null ? {} : {cursor}));
    const rows = array(page.sessions);
    if (rows.length > 16) throw new Error("Unsupported session listing");
    for (const value of rows) {
      const row = record(value), session_id = text(row.session_id);
      if (!session_id || sessions.has(session_id)) throw new Error("Invalid or duplicate session ID");
      sessions.set(session_id, {session_id, title: text(row.title), active: row.active_run_id != null,
        ...(row.forked_from != null ? {parent_id: text(record(row.forked_from).session_id)} : {})});
    }
    cursor = page.next_cursor === null ? null : text(page.next_cursor);
    if (cursor !== null && (rows.length === 0 || cursor !== record(rows.at(-1)).session_id))
      throw new Error("Invalid session page cursor");
  } while (cursor !== null);
  return Array.from(sessions.values());
}
export async function deleteSession(
  api: SessionApi, instance: string, target: DeleteTarget, mutationId: string,
): Promise<{sessions: Summary[]; removed: boolean; message: string}> {
  if (target.active_run_id !== null) throw new Error("Stop the run and wait for cleanup before deleting.");
  let acknowledged = false, failure = "";
  try {
    const result = record(await api.rpc("session/delete", {
      server_instance_id: instance, mutation_id: mutationId,
      session_id: target.session_id, expected_seq: target.seq,
    }));
    if (result.session_id !== target.session_id || result.deleted !== true)
      throw new Error("Invalid deletion receipt");
    acknowledged = true;
  } catch (error) {
    failure = error instanceof Error ? error.message : "Deletion outcome unknown";
  }
  // Read after every outcome. Never retry the mutation or create replacement work.
  let sessions: Summary[];
  try { sessions = await listSessions(api); }
  catch { throw new Error("Cannot verify deletion. Reconnect to inspect sessions; deletion will not be retried automatically."); }
  const removed = !sessions.some(session => session.session_id === target.session_id);
  if (acknowledged && !removed) throw new Error("Session still exists after deletion was acknowledged. Reconnect before continuing.");
  return {sessions, removed, message: removed
    ? acknowledged ? "Session deleted. Workspace files are unchanged." : "Session is no longer present after refreshing. Workspace files are unchanged."
    : failure || "Session was not deleted. Review the latest state before trying again."};
}

export type Rewind = { kind: "undo"; firstRun?: number } | { kind: "redo" };
export type BranchAction = { kind: "tree" } | Rewind;
export interface RollbackPreview {
  incomplete?: boolean;
  prompt: string;
  files: { path: string; diff: string; status: string }[];
}

export function branchRows(sessions: readonly Summary[]) {
  const ids = new Set(sessions.map(item => item.session_id));
  const children = new Map<string | undefined, Summary[]>();
  for (const item of sessions) {
    const parent = item.parent_id && ids.has(item.parent_id) ? item.parent_id : undefined;
    const siblings = children.get(parent);
    if (siblings) siblings.push(item);
    else children.set(parent, [item]);
  }
  // Preserve server order at each depth, even for children listed before their parent.
  const rows: { item: Summary; depth: number }[] = [];
  const stack = (children.get(undefined) ?? []).map(item => ({ item, depth: 0 })).reverse();
  const seen = new Set<string>();
  while (stack.length) {
    const row = stack.pop()!;
    const id = row.item.session_id;
    if (seen.has(id)) continue;
    seen.add(id);
    rows.push(row);
    const branches = children.get(id);
    if (!branches) continue;
    for (let i = branches.length - 1; i >= 0; i--) {
      stack.push({ item: branches[i]!, depth: row.depth + 1 });
    }
  }
  return rows;
}

export async function summarizeBranch(api: SessionApi, source: string, target: string, focus: string) {
  const reply = record(await api.rpc("session/summarize_branch", {
    session_id: source, target_id: target, focus,
  }));
  return text(reply.text);
}

export async function rollbackSession(
  api: SessionApi, instance: string, sessionId: string, seq: number, action: Rewind, confirm: boolean,
) {
  const reply = record(await api.rpc("session/rollback", {
    session_id: sessionId, expected_seq: seq, server_instance_id: instance,
    first_run: action.kind === "undo" ? action.firstRun : undefined,
    redo: action.kind === "redo", confirm,
  }));
  if (confirm) return { applied: true as const, id: text(reply.session_id), prompt: text(reply.prompt) };
  const files = array(reply.files).map(value => {
    const file = record(value);
    return { path: text(file.path), diff: text(file.diff), status: text(file.status) };
  });
  return { applied: false as const, prompt: text(reply.prompt), files, ...(reply.incomplete === true ? {incomplete: true} : {}) };
}
