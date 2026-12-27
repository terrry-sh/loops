import { expect, test, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { once } from "node:events";
import { diffRows } from "../src/client/diff";
import { notification, snapshot, SseParser } from "../src/client/protocol";

let root: string, server: ChildProcess, token: string;
const port = 17000 + process.pid % 20000;
const base = "http://127.0.0.1:" + port;

test.beforeAll(async () => {
  root = await mkdtemp(join(tmpdir(), "vega-web-"));
  await mkdir(join(root, "vega-punk"));
  await writeFile(join(root, "vega-punk/tools.json"), JSON.stringify({ enabled: ["bash", "read", "question", "edit"] }));
  await writeFile(join(root, "README.md"), "# Hello\n\n```python\nprint(42)\n```\n<img src=x onerror=alert(1)>\n[bad](javascript:alert(1))");
  server = spawn(resolve("../../.venv/bin/vega-punk"), [
    "serve", "--root", root, "--web-dist", resolve("dist"), "--port", String(port),
    "--no-commands", "--ephemeral", "--provider", "demo",
  ], { env: { ...process.env, XDG_CONFIG_HOME: root }, stdio: ["ignore", "pipe", "inherit"] });
  const [output] = await once(server.stdout!, "data");
  token = /Access token: (\S+)/.exec(String(output))![1]!;
});

test.afterAll(async () => {
  server?.kill();
  await rm(root, { recursive: true, force: true });
});

async function connect(page: Page) {
  page.on("pageerror", error => { throw error; });
  page.on("console", msg => { if (msg.text().includes("Content Security Policy")) throw new Error(msg.text()); });
  await page.goto(base);
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await page.getByRole("button", { name: "New session tab" }).click();
  await expect(page.locator(".tab.chosen")).toContainText("New session");
  await expect(page.locator("#prompt")).toHaveValue("");
}

test("real session, tool output, Markdown, inspector and tab restoration", async ({ page }) => {
  await connect(page);
  await page.getByRole("button", { name: "Read README.md" }).click();
  await page.locator("#prompt").press("Enter");
  await expect(page.locator(".turn").last()).toContainText("completed");
  await page.locator(".tool summary").click();
  await expect(page.locator(".tool")).toContainText("Hello");
  await expect(page.locator(".prose h1")).toHaveText("Hello");
  await expect(page.locator(".prose pre code span").first()).toBeVisible();
  await expect(page.locator(".prose img, .prose a")).toHaveCount(0);
  await page.getByText("Inspect request", { exact: true }).click();
  await expect(page.locator(".panel")).toContainText("System instructions");
  await page.getByText("Earlier", { exact: true }).click();
  await expect(page.locator(".panel")).toContainText("Request 1");
  await page.getByLabel("Close panel").click();
  await page.getByLabel("Review changes").click();
  await expect(page.locator(".panel")).toContainText("No checkpointed edits");
  await page.locator("#prompt").fill("Draft A");
  await page.getByLabel("New session tab").click();
  await expect(page.locator("#prompt")).toHaveValue("");
  await page.locator(".tab").first().locator("button").first().click();
  await expect(page.locator("#prompt")).toHaveValue("Draft A");
  await page.reload();
  await expect(page.locator(".tab")).toHaveCount(2);
  await expect(page.locator(".turn")).toContainText("completed");
  await page.getByLabel("Session menu").click();
  await page.getByRole("button", { name: "Delete session" }).click();
  await page.getByRole("dialog").getByText("Delete session").click();
  await expect(page.locator(".tab")).toHaveCount(1);
});

test("mobile question, steering, queue, stop and resume", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ colorScheme: "dark" });
  await connect(page);
  await page.getByText("Try a watch question").click();
  await page.getByRole("button", { name: "Tests", exact: true }).click();
  await page.getByRole("button", { name: "Answer", exact: true }).click();
  await expect(page.locator(".prose").last()).toContainText("Test answer received: Tests");
  const prompt = page.locator("#prompt");
  await prompt.fill("Start task");
  await prompt.press("Enter");
  await expect(page.getByLabel("Steer")).toBeVisible();
  await prompt.fill("More guidance");
  await prompt.press("Enter");
  await expect(page.locator(".turn").last()).toContainText("More guidance");
  await prompt.fill("Next task");
  await prompt.press("Alt+Enter");
  await expect(page.locator(".queue")).toContainText("Next task");
  await page.getByLabel("Stop", { exact: true }).click();
  await expect(page.locator(".queue")).toContainText("Paused");
  await page.getByText("Resume queue").click();
  await expect(page.locator(".queue")).toHaveCount(0);
  await expect(page.locator(".turn").last()).toContainText("completed");
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 390);
});

test("lost mutation response reattaches without resending", async ({ page }) => {
  await connect(page);
  let attempts = 0;
  await page.route("**/v1/rpc", async route => {
    if (route.request().postDataJSON().method !== "run/start") return route.continue();
    attempts++;
    await route.fetch();
    await route.abort();
  });
  await page.locator("#prompt").fill("once");
  await page.locator("#prompt").press("Enter");
  await expect(page.locator(".notice")).toContainText("Outcome unknown");
  await expect(page.locator(".turn")).toContainText("completed");
  expect(attempts).toBe(1);
});

test("chunked stream, gap detection and split previews", () => {
  const parser = new SseParser();
  expect(parser.feed("event: vega\r")).toEqual([]);
  expect(parser.feed("\ndata: {}\n\n")).toEqual([{ event: "vega", data: "{}" }]);
  const current = snapshot({ session_id: "s", seq: 1, title: "", active_run_id: null, runs: [], messages: [], tools: [] });
  const params = { session_id: "s", seq: 3, server_instance_id: "i", subscription_id: "sub", type: "run/started" };
  expect(() => notification({ jsonrpc: "2.0", method: "session/event", params }, "i", "sub", current)).toThrow("gap");
  expect(diffRows("@@ -1 +1 @@\n-old\n+new\n+extra", true).slice(1)).toEqual([
    { left: "-old", right: "+new" }, { left: "", right: "+extra" },
  ]);
});

test("keyboard navigation, planning, archived history, fork and export", async ({ page }) => {
  test.setTimeout(60000);
  await connect(page);
  await page.keyboard.press("Control+k");
  await page.getByLabel("Find a command or session").fill("Run activity");
  await page.keyboard.press("Enter");
  await expect(page.locator(".panel")).toContainText("0 events");
  await page.keyboard.press("Escape");
  await page.getByLabel("Plan only").click();
  for (let i = 1; i <= 13; i++) {
    await page.locator("#prompt").fill("Plan step " + i);
    await page.locator("#prompt").press("Control+Enter");
    const turn = page.locator(".turn").last();
    await expect(turn.locator(".user").first()).toHaveText("Plan step " + i);
    await expect(turn).toContainText("completed");
  }
  await expect(page.locator(".checklist").first()).toContainText("Read-only plan");
  await page.getByText("Earlier runs", { exact: false }).click();
  await expect(page.locator(".panel .user").first()).toHaveText("Plan step 1");
  const download = page.waitForEvent("download");
  await page.locator(".panel").getByText("Export", { exact: true }).click();
  expect((await download).suggestedFilename()).toContain("run-1.jsonl");
  await page.locator(".panel").getByText("Fork here").click();
  await expect(page.locator(".panel")).toHaveCount(0);
  await expect(page.locator(".turn")).toHaveCount(1);
  await expect(page.locator(".user").first()).toHaveText("Plan step 1");
  await page.locator(".turn").getByText("Fork after", { exact: true }).first().click();
  await expect(page.locator(".user").first()).toHaveText("Plan step 1");
  await expect(page.locator(".prose")).toHaveCount(0);
  await page.getByLabel("Session menu").click();
  await page.getByText("Parent session", { exact: true }).click();
  await expect(page.locator(".prose")).not.toHaveCount(0);
});

test("review presents server previews and honours conflicts", async ({ page }) => {
  await connect(page);
  await page.locator("#prompt").fill("Review");
  await page.locator("#prompt").press("Enter");
  await expect(page.locator(".turn")).toContainText("completed");
  await page.route("**/v1/rpc", async route => {
    const { method, id } = route.request().postDataJSON();
    if (method !== "run/changes") return route.continue();
    return route.fulfill({ json: { jsonrpc: "2.0", id, result: { files: [
      { path: "src/alpha.py", kind: "modified", status: "ready", diff: "@@ -1 +1 @@\n-old\n+new" },
      { path: "src/beta.py", kind: "modified", status: "conflict", diff: "[Preview truncated]" },
    ] } } });
  });
  await page.getByLabel("Review changes").click();
  await page.getByText("Split", { exact: true }).click();
  await expect(page.locator(".diff-line").last().locator("code")).toHaveCount(2);
  await expect(page.getByText("Undo all", { exact: true })).toBeDisabled();
  await page.getByLabel("Filter files").fill("beta");
  await page.getByText("beta.py", { exact: true }).click();
  await expect(page.locator(".diff")).toContainText("[Preview truncated]");
  await expect(page.getByText("Undo file", { exact: true })).toHaveCount(0);
});

test("streamed text uses the backend snapshot and UTF-8 offsets", () => {
  function view(seq: number, text: string) {
    return snapshot({
      session_id: "s", seq, title: "Streaming", active_run_id: "r", tools: [],
      runs: [{ run_id: "r", status: "running", stop_reason: null, error: null }],
      messages: [{
        message_id: "m", run_id: "r", role: "assistant", status: "streaming",
        parts: [{ type: "text", part_id: "p", text }],
      }],
    });
  }
  const current = view(1, "π");
  const next = view(2, "π 🌊");
  const event = {
    jsonrpc: "2.0", method: "session/event", params: {
      session_id: "s", seq: 2, server_instance_id: "i", subscription_id: "sub",
      type: "message/text_delta", snapshot: next,
      data: { message_id: "m", part_id: "p", offset_utf8: 2, text: " 🌊" },
    },
  };
  expect(notification(event, "i", "sub", current)).toEqual(next);
  event.params.data.offset_utf8 = 1;
  expect(() => notification(event, "i", "sub", current)).toThrow("offset");
  expect(() => notification(event, "i", "stale", current)).toThrow("identity");
});
