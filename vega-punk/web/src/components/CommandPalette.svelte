<script lang="ts">
  import { tick } from "svelte";
  import { ChevronRight, Search, X } from "@lucide/svelte";

  let { items, ready }: { items: { title: string; run: () => void }[]; ready: boolean } = $props();
  let search = $state("");
  let palette: HTMLDialogElement;
  let index = $state(0);
  const query = $derived(search.trim().toLocaleLowerCase());
  const commands = $derived(items.filter(item => item.title.toLocaleLowerCase().includes(query)));

  export function open() {
    search = "";
    index = 0;
    palette.showModal();
  }
  function execute(i: number) {
    if (!ready || !commands[i]) return;
    palette.close();
    commands[i].run();
  }
  function navigate(event: KeyboardEvent) {
    if (event.key === "Enter") {
      // A command can open another dialog and move focus to its first button.
      event.preventDefault();
      execute(index);
      return;
    }
    if (!commands.length || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    index = (index + commands.length + step) % commands.length;
    void tick().then(() => palette.querySelector(".chosen")?.scrollIntoView({ block: "nearest" }));
  }
</script>

<dialog aria-label="Command palette" bind:this={palette}>
  <div class="field"><Search /><input placeholder="Find a command or session…" aria-label="Find a command or session" bind:value={search}
    oninput={() => index = 0} onkeydown={navigate} /><button aria-label="Close palette" onclick={() => palette.close()}><X /></button></div>
  <div class="choices">
    {#each commands as c, i}
      <button class={{chosen: i === index}} disabled={!ready} onclick={() => execute(i)}><ChevronRight /><span class="clip">{c.title}</span></button>
    {:else}<p>No matches</p>{/each}
  </div>
</dialog>
