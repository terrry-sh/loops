import {record, text} from "./protocol.ts";

export interface FileReceipt { path: string; created: boolean; afterHash: string; diff: string; truncated: boolean }
export function fileReceipt(name: string, output: string | null): FileReceipt | null {
  if (!["edit", "write", "edit_file", "create_file"].includes(name) || output === null) return null;
  try {
    const value = record(JSON.parse(output) as unknown);
    const path = text(value.path), afterHash = text(value.after_sha256), diff = text(value.diff);
    if (!/^[a-f0-9]{64}$/.test(afterHash) || typeof value.created !== "boolean" ||
        typeof value.diff_truncated !== "boolean" || typeof value.bytes_written !== "number" ||
        !Number.isSafeInteger(value.bytes_written) || value.bytes_written < 0 ||
        (value.before_sha256 !== null && !/^[a-f0-9]{64}$/.test(text(value.before_sha256)))) return null;
    return {path, afterHash, diff, created:value.created, truncated:value.diff_truncated};
  } catch { return null; }
}
