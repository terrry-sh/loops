<script lang="ts">
  import { ArrowUp, Check, ChevronsUpDown, ClipboardList, FileText, Hammer, ListPlus, MessageCircleQuestion, Plus, ShieldCheck, Square, Terminal } from "@lucide/svelte";
  import { session as s } from "../state/session.svelte";

  let context = $state(false);
  let answer = $state("");
  let prompt = $state<HTMLTextAreaElement>();
  let reply = $state<HTMLTextAreaElement>();
  let view = $derived(s.current!);
  let draft = $derived(s.draft!);
  let model = $derived(s.model!);
  let running = $derived(!!view.active_run_id);
  let cancelling = $derived(view.runs.at(-1)?.status === "cancelling");
  let canSend = $derived(s.ready && !cancelling && (!running || s.has("run_steer")) && !!draft.prompt.trim());
  let canQueue = $derived(running && s.has("follow_ups") && !cancelling);
  let demoFile = $derived(model.demo && s.has("demo_file"));
  let policy = $derived(model.allowCommands ? "Host commands" + (model.allowEdits ? " + file edits" : "")
    : model.allowEdits ? "Workspace edits" : "Read-only tools");

  let questionId = $derived(view.question?.question_id);
  $effect(() => {
    if (questionId) {
      answer = "";
      reply?.focus();
    }
  });
  $effect(() => {
    if (s.selected) {
      context = false;
      prompt?.focus();
    }
  });
  function suggest(path: string) {
    draft.path = path;
    draft.prompt = "Read " + path + " and explain this project.";
    prompt?.focus();
  }
  function respond() {
    const q = view.question;
    if (q && answer.trim()) void s.mutate("run/answer_question", {
      session_id: view.session_id, run_id: q.run_id, question_id: q.question_id, answer,
    });
  }
  function key(e: KeyboardEvent) {
    if (e.isComposing || e.key !== "Enter" || e.shiftKey) return;
    e.preventDefault();
    if (view.question) respond();
    else if (e.altKey) {
      if (canQueue) void s.submit("queue");
    } else if (canSend) void s.submit("send");
  }
  function follow(action: "remove" | "resume", follow_up_id: string) {
    void s.mutate("session/follow_ups", { session_id: view.session_id, action, follow_up_id });
  }
</script>

<section aria-label="Task input" class="composer column">
  {#if view.follow_ups.length}
    <div class="queue">
      <div class="row"><strong>{view.follow_ups_paused ? "Paused" : "Queued"} follow-ups</strong>
        {#if view.follow_ups_paused && !running}
          <button onclick={() => follow("resume", view.follow_ups[0]!.follow_up_id)} disabled={!s.ready}>Resume queue</button>
        {/if}
      </div>
      {#each view.follow_ups as item (item.follow_up_id)}
        <div class="row"><span class="clip" title={item.text}>{item.text}</span><button disabled={!s.ready} onclick={() => follow("remove", item.follow_up_id)}>Remove</button></div>
      {/each}
    </div>
  {/if}
  <div class="input-card">
    {#if view.question}
      <strong role="status">{view.question.question}</strong>
      <div class="row wrap">{#each view.question.options as option}
        <button class={{outlined: true, chosen: option === answer}} onclick={() => { answer = option; reply?.focus(); }}>{option}</button>
      {/each}</div>
      <textarea aria-label="Your answer" bind:this={reply} bind:value={answer} onkeydown={key} placeholder="Type your answer…" rows="2" maxlength="8000"></textarea>
    {:else}
      {#if context}
        <div class="context">
          {#if demoFile}<label>File to inspect<input maxlength="256" bind:value={draft.path} /></label>{/if}
          <label>Instructions<input placeholder="Keep the answer concise…" maxlength="2000" bind:value={draft.instructions} /></label>
          {#if running}<small>Context and mode apply to the next queued task.</small>{/if}
        </div>
      {/if}
      <textarea id="prompt" aria-label="Task for Vega-punk" bind:this={prompt} bind:value={draft.prompt} onkeydown={key}
        placeholder={running ? "Guide this run or queue a follow-up…" : draft.plan ? "Describe what you want to plan…" : "Ask Vega-punk to do something…"}
        rows="2" maxlength="8000"></textarea>
    {/if}
    <div class="row input-actions">
      {#if !view.question}
        <button aria-label="Task context" title="Task context" class={{chosen: context || !!draft.instructions}} onclick={() => context = !context}><Plus /></button>
        {#if s.has("plan")}
          <button aria-label="Plan only" aria-pressed={draft.plan} class={{plan: draft.plan}}
            title="Toggle read-only planning for the next task" onclick={() => draft.plan = !draft.plan}>
            {#if draft.plan}<ClipboardList />Plan{:else}<Hammer />Build{/if}<ChevronsUpDown />
          </button>
        {/if}
        <span class="model clip" title={model.provider + " / " + model.model}>{model.demo ? "Scripted demo" : model.model}</span>
      {/if}
      <span class="grow"></span>
      {#if running}
        <button class="stop" aria-label="Stop" title="Stop run" disabled={!s.ready || cancelling} onclick={() => void s.mutate("run/cancel", { session_id: view.session_id, run_id: view.active_run_id })}>
          <Square fill="currentColor" />{cancelling ? "Stopping…" : "Stop"}
        </button>
      {/if}
      {#if view.question}
        <button class="primary" disabled={!s.ready || !answer.trim()} onclick={respond}><Check />Answer</button>
      {:else}
        {#if !running && !model.demo}<button title="Summarize conversation history" disabled={!s.ready || !view.runs.length} onclick={() => void s.compact()}>Compact</button>{/if}
        {#if canQueue}<button title="Queue next (Alt+Enter)" aria-label="Queue next" disabled={!s.ready || !draft.prompt.trim()} onclick={() => void s.submit("queue")}><ListPlus /><span>Queue next</span></button>{/if}
        <button class="primary send" title={running ? "Steer" : "Send (Enter)"} aria-label={running ? "Steer" : draft.plan ? "Make plan" : "Run task"} disabled={!canSend} onclick={() => void s.submit("send")}>
          {#if running}<span>Steer</span>{/if}<ArrowUp />
        </button>
      {/if}
    </div>
  </div>
  {#if !running && (model.demoQuestion || (!view.messages.length && (demoFile || !model.demo)))}
    <div class="suggestions row wrap">
      {#if !view.messages.length && (demoFile || !model.demo)}
        <button onclick={() => suggest("README.md")}><FileText />Read README.md</button>
        <button onclick={() => suggest("pyproject.toml")}><FileText />Explore pyproject.toml</button>
      {/if}
      {#if model.demoQuestion}<button disabled={!s.ready} onclick={() => void s.submit("demo")}><MessageCircleQuestion />Try a watch question</button>{/if}
    </div>
  {/if}
  <div class="footnote">
    <span>{#if model.allowCommands}<Terminal />{:else}<ShieldCheck />{/if}{policy}</span>
    {#if model.demo}
      {#if !demoFile && !model.demoQuestion}<span>Enable read or question in <code>vega-punk config</code> and restart.</span>
      {:else if demoFile}<span>Offline demo · Reads {draft.path}</span>
      {:else}<span>Offline demo · Questions only</span>{/if}
    {:else}<span>Prompts, history and tool results go to {model.provider}.</span>{/if}
  </div>
</section>
