<script lang="ts">
  import { ImagePlus, X, ArrowUp, Check, ChevronsUpDown, ClipboardList, FileText, Hammer, ListPlus, Plus, ShieldCheck, Square, Terminal } from "@lucide/svelte";
  import { session as s } from "../state/session.svelte";

  let picker = $state<HTMLInputElement>();
  const accepted = ["image/png", "image/jpeg", "image/webp", "image/gif"];
  let context = $state(false);
  let answer = $state("");
  let prompt = $state<HTMLTextAreaElement>();
  let reply = $state<HTMLTextAreaElement>();
  let view = $derived(s.current!);
  let draft = $derived(s.draft!);
  let model = $derived(s.model!);
  let current = $derived(view.selection ?? model);
  let modelDialog: HTMLDialogElement;
  const providerNames: Record<string, string> = { openai: "OpenAI", copilot: "GitHub Copilot", google: "Google Gemini" };
  let provider = $state("");
  let modelId = $state("");
  let effort = $state("default");
  let editing = $state("");
  function chooseModel() {
    provider = current.provider;
    modelId = current.model;
    effort = current.reasoning;
    editing = view.session_id;
    modelDialog.showModal();
  }
  function saveModel(event: SubmitEvent) {
    event.preventDefault();
    if (!modelId.trim() || editing !== view.session_id) return;
    modelDialog.close();
    void s.mutate("session/model", { session_id: editing, expected_seq: view.seq,
      selection: { provider, model: modelId.trim(), reasoning: effort } });
  }
  let running = $derived(!!view.active_run_id);
  let cancelling = $derived(view.runs.at(-1)?.status === "cancelling");
  let hasInput = $derived(!draft.reading && (!!draft.prompt.trim() || draft.images.length > 0));
  let canSend = $derived(s.ready && !cancelling && (!running || s.has("run_steer")) && hasInput);
  let canQueue = $derived(running && s.has("follow_ups") && !cancelling);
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
  async function attach(files: File[]) {
    const target = draft;
    if (!files.length || target.reading || s.busy) return;
    if (files.some(file => !accepted.includes(file.type))) {
      s.error = "Choose a PNG, JPEG, WebP or still GIF."; return;
    }
    if (target.images.length + files.length > 4 || [...target.images, ...files].reduce((n, f) => n + f.size, 0) > 8 * 1024 * 1024) {
      s.error = "Attach up to four images totalling at most 8 MiB."; return;
    }
    target.reading = true;
    s.error = "";
    try {
      const images = await Promise.all(files.map(async file => {
        const url = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result));
          reader.onerror = reject;
          reader.readAsDataURL(file);
        });
        return {name: file.name || "Screenshot", size: file.size, url};
      }));
      target.images = [...target.images, ...images];
      if (target === draft) prompt?.focus();
    } catch { s.error = "Unable to read that image."; }
    finally { target.reading = false; }
  }
  function paste(event: ClipboardEvent) {
    const files = Array.from(event.clipboardData?.files ?? []);
    if (files.length && s.has("images")) {
      event.preventDefault();
      void attach(files);
    }
  }
  function suggest(path: string) {
    draft.prompt = "Read " + path + " and explain this project.";
    prompt?.focus();
  }
  let commandDialog: HTMLDialogElement;
  async function send() {
    if (s.has("extensions") && ["/commands", "/reload"].includes(draft.prompt.trim())) {
      const list = draft.prompt.trim() === "/commands";
      draft.prompt = "";
      if (list) commandDialog.showModal();
      await s.reloadConfig(!list);
    } else if (current.model) await s.submit("send");
    else chooseModel();
  }
  function decide(answer: "Deny" | "Allow once") {
    const q = view.question;
    if (!q?.approval) return;
    void s.mutate("run/answer_question", {
      session_id: view.session_id, run_id: q.run_id, question_id: q.question_id, answer, approval: true,
    });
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
    } else if (canSend) void send();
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
        <div class="row"><span class="clip" title={item.text}>{#if item.imageCount}{item.imageCount} image{item.imageCount === 1 ? "" : "s"} · {/if}{item.text}</span><button disabled={!s.ready} onclick={() => follow("remove", item.follow_up_id)}>Remove</button></div>
      {/each}
    </div>
  {/if}
  <div class="input-card">
    {#if view.question}
      {#if view.question.approval}
        <strong role="status">Action requires approval</strong>
        <pre class="approval">{view.question.question}</pre>
      {:else}
      <strong role="status">{view.question.question}</strong>
      <div class="row wrap">{#each view.question.options as option}
        <button class={{outlined: true, chosen: option === answer}} onclick={() => { answer = option; reply?.focus(); }}>{option}</button>
      {/each}</div>
      <textarea aria-label="Your answer" bind:this={reply} bind:value={answer} onkeydown={key} placeholder="Type your answer…" rows="2" maxlength="8000"></textarea>
      {/if}
    {:else}
      {#if context}
        <div class="context">
          <label>Instructions<input placeholder="Keep the answer concise…" maxlength="2000" bind:value={draft.instructions} /></label>
          {#if running}<small>Context and mode apply to the next queued task.</small>{/if}
        </div>
      {/if}
      {#if draft.images.length || draft.reading}
        <div class="row wrap attachments">
          {#each draft.images as image, index}
            <button title={"Remove " + image.name} aria-label={"Remove image " + (index + 1)} disabled={s.busy}
              onclick={() => draft.images = draft.images.filter((_, i) => i !== index)}>
              <img alt={image.name} src={image.url} /><X />
            </button>
          {/each}
          {#if draft.reading}<small role="status">Reading images…</small>{/if}
        </div>
      {/if}
      <textarea id="prompt" onpaste={paste}
        ondragover={(event) => { if (s.has("images") && event.dataTransfer?.types.includes("Files")) event.preventDefault(); }}
        ondrop={(event) => { if (s.has("images") && event.dataTransfer?.files.length) { event.preventDefault(); void attach(Array.from(event.dataTransfer.files)); } }} aria-label="Task for Vega-punk" bind:this={prompt} bind:value={draft.prompt} onkeydown={key}
        placeholder={running ? "Guide this run or queue a follow-up…" : draft.plan ? "Describe what you want to plan…" : "Ask Vega-punk to do something…"}
        rows="2" maxlength="8000"></textarea>
    {/if}
    <div class="row input-actions">
      {#if !view.question}
        <button aria-label="Task context" title="Task context" class={{chosen: context || !!draft.instructions}} onclick={() => context = !context}><Plus /></button>
        {#if s.has("images")}
          <input hidden type="file" multiple accept={accepted.join(",")} bind:this={picker}
            onchange={(event) => { const input = event.currentTarget; void attach(Array.from(input.files ?? [])); input.value = ""; }} />
          <button aria-label="Attach images" title="Attach images, drop files or paste a screenshot" disabled={draft.reading || s.busy || draft.images.length >= 4}
            onclick={() => picker?.click()}><ImagePlus /></button>
        {/if}
        {#if s.has("plan")}
          <button aria-label="Plan only" aria-pressed={draft.plan} class={{plan: draft.plan}}
            title="Toggle read-only planning for the next task" onclick={() => draft.plan = !draft.plan}>
            {#if draft.plan}<ClipboardList />Plan{:else}<Hammer />Build{/if}<ChevronsUpDown />
          </button>
        {/if}
        {#if s.has("model")}
          <button class="model clip" aria-label="Choose model" title={current.provider + " / " + current.model + " · " + current.reasoning}
            disabled={!s.ready || running || !!view.follow_ups.length} onclick={chooseModel}>
            <span class="clip">{current.model || "Choose model"}{current.reasoning !== "default" ? " · " + current.reasoning : ""}</span><ChevronsUpDown />
          </button>
        {:else}<span class="model clip">{model.model}</span>{/if}
      {/if}
      <span class="grow"></span>
      {#if running}
        <button class="stop" aria-label="Stop" title="Stop run" disabled={!s.ready || cancelling} onclick={() => void s.mutate("run/cancel", { session_id: view.session_id, run_id: view.active_run_id })}>
          <Square fill="currentColor" />{cancelling ? "Stopping…" : "Stop"}
        </button>
      {/if}
      {#if view.question}
        {#if view.question.approval}
          <button class="outlined" disabled={!s.ready} onclick={() => decide("Deny")}>Deny</button>
          <button class="primary" disabled={!s.ready} onclick={() => decide("Allow once")}>Allow once</button>
        {:else}
          <button class="primary" disabled={!s.ready || !answer.trim()} onclick={respond}><Check />Answer</button>
        {/if}
      {:else}
        {#if !running}<button title="Summarize conversation history" disabled={!s.ready || !view.runs.length} onclick={() => void s.compact()}>Compact</button>{/if}
        {#if canQueue}<button title="Queue next (Alt+Enter)" aria-label="Queue next" disabled={!s.ready || !hasInput} onclick={() => void s.submit("queue")}><ListPlus /><span>Queue next</span></button>{/if}
        <button class="primary send" title={running ? "Steer" : "Send (Enter)"} aria-label={running ? "Steer" : draft.plan ? "Make plan" : "Run task"} disabled={!canSend} onclick={() => void send()}>
          {#if running}<span>Steer</span>{/if}<ArrowUp />
        </button>
      {/if}
    </div>
  </div>
  {#if !running && !view.messages.length}
    <div class="suggestions row wrap">
      <button onclick={() => suggest("README.md")}><FileText />Read README.md</button>
      <button onclick={() => suggest("pyproject.toml")}><FileText />Explore pyproject.toml</button>
    </div>
  {/if}
  <div class="footnote">
    <span>{#if model.allowCommands}<Terminal />{:else}<ShieldCheck />{/if}{policy}</span>
    <span>Prompts, images, history and tool results go to {current.provider}.</span>
  </div>
</section>

<dialog bind:this={commandDialog} class="command-list" aria-label="Workspace commands">
  <div class="row"><strong>Commands, prompts and skills</strong><span class="grow"></span>
    <button aria-label="Close commands" onclick={() => commandDialog.close()}><X /></button></div>
  {#each s.commands as command}
    <button disabled={!s.ready} onclick={() => {
      draft.prompt = command.slash + " " + draft.prompt;
      commandDialog.close();
      prompt?.focus();
    }}><code>{command.slash}</code><span class="clip">{command.description}</span></button>
  {:else}<p>Add Markdown files to .vega/commands or .vega/prompts, or skills to .agents/skills.</p>{/each}
</dialog>

<dialog bind:this={modelDialog} aria-labelledby="model-title" class="model-picker">
  <form onsubmit={saveModel}>
    <h2 id="model-title">Session model</h2>
    <label>Provider
      <select bind:value={provider} onchange={() => { modelId = ""; effort = "default"; }}>
        {#each model.providers as name}<option value={name}>{providerNames[name] ?? name}</option>{/each}
      </select>
    </label>
    <label>Model ID<input required maxlength="512" bind:value={modelId} placeholder="Enter a model ID" /></label>
    <label>Reasoning effort
      <select bind:value={effort}>
        {#each ["default","none","minimal","low","medium","high","xhigh","max"] as level}
          <option value={level}>{level}</option>
        {/each}
      </select>
    </label>
    <p>Levels vary by model. Default leaves the choice to the provider.</p>
    <p>Future requests will send this session’s history, images and tool results to <strong>{provider}</strong>. The server supplies the endpoint and credentials.</p>
    <div class="row">
      <button type="button" onclick={() => modelDialog.close()}>Cancel</button>
      <button class="primary" type="submit" disabled={!s.ready || !modelId.trim() || running || editing !== view.session_id}>Apply model</button>
    </div>
  </form>
</dialog>

<style>
  pre.approval { max-height: 32vh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; padding: 8px; font-size: 13px; }
  .command-list { width: 480px; max-height: 75vh; }
  .command-list > button { width: 100%; justify-content: start; gap: 12px; }
  .command-list code { flex-shrink: 0; }
  .command-list span { color: var(--sub); }
  .model-picker { width: 410px; }
  .model-picker label { display: grid; gap: 4px; margin-top: 14px; }
  .model-picker input, .model-picker select { border: 1px solid var(--line); border-radius: 7px; padding: 8px; background: transparent; font: inherit; color: inherit; }
  .model-picker .row { justify-content: end; }
  .model-picker p { font-size: 13px; line-height: 1.5; }
  button.model { min-width: 64px; max-width: min(42vw, 340px); }
  .attachments { padding: .5rem .75rem 0; }
  .attachments button { padding: .2rem; height: auto; background: var(--surface); }
  .attachments img { width: 5rem; height: 3.5rem; object-fit: contain; border-radius: .35rem; }
  input[hidden] { display: none; }
</style>
