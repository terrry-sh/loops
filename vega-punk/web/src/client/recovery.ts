import {record} from "./protocol.ts";

export function storageInfo(value: unknown): {durable: boolean; note: string} {
  const v = record(value);
  const durable = v.capabilities === undefined ? false : record(v.capabilities).durable_sessions ?? false;
  if (typeof durable !== "boolean") throw new Error("Invalid session storage capability");
  const status = v.storage_status ?? "memory";
  if (status === "failed") throw new Error("Session storage failed. Restart the backend before continuing.");
  if (status !== "memory" && status !== "ready") throw new Error("Unsupported session storage status");
  if (durable !== (status === "ready")) throw new Error("Inconsistent session storage metadata");
  return {durable, note: durable ? "Sessions saved locally on this backend." : "Session state lives in this backend process."};
}
export function restartNotice(previous: string, next: string, durable: boolean): {clearSession: boolean; message: string} {
  const restarted = previous !== "" && previous !== next;
  return {
    clearSession: restarted && !durable,
    message: !restarted ? "" : durable
      ? "The backend restarted. Saved sessions are available; interrupted work was stopped. No task was resubmitted."
      : "The backend restarted. Previous sessions are unavailable; no task was resubmitted.",
  };
}
