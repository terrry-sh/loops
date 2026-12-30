<script lang="ts">
  import { ChevronRight, FileDiff, GitFork, Download, ScanText, Terminal, Check, Circle, CircleDashed } from "@lucide/svelte";
  import type { ArchivedRun, Snapshot } from "../client/protocol";
  import { session as s } from "../state/session.svelte";
  import { fileReceipt } from "../client/files";
  import { markdown } from "../client/markdown";
  import Copy from "./Copy.svelte";

  let { view }: { view: Snapshot | ArchivedRun } = $props();
  let runs = $derived("runs" in view ? view.runs : [view.run]);
  let tools = $derived(new Map(view.tools.map(tool => [tool.tool_call_id, tool])));
  function implement(steps: string[]) {
    if (!s.draft) return;
    if (s.draft.prompt.trim()) { s.notice = "Clear your draft before loading a plan."; return; }
    s.draft.prompt = "Implement this plan:\n" + steps.map(t => "- " + t).join("\n");
    s.draft.plan = false;
    s.show("");
    document.getElementById("prompt")?.focus();
  }
</script>

{#each runs as run, i (run.run_id)}
  {const ordinal = $derived("runs" in view ? view.archived_runs + i + 1 : view.ordinal)}
  {const active = $derived(run.status === "running" || run.status === "cancelling")}
  <article class="turn">
    {#each view.messages.filter(m => m.run_id === run.run_id) as msg (msg.message_id)}
      <div class={{message: true, user: msg.role === "user"}}>
        {#if msg.message_id.includes(":job:")}<small>Background job</small>{/if}
        {#each msg.images as image}
          {const preview = $derived(s.api?.image(s.selected, image.image_id))}
          {#await preview}
            <small>Loading image…</small>
          {:then url}
            <img class="attachment" src={url} alt={"Attached image, " + image.width + " × " + image.height} />
          {:catch}
            <small>Image unavailable</small>
          {/await}
        {/each}
        {#each msg.parts as part (part.part_id)}
          {#if part.type === "text"}
            {#if msg.role === "assistant"}
              {const source = $derived(part.text)}
              <div class="prose">{@html markdown(source)}</div>
            {:else}<div class="plain">{part.text}</div>{/if}
          {:else}
            {const tool = $derived(tools.get(part.tool_call_id))}
            {#if tool}
              {const receipt = $derived(fileReceipt(tool.name, tool.output))}
              <details class="tool">
                <summary><ChevronRight /><Terminal /><strong>{tool.name}</strong>
                  <span class="clip">{receipt?.path ?? tool.arguments_json}</span>
                  <small class={{error: !!tool.error}}>{tool.status}</small>
                </summary>
                <pre>{tool.arguments_json}</pre>
                {#if receipt && tool.status === "succeeded"}
                  <strong>{receipt.created ? "Created" : "Edited"} {receipt.path}</strong>
                  <pre>{receipt.diff}</pre><small>SHA-256 {receipt.afterHash}</small>
                  {#if receipt.truncated}<p>Diff preview truncated.</p>{/if}
                {:else if tool.output || tool.error}<pre>{tool.output ?? tool.error}</pre>{/if}
              </details>
            {/if}
          {/if}
        {/each}
        {#if msg.status !== "complete"}<small>{msg.status}</small>{/if}
        {#if msg.role === "assistant" && msg.status !== "streaming" && msg.parts.some(p => p.type === "text")}
          <Copy text={msg.parts.map(p => p.type === "text" ? p.text : "").join("\n")} />
        {/if}
      </div>
      {#if !active && run.status === "completed" && run.stop_reason !== "compacted" && msg.status === "complete" && s.has("session_fork")}
        <div class={{row: true, "message-actions": true, "user-actions": msg.role === "user"}}>
          <button title="Fork before this message" disabled={!s.ready} onclick={() => void s.create(ordinal, msg.message_id, true)}><GitFork />Fork before</button>
          <button title="Fork after this message" disabled={!s.ready} onclick={() => void s.create(ordinal, msg.message_id)}><GitFork />Fork after</button>
        </div>
      {/if}
    {/each}
    {#if run.plan || run.todos.length}
      <div class="checklist">
        <strong>{run.plan ? "Read-only plan" : "Checklist"}</strong>
        {#each run.todos as todo}
          <div class="row" title={todo.status}>
            {#if todo.status === "completed"}<Check />{:else if todo.status === "in_progress"}<CircleDashed />{:else}<Circle />{/if}
            {todo.text}
          </div>
        {/each}
        {#if run.plan && run.todos.length && !s.current?.active_run_id}
          <button class="outlined" onclick={() => implement(run.todos.map(t => t.text))}>Draft implementation task</button>
        {/if}
      </div>
    {/if}
    {#each view.steering.filter(entry => entry.run_id === run.run_id) as steer}
      <div class="user message"><small>{steer.status === "pending" ? "Waiting for next request" : "Not delivered"}</small><div class="plain">{#if steer.imageCount}{steer.imageCount} image{steer.imageCount === 1 ? "" : "s"} · {/if}{steer.text}</div></div>
    {/each}
    {#if run.error}<p class="error">{run.error}</p>{/if}
    <div class="row wrap run-actions">
      <small role="status">{#if active}<span class="dot working"></span>{/if}{run.status}</small>
      {#if s.has("run_inspection")}<button title="Inspect request" onclick={() => s.show("Inspect", run.run_id)}><ScanText />Inspect request</button>{/if}
      {#if !active}
        {#if s.has("changes")}<button onclick={() => s.show("Changes", run.run_id)}><FileDiff />Changes</button>{/if}
        {#if s.has("session_fork")}<button disabled={!s.ready} onclick={() => void s.create(ordinal)}><GitFork />Fork here</button>{/if}
        {#if s.has("rollback") && run.stop_reason !== "compacted"}<button disabled={!s.ready || !!s.current?.active_run_id} onclick={() => s.branchAction = { kind: "undo", firstRun: ordinal }}>Undo from here</button>{/if}
        {#if s.has("session_export")}<button title="Export through here" onclick={() => void s.download(ordinal)}><Download />Export</button>{/if}
      {/if}
    </div>
  </article>
{/each}

<style>
  .attachment { max-width: min(100%, 22rem); max-height: 14rem; object-fit: contain; border-radius: .5rem; }
  .message-actions { margin: -0.35rem 0 0.6rem; }
  .message-actions.user-actions { justify-content: flex-end; }
  .message-actions button { font-size: 0.75rem; opacity: 0.85; }
</style>
