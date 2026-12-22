import {array, record, text} from "./protocol.ts";

export interface ModelInfo {
  provider: "demo" | "anthropic" | "copilot";
  model: string;
  demo: boolean;
  demoQuestion: boolean;
  allowEdits: boolean;
  allowCommands: boolean;
}
export function modelInfo(value: unknown): ModelInfo {
  const v = record(value), provider = text(v.provider), model = text(v.model);
  if (provider !== "demo" && provider !== "anthropic" && provider !== "copilot") throw new Error("Unsupported model provider");
  const extensions = array(v.extensions).map(text);
  if (!extensions.includes("vega.run")) throw new Error("Backend lacks run options");
  if (provider === "demo" && !extensions.includes("vega.demo")) throw new Error("Backend lacks demo options");
  const policy = v.execution_policy ?? "read_only";
  if (policy !== "read_only" && policy !== "workspace_edits" && policy !== "host_commands") throw new Error("Unsupported execution policy");
  const edits = v.file_edits === undefined ? (policy === "workspace_edits") : v.file_edits;
  if (typeof edits !== "boolean") throw new Error("Invalid file-edit policy");
  const demo = provider === "demo";
  return {
    provider, model, demo, demoQuestion: demo && extensions.includes("vega.demo_question"),
    allowEdits: edits, allowCommands: policy === "host_commands",
  };
}
export function runExtensions(info: ModelInfo, instructions: string, readPath: string, plan: boolean): object {
  const options = plan ? {instructions, plan} : {instructions};
  return info.demo
    ? {"vega.run": options, "vega.demo": {read_path: readPath}}
    : {"vega.run": options};
}
