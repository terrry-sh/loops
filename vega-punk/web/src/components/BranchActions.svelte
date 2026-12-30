<script lang="ts">
  import { onMount } from "svelte";
  import { GitFork, X } from "@lucide/svelte";
  import { message, session as s } from "../state/session.svelte";
  import { branchRows, rollbackSession, summarizeBranch, type BranchAction, type RollbackPreview } from "../client/sessions";

  let { action }: { action: BranchAction } = $props();
  let modal: HTMLDialogElement;
  let query = $state("");
  let focus = $state("");
  let title = $state("");
  let error = $state("");
  let pending = $state(false);
  let preview = $state<RollbackPreview>();
  const tree = $derived(branchRows(s.sessions));
  const filter = $derived(query.trim().toLowerCase());
  const rows = $derived(tree.filter(({ item }) => item.title.toLowerCase().includes(filter)));
  const heading = $derived.by(() => {
    if (action.kind === "tree") return "Conversation tree";
    if (action.kind === "redo") return "Redo last turn";
    return action.firstRun ? "Undo from run " + action.firstRun : "Undo last turn";
  });
  let source = "";
  let seq = 0;
  let destination = $state("");
  onMount(() => {
    source = s.selected;
    seq = s.current!.seq;
    title = s.current!.title;
    destination = source;
    modal.showModal();
    if (action.kind !== "tree") void rollback(false);
  });
  function close() { modal.close(); s.branchAction = undefined; }
  async function switchTo(summarize: boolean) {
    if (!s.api || source !== s.selected) return;
    pending = true;
    try {
      let notes = "";
      if (summarize) {
        if (s.drafts[destination]?.prompt.trim()) throw new Error("Clear the destination draft before importing a summary.");
        notes = await summarizeBranch(s.api, source, destination, focus);
      }
      if (!modal.open || source !== s.selected) return;
      close();
      s.select(destination);
      if (notes) s.drafts[destination]!.prompt = notes;
    } catch (e) { error = message(e); }
    finally { pending = false; }
  }
  async function rename() {
    if (await s.rename(source, seq, title)) close();
    else error = s.notice;
  }
  async function rollback(confirm: boolean) {
    if (!s.api || source !== s.selected || action.kind === "tree") return;
    pending = true;
    try {
      const reply = await rollbackSession(s.api, s.instance, source, seq, action, confirm);
      if (!reply.applied) {
        preview = reply;
        return;
      }
      const { id, prompt } = reply;
      const undo = action.kind === "undo";
      close();
      if (source === s.selected) {
        s.select(id);
        if (undo) s.drafts[id]!.prompt = prompt;
      }
      await s.refresh();
    } catch (e) { error = message(e); }
    finally { pending = false; }
  }
</script>

<dialog aria-label="Branch actions" bind:this={modal} oncancel={e => {if (pending) e.preventDefault(); else close();}}>
  <div class="row">
    <h2>{heading}</h2>
    <button aria-label="Close" disabled={pending} onclick={close}><X /></button>
  </div>
  {#if action.kind === "tree"}
    <p>Branches share workspace files. Summaries open as drafts.</p>
    <input aria-label="Search branches" placeholder="Search branches" bind:value={query} />
    <div class="choices">
      {#each rows as {item,depth}}
        <button disabled={pending} style:padding-left={10+Math.min(depth,10)*16+"px"} class={{ chosen: destination === item.session_id }} onclick={() => destination = item.session_id}>
          <GitFork /><span class="clip">{item.title}</span>{item.session_id === s.selected ? " · current" : ""}
        </button>
      {/each}
    </div>
    {#if destination === s.selected}
      <small>Session {s.selected}</small>
      <input aria-label="Branch name" maxlength="60" bind:value={title} />
      <div class="actions"><button class="outlined" disabled={!s.ready || !title.trim()} onclick={rename}>Rename current branch</button></div>
    {:else}
      <input aria-label="Summary focus" placeholder="Optional summary focus" maxlength="2000" disabled={pending} bind:value={focus} />
      <div class="actions">
        <button disabled={pending} onclick={() => switchTo(false)}>Switch</button>
        <button disabled={pending} onclick={() => switchTo(true)}>Summarize and switch</button>
      </div>
    {/if}
  {:else if preview}
    <p>{action.kind === "undo" ? "Fork before this prompt and restore recorded edits from this turn onward." : "Return to the original branch and reapply recorded edits."} Review every path. Unlisted files, Git history and external effects stay in place.{#if preview.incomplete} Shell capture was incomplete.{/if}</p>
    <pre>{preview.prompt}</pre>
    {#each preview.files as f}
      <details><summary>{f.path} · {f.status}</summary><pre>{f.diff}</pre></details>
    {/each}
    <div class="actions"><button class="outlined" disabled={pending || preview.files.some(f => f.status !== "ready")} onclick={() => rollback(true)}>Confirm {action.kind}</button></div>
  {/if}
  {#if pending}<p>Working…</p>{/if}
  {#if error}<p class="error">{error}</p>{/if}
</dialog>

<style>
  h2 { flex: 1; }
  input { display:block; width:100%; margin: 12px 0; padding: 9px; }
  pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 14rem; overflow:auto; }
  .choices { max-height: 35vh; overflow:auto; }
</style>
