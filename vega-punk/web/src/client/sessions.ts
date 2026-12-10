import {array, record, text} from "./protocol.ts";
import type {Snapshot, Summary} from "./protocol.ts";

interface SessionApi { rpc(method: string, params: object): Promise<unknown> }
export type DeleteTarget = Pick<Snapshot, "session_id" | "seq" | "active_run_id">;

export function supportsSessionDelete(initialized: unknown): boolean {
  return array(record(initialized).extensions).map(text).includes("vega.session_delete");
}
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
      sessions.set(session_id, {session_id, title: text(row.title)});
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
