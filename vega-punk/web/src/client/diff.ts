import { array, record, text } from "./protocol";

export function changes(response: unknown) {
  return array(record(response).files).map(file => {
    const f = record(file);
    return { path: text(f.path), status: text(f.status), kind: text(f.kind), diff: text(f.diff) };
  });
}

// Align adjacent removal/addition blocks in the unified preview. Never infer
// file contents or patchability from a potentially truncated preview.
export function diffRows(diff: string, split: boolean) {
  const rows: { left: string; right?: string }[] = [];
  let hunk = false;
  const lines = diff.split("\n");
  for (let i = 0; i < lines.length;) {
    const line = lines[i++]!;
    if (line.startsWith("@@")) hunk = true;
    if (!split || !hunk || (!line.startsWith("-") && !line.startsWith("+"))) {
      rows.push({ left: line, right: split && hunk && line.startsWith(" ") ? line : undefined });
      continue;
    }
    const before: string[] = [], after: string[] = [];
    i--;
    while (lines[i]?.startsWith("-")) before.push(lines[i++]!);
    while (lines[i]?.startsWith("+")) after.push(lines[i++]!);
    for (let j = 0; j < Math.max(before.length, after.length); j++)
      rows.push({ left: before[j] ?? "", right: after[j] ?? "" });
  }
  return rows;
}

type Change = ReturnType<typeof changes>[number];
export interface Directory {
  folders: Map<string, Directory>;
  files: Change[];
}

export function fileTree(files: Change[], query: string) {
  const folder = (): Directory => ({ folders: new Map(), files: [] });
  const root = folder();
  for (const file of files) {
    if (!file.path.toLowerCase().includes(query.trim().toLowerCase())) continue;
    let parent = root;
    for (const name of file.path.split("/").slice(0, -1)) {
      const child = parent.folders.get(name) ?? folder();
      parent.folders.set(name, child);
      parent = child;
    }
    parent.files.push(file);
  }
  return root;
}
