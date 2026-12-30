import {array, record, text} from "./protocol.ts";

export interface ModelInfo {
  provider: string;
  providers: string[];
  reasoning: string;
  model: string;
  allowEdits: boolean;
  allowCommands: boolean;
}
export function modelInfo(value: unknown): ModelInfo {
  const v = record(value), provider = text(v.provider), model = text(v.model);
  const providers = array(v.providers ?? []).map(text);
  const extensions = array(v.extensions).map(text);
  if (!extensions.includes("vega.run")) throw new Error("Backend lacks run options");
  const policy = v.execution_policy ?? "read_only";
  if (policy !== "read_only" && policy !== "workspace_edits" && policy !== "host_commands") throw new Error("Unsupported execution policy");
  const edits = v.file_edits === undefined ? (policy === "workspace_edits") : v.file_edits;
  if (typeof edits !== "boolean") throw new Error("Invalid file-edit policy");
  return {
    provider, providers, model, reasoning: text(v.reasoning ?? "default"),
    allowEdits: edits, allowCommands: policy === "host_commands",
  };
}
