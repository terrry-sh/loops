<script lang="ts">
  import { onMount, tick } from "svelte";
  import { Activity, ArrowRight, ChevronRight, CirclePlus, Command, FileDiff, Folder, GitFork, History, KeyRound, LockKeyhole, MessageSquare, Monitor, Moon, PanelLeft, Plus, RefreshCw, Search, SquarePen, Sun, Trash2, X } from "@lucide/svelte";
  import { session as s, stored } from "./state/session.svelte";
  import type { Snapshot } from "./client/protocol";
  import Composer from "./components/Composer.svelte";
  import Transcript from "./components/Transcript.svelte";
  import Panel from "./components/Panel.svelte";

  let token = $state("");
  let theme = $state(stored("vega-theme") || "system");
  let mobile = $state(window.innerWidth < 780);
  let sidebar = $state(window.innerWidth >= 780);
  let query = $state("");
  let search = $state("");
  let palette: HTMLDialogElement;
  let confirmation: HTMLDialogElement;
  let target = $state.raw<Snapshot>();
  let options = $state<HTMLDetailsElement>();
  let tabs = $state<HTMLElement>();
  let scroll = $state<HTMLElement>();
  let sticky = $state(true);
  let index = $state(0);
  let available = $derived([...s.sessions].reverse());
  let selectedRow = $derived(s.sessions.find(row => row.session_id === s.selected));
  let parent = $derived(s.sessions.find(row => row.session_id === selectedRow?.parent_id));
  let children = $derived(s.sessions.filter(row => row.parent_id === s.selected));
  let commands = $derived([
    { title: "New session", run: () => create() },
    { title: "Toggle sidebar", run: () => sidebar = !sidebar },
    { title: "Switch theme", run: toggleTheme },
    ...(s.current ? [{ title: "Run activity", run: () => s.show("Activity") }] : []),
    ...(s.current?.archived_runs ? [{ title: "Archived history", run: () => s.show("History") }] : []),
    ...available.map(row => ({ title: row.title, run: () => select(row.session_id) })),
  ].filter(c => matches(c.title, search)));
  function matches(title: string, value: string) {
    return title.toLocaleLowerCase().includes(value.trim().toLocaleLowerCase());
  }
  function toggleTheme() {
    theme = stored("vega-theme", theme === "system" ? "light" : theme === "light" ? "dark" : "system");
  }
  function select(id: string) {
    if (s.selected !== id) s.select(id);
    if (mobile) sidebar = false;
  }
  async function create() {
    if (mobile) sidebar = false;
    query = "";
    await s.create();
  }
  function openPalette() {
    search = "";
    index = 0;
    palette.showModal();
  }
  function execute(i: number) {
    if (!s.ready || !commands[i]) return;
    palette.close();
    commands[i].run();
  }
  function keys(e: KeyboardEvent) {
    if (e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey) && s.api && !document.querySelector("dialog[open]")) {
      e.preventDefault();
      openPalette();
    }
    if (e.key === "Escape") {
      if (options?.open) options.open = false;
      else if (!document.querySelector("dialog[open]")) {
        if (s.panel) s.show("");
        else if (mobile) sidebar = false;
      }
    }
  }
  function resize() {
    if (mobile !== (window.innerWidth < 780)) {
      mobile = !mobile;
      sidebar = !mobile;
    }
  }
  function resume() {
    const saved = stored("vega-token");
    if (saved) void s.connect(saved);
  }
  onMount(() => {
    resume();
    const timer = setInterval(() => {
      if (!document.hidden && s.sessions.some(row => row.active && row.session_id !== s.selected)) void s.refresh();
    }, 4000);
    return () => { clearInterval(timer); s.disconnect(); };
  });
  $effect(() => {
    document.documentElement.dataset.theme = theme;
  });
  $effect(() => {
    if (s.selected) {
      sticky = true;
      void tick().then(() => tabs?.querySelector(".chosen")?.scrollIntoView({ inline: "nearest", block: "nearest" }));
    }
  });
  $effect.pre(() => {
    const view = s.current;
    if (view && sticky) void tick().then(() => { if (scroll) scroll.scrollTop = scroll.scrollHeight; });
  });
</script>

<svelte:head><title>{s.current ? s.current.title + " · " : ""}Vega-punk</title></svelte:head>
<svelte:window onkeydown={keys} onresize={resize} onpagehide={() => s.disconnect()}
  onpageshow={e => { if (e.persisted) resume(); }} onfocus={() => void s.refresh()}
  onclick={e => { if (options && !options.contains(e.target as Node)) options.open = false; }} />

{#if s.phase === "Disconnected" || (!s.api && s.phase === "Connecting")}
  <main class="gate">
    <form class="login" onsubmit={e => { e.preventDefault(); void s.connect(token.trim()); token = ""; }}>
      <div class="brand"><img src="/vega.svg" alt="" /> Vega-punk</div>
      <h1>Connect to your workspace</h1>
      <p>Paste the access token printed by <code>vega-punk serve</code> in your terminal.</p>
      <label for="token">Access token</label>
      <div class="field"><KeyRound /><input id="token" type="password" bind:value={token} placeholder="Enter access token" autocomplete="off" required /></div>
      {#if s.error}<p class="error" role="alert">{s.error}</p>{/if}
      <button class="primary" disabled={!token.trim() || s.phase === "Connecting"}>{s.phase === "Connecting" ? "Connecting…" : "Connect"} <ArrowRight /></button>
      <small><LockKeyhole /> Local connection · Token stays in this tab</small>
    </form>
  </main>
{:else}
  <div class="shell">
    <header class="top">
      <button aria-label="Toggle sidebar" title="Toggle sidebar" onclick={() => sidebar = !sidebar}><PanelLeft /></button>
      <button aria-label="Command palette" title="Command palette (⌘ / Ctrl K)" onclick={openPalette}><Search /></button>
      <nav class="tabs" aria-label="Open sessions" bind:this={tabs}>
        {#each s.tabs as id (id)}
          {const row = $derived(s.sessions.find(t => t.session_id === id))}
          <div class={{tab: true, chosen: id === s.selected}}>
            <button onclick={() => select(id)} disabled={!s.ready} title={row?.title} aria-current={id === s.selected ? "page" : undefined}>
              <span class="initial">{s.workspace.slice(0,1).toUpperCase()}</span>
              <span class="clip">{row?.title}</span>
              {#if row?.active}<span class="dot working"></span>{/if}
            </button>
            <button title="Close tab" aria-label={'Close tab ' + row?.title} disabled={!s.ready} onclick={() => s.close(id)}><X /></button>
          </div>
        {/each}
      </nav>
      <button title="New session" aria-label="New session tab" onclick={create} disabled={!s.ready}><Plus /></button>
      <div class="grow"></div>
      <button title={'Theme: ' + theme} aria-label={'Theme: ' + theme} onclick={toggleTheme}>
        {#if theme === "system"}<Monitor />{:else if theme === "dark"}<Moon />{:else}<Sun />{/if}
      </button>
    </header>
    <div class="layout">
      {#if sidebar}
        {#if mobile}<button class="scrim" aria-label="Dismiss sidebar" onclick={() => sidebar = false}></button>{/if}
        <aside class="sidebar">
          <div class="brand"><img src="/vega.svg" alt="" />Vega-punk</div>
          <button class="new" onclick={create} disabled={!s.ready}><SquarePen />New session</button>
          <div class="field"><Search /><input aria-label="Search sessions" type="search" placeholder="Search sessions" bind:value={query} /></div>
          <div class="folder"><Folder /><strong class="clip" title={s.workspace}>{s.workspace}</strong></div>
          <nav aria-label="Sessions" class="sessions">
            {#each available.filter(row => matches(row.title, query)) as row (row.session_id)}
              <button class={{chosen: s.selected === row.session_id}} title={row.title} disabled={!s.ready} onclick={() => select(row.session_id)}>
                {#if row.parent_id}<GitFork />{:else}<MessageSquare />{/if}<span class="clip">{row.title}</span>
                {#if row.active}<span class="dot working"></span>{/if}
              </button>
            {:else}<small>{query ? "No matching sessions" : "No sessions yet"}</small>{/each}
          </nav>
          <button class="commands" onclick={openPalette}><Command />Commands<span class="grow"></span><kbd>{navigator.platform.includes("Mac") ? "⌘ K" : "Ctrl K"}</kbd></button>
          <div class="connection" title={s.storage}><span class={{dot: true, online: s.online}}></span>{s.phase}
            <span class="grow"></span><button title="Reconnect" aria-label="Reconnect" disabled={s.busy} onclick={() => void s.connect(s.api!.token)}><RefreshCw /></button>
          </div>
        </aside>
      {/if}
      <main class="chat surface">
        <div class="toolbar">
          <span class="crumb clip" title={s.workspace}>{s.workspace}</span><ChevronRight />
          <strong class="clip">{s.current?.title ?? (s.selected ? "Loading…" : "Sessions")}</strong>
          {#if s.current}
            <details class="options" bind:this={options}>
              <summary aria-label="Session menu" title="Session menu">•••</summary>
              <div class="menu">
                {#if parent}<button onclick={() => { options!.open = false; select(parent!.session_id); }}><GitFork />Parent session</button>{/if}
                {#each children as child (child.session_id)}
                  <button title={child.title} onclick={() => { options!.open = false; select(child.session_id); }}><GitFork /><span class="clip">{child.title}</span></button>
                {/each}
                {#if s.current.archived_runs && s.has("session_history")}
                  <button onclick={() => { options!.open = false; s.show("History"); }}><History />History</button>
                {/if}
                {#if s.has("session_delete")}
                  <button class="error" disabled={!s.ready || !!s.current.active_run_id} onclick={() => { target = s.current; options!.open = false; confirmation.showModal(); }}><Trash2 />Delete session</button>
                {/if}
                <small>{s.storage}</small>
              </div>
            </details>
          {/if}
          <span class="grow"></span>
          {#if s.current}
            {const finished = $derived(s.current.runs.findLast(run => run.run_id !== s.current?.active_run_id))}
            {#if finished && s.has("changes")}
              <button title="Review changes" aria-label="Review changes" class={{chosen: s.panel === "Changes"}} onclick={() => s.show(s.panel === "Changes" ? "" : "Changes", finished.run_id)}><FileDiff /></button>
            {/if}
            <button title="Run activity" aria-label="Run activity" class={{chosen: s.panel === "Activity"}} onclick={() => s.show(s.panel === "Activity" ? "" : "Activity")}><Activity /></button>
          {/if}
        </div>
        {#if s.notice || !s.online}
          <div class="notice" role="status">
            <span>{s.notice || s.phase}</span>
            {#if !s.online}<button disabled={s.busy} onclick={() => void s.connect(s.api!.token)}>Reconnect</button>
            {:else}<button aria-label="Dismiss" onclick={() => s.notice = ""}><X /></button>{/if}
          </div>
        {/if}
        {#if s.current?.messages.length || s.current?.runs.length}
          <section aria-label="Conversation" class="conversation" bind:this={scroll}
            onscroll={e => { const el = e.currentTarget; sticky = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }}>
            <div class="column">
              {#if s.current.archived_runs && s.has("session_history")}<button class="older" onclick={() => s.show("History")}><History />Earlier runs ({s.current.archived_runs})</button>{/if}
              <Transcript view={s.current} />
            </div>
          </section>
          <Composer />
        {:else}
          <div class="empty">
            <img src="/vega.svg" alt="" width="42" height="42" />
            {#if !s.selected}
              <h1>{available.length ? "Continue your work" : "Start a session"}</h1>
              <p class="muted">{s.workspace}</p>
              <button class="primary" onclick={create} disabled={!s.ready}><CirclePlus />New session</button>
              {#if available.length}<button onclick={openPalette}>Open a session</button>{/if}
            {:else if s.current}
              <h1>What should we work on?</h1>
              <Composer />
            {:else}<p>Opening session…</p>{/if}
          </div>
        {/if}
      </main>
      {#if s.panel && s.current}<Panel />{/if}
    </div>
  </div>
{/if}

<dialog aria-label="Command palette" bind:this={palette}>
  <div class="field"><Search /><input placeholder="Find a command or session…" aria-label="Find a command or session" bind:value={search}
    oninput={() => index = 0} onkeydown={e => {
      if (e.key === "Enter") execute(index);
      if (commands.length && ["ArrowUp","ArrowDown"].includes(e.key)) {
        e.preventDefault();
        index = (index + commands.length + (e.key === "ArrowDown" ? 1 : -1)) % commands.length;
        void tick().then(() => palette.querySelector(".chosen")?.scrollIntoView({ block: "nearest" }));
      }
    }} /><button aria-label="Close palette" onclick={() => palette.close()}><X /></button></div>
  <div class="choices">
    {#each commands as c, i}
      <button class={{chosen: i === index}} disabled={!s.ready} onclick={() => execute(i)}><ChevronRight /><span class="clip">{c.title}</span></button>
    {:else}<p>No matches</p>{/each}
  </div>
</dialog>
<dialog aria-label="Delete session" bind:this={confirmation}>
  <h2>Delete “{target?.title}”?</h2>
  <p>This permanently removes the conversation, runs and tool results. Workspace files stay unchanged.</p>
  <div class="actions">
    <button onclick={() => confirmation.close()}>Keep session</button>
    <button class="danger" disabled={!s.ready || !!s.current?.active_run_id} onclick={() => { confirmation.close(); if (target) void s.remove(target); }}>Delete session</button>
  </div>
</dialog>
