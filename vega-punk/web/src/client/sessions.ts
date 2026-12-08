import {array, record, text} from "./protocol.ts";
import type {Snapshot, Summary} from "./protocol.ts";

interface SessionApi { rpc(method: string, params: object): Promise<unknown> }
export type DeleteTarget = Pick<Snapshot, "session_id" | "seq" | "active_run_id">;

export function supportsSessionDelete(initialized: unknown): boolean {
  return array(record(initialized).extensions).map(text).includes("vega.session_delete");
}
export function sessionList(value: unknown): Summary[] {
  const v = record(value), rows = array(v.sessions);
  if (rows.length > 16 || v.next_cursor !== null) throw new Error("Unsupported session listing");
  const sessions = rows.map(value => {
    const row = record(value), session_id = text(row.session_id);
    if (!session_id) throw new Error("Invalid session ID");
    return {session_id, title: text(row.title)};
  });
  if (new Set(sessions.map(session => session.session_id)).size !== sessions.length)
    throw new Error("Duplicate session ID");
  return sessions;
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
  try { sessions = sessionList(await api.rpc("session/list", {})); }
  catch { throw new Error("Cannot verify deletion. Reconnect to inspect sessions; deletion will not be retried automatically."); }
  const removed = !sessions.some(session => session.session_id === target.session_id);
  if (acknowledged && !removed) throw new Error("Session still exists after deletion was acknowledged. Reconnect before continuing.");
  return {sessions, removed, message: removed
    ? acknowledged ? "Session deleted. Workspace files are unchanged." : "Session is no longer present after refreshing. Workspace files are unchanged."
    : failure || "Session was not deleted. Review the latest state before trying again."};
}
