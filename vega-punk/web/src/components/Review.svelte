<script lang="ts">
  import { onMount } from "svelte";
  import { Columns2, File, Folder, Search, Rows2, Undo2 } from "@lucide/svelte";
  import { changes, diffRows, fileTree, type Directory } from "../client/diff";
  import { message, session as s } from "../state/session.svelte";

  let files = $state.raw<ReturnType<typeof changes>>([]);
  let filter = $state("");
  let tree = $derived(fileTree(files, filter));
  let selected = $state("");
  let split = $state(false);
  let error = $state("");
  let incomplete = $state(false);
  let loading = $state(true);
  let seq = $state(-1);
  let file = $derived(files.find(f => f.path === selected));
  let blocked = $derived(!s.ready || !!s.current?.active_run_id || loading || seq !== s.current?.seq);
  let canUndoAll = $derived(files.some(f => f.status === "ready") && !files.some(f => f.status === "conflict"));

  onMount(() => { void load(); });
  async function load(path?: string | null) {
    if (!s.current || !s.api) return;
    const undo = path !== undefined;
    if (undo && (blocked || !confirm("Restore " + (path === null ? "all checkpointed files" : path) +
      " to their state before this run? Files created by this run will be removed."))) return;
    const target = { session_id: s.selected, run_id: s.run };
    if (!undo) seq = s.current.seq;
    loading = true;
    error = "";
    if (undo) s.busy = true;
    try {
      const result = undo
        ? await s.api.rpc("run/undo", { ...target, server_instance_id: s.instance, expected_seq: seq, path })
        : await s.api.rpc("run/changes", target);
      files = changes(result);
      incomplete = (result as { incomplete?: boolean }).incomplete === true;
      if (!files.some(f => f.path === selected)) selected = files[0]?.path ?? "";
    } catch (e) {
      error = message(e);
      seq = -1;
    } finally {
      if (undo) s.busy = false;
      loading = false;
    }
  }
</script>

{#snippet entries(folder: Directory)}
  {#each [...folder.folders] as [name, child] (name)}
    <details open>
      <summary><Folder /> {name}</summary>
      {@render entries(child)}
    </details>
  {/each}
  {#each folder.files as item (item.path)}
    <button class={{ chosen: item.path === selected }} onclick={() => selected = item.path}>
      <File /><span class="clip" title={item.path}>{item.path.split("/").at(-1)}</span><span class="grow"></span>
      <small class={{ error: item.status === "conflict" }}>{item.status === "ready" ? item.kind : item.status}</small>
    </button>
  {/each}
{/snippet}

<div class="row wrap">
  <button class={{chosen: !split}} onclick={() => split = false}><Rows2 />Unified</button>
  <button class={{chosen: split}} onclick={() => split = true}><Columns2 />Split</button>
  <span class="grow"></span>
  <button disabled={blocked || !canUndoAll} onclick={() => void load(null)}><Undo2 />Undo all</button>
</div>
<p class="muted">Review every path. Shell snapshots may include concurrent edits.{#if incomplete} Capture was incomplete. Check the workspace for other changes.{/if}</p>
{#if loading}<p>Loading changes…</p>
{:else if error || seq !== s.current?.seq}
  <p role="alert">{error || "This run’s session has changed."}</p>
  <button class="outlined" onclick={() => void load()}>Refresh changes</button>
{:else if !files.length}<p>No checkpointed edits for this run.</p>
{:else}
  <div class="field"><Search /><input aria-label="Filter files" placeholder="Filter files" type="search" bind:value={filter} /></div>
  <nav class="files" aria-label="Changed files">
    {@render entries(tree)}
    {#if !tree.files.length && !tree.folders.size}<small>No matching files</small>{/if}
  </nav>
  {#if files.some(f => f.status === "conflict")}<p class="error">Conflicting files need manual review and cannot be restored.</p>{/if}
  {#if file}
    <div class="row file-heading"><strong class="clip">{file.path}</strong><span class="grow"></span>
      {#if file.status === "ready"}<button disabled={blocked} onclick={() => void load(selected)}>Undo file</button>{/if}
    </div>
    {#if !file.diff}<p>No diff preview available.</p>{/if}
    <div class={{diff: true, split: split}}>
      {#each diffRows(file.diff, split) as line}
        <div class="diff-line">
          {#each line.right === undefined ? [line.left] : [line.left, line.right] as cell}
            <code class={{add: cell.startsWith("+"), remove: cell.startsWith("-")}}>{cell || " "}</code>
          {/each}
        </div>
      {/each}
    </div>
  {/if}
{/if}
