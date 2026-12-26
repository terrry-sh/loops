<script lang="ts">
  import { Check, Copy } from "@lucide/svelte";
  let { text }: { text: string } = $props();
  let copied = $state(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
      setTimeout(() => copied = false, 1300);
    } catch { window.prompt("Copy text", text); }
  }
</script>
<button title="Copy message" aria-label={copied ? "Copied" : "Copy message"} onclick={copy}>
  {#if copied}<Check />{:else}<Copy />{/if}
</button>
