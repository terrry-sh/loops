<script lang="ts">
  import { X } from "@lucide/svelte";
  import { historyPage, record, type ArchivedRun } from "../client/protocol";
  import { inspect, type Section } from "../client/request-inspector";
  import { message, session as s } from "../state/session.svelte";
  import Transcript from "./Transcript.svelte";
  import Review from "./Review.svelte";

  let history = $state.raw<ArchivedRun>();
  let request = $state.raw<ReturnType<typeof inspect>>();
  let error = $state("");
  let loading = $state(false);
  let sequence = 0;
  let body: HTMLElement;
  let view = $derived(s.current!);
  async function load(index?: number) {
    if (!s.api) return;
    const version = ++sequence;
    const session_id = s.selected;
    loading = true;
    error = "";
    try {
      if (s.panel === "History") {
        const page = historyPage(await s.api.rpc("session/history", { session_id, before: index ? index + 1 : undefined }));
        if (version !== sequence) return;
        if (!page.entry) throw new Error("No archived run available.");
        history = page.entry;
      } else {
        const run_id = s.run;
        const result = record(await s.api.rpc("run/inspect", { session_id, run_id, request_index: index }));
        if (version !== sequence) return;
        if (result.run_id !== run_id) throw new Error("Inspection identity mismatch");
        request = inspect(result);
      }
      body.scrollTop = 0;
    } catch (e) {
      if (version === sequence) error = message(e);
    } finally {
      if (version === sequence) loading = false;
    }
  }
  $effect(() => {
    const panel = s.panel;
    if (panel === "History" || panel === "Inspect") {
      history = undefined;
      request = undefined;
      void load();
    }
    return () => { sequence++; };
  });
</script>

{#snippet sections(items: Section[])}
  {#each items as item}
    {#if item.tag === "details"}
      <details open={item.open}><summary>{item.value}</summary>{@render sections(item.children)}</details>
    {:else if item.tag === "pre"}<pre>{item.value}</pre>
    {:else}<p>{item.value}</p>{/if}
  {/each}
{/snippet}

<aside class="panel surface" aria-label={s.panel}>
  <div class="toolbar">
    <strong>{s.panel === "Inspect" ? "Inspect request" : s.panel}</strong>
    <span class="grow"></span>
    {#if view.archived_runs && s.panel !== "History"}<button onclick={() => s.show("History")}>History</button>{/if}
    {#if s.panel !== "Activity"}<button onclick={() => s.show("Activity")}>Activity</button>{/if}
    <button aria-label="Close panel" onclick={() => s.show("")}><X /></button>
  </div>
  <div class="panel-body" bind:this={body}>
    {#if s.panel === "Activity"}
      <small>{view.seq} events · {s.storage}</small>
      {#each [...view.runs].reverse() as run, i (run.run_id)}
        <section class="activity">
          <div class="row"><strong>Run {view.archived_runs + view.runs.length - i}</strong><small>{run.status}</small></div>
          {#each view.messages.filter(m => m.run_id === run.run_id && m.role === "assistant") as msg}
            <p>Model response · {msg.status}</p>
            {#each msg.parts as part}
              {#if part.type === "tool_call"}
                {const tool = $derived(view.tools.find(t => t.tool_call_id === part.tool_call_id))}
                {#if tool}<p>{tool.name} · {tool.status}</p>{/if}
              {/if}
            {/each}
          {/each}
          {#each run.todos as todo}<p>{todo.status.replace("_", " ")} · {todo.text}</p>{/each}
          {#if run.error}<p class="error">{run.error}</p>{/if}
          {#if run.usage}
            <p>{run.usage.input_tokens} input · {run.usage.output_tokens} output tokens</p>
            <small>{run.usage.cache_creation_input_tokens} cache write · {run.usage.cache_read_input_tokens} cache read</small>
          {/if}
          <div class="row">
            {#if s.has("run_inspection")}<button onclick={() => s.show("Inspect", run.run_id)}>Inspect request</button>{/if}
            {#if s.has("changes") && view.active_run_id !== run.run_id}<button onclick={() => s.show("Changes", run.run_id)}>Changes</button>{/if}
          </div>
        </section>
      {:else}<p>Run a task to see model and tool activity.</p>{/each}
    {:else if s.panel === "Changes"}
      {#key s.run}<Review />{/key}
    {:else if error}
      <p class="error" role="alert">{error}</p><button onclick={() => void load()}>Reload</button>
    {:else if loading}<p role="status">Loading…</p>
    {:else if s.panel === "History" && history}
      <div class="row wrap">
        <button disabled={history.ordinal <= 1} onclick={() => void load(history!.ordinal - 1)}>Older</button>
        <span>Run {history.ordinal} of {view.archived_runs}</span>
        <button disabled={history.ordinal >= view.archived_runs} onclick={() => void load(history!.ordinal + 1)}>Newer</button>
      </div>
      <Transcript view={history} />
    {:else if s.panel === "Inspect" && request}
      <div class="row wrap">
        <button disabled={request.index <= 1} onclick={() => void load(request!.index - 1)}>Earlier</button>
        <small>Request {request.index} of {request.total}</small>
        <button disabled={request.index >= request.total} onclick={() => void load(request!.index + 1)}>Later</button>
        <button onclick={() => void load()}>Latest</button>
      </div>
      {@render sections(request.body)}
    {/if}
  </div>
</aside>
