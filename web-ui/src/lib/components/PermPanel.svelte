<script lang="ts">
  import { chatStore } from '../store.svelte';
  import { highlightCode } from '../highlight';
  import BusyButton from './BusyButton.svelte';
  import type { Pending } from '../types';

  interface Props {
    pending: Pending & { kind: 'perm' };
  }

  let { pending }: Props = $props();

  const options = $derived(pending.options);
  const detail = $derived(pending.detail ?? '');
  const detailHtml = $derived(detail ? highlightCode(detail, 'bash') : '');
</script>

    <div class="perm-panel">
      <div class="perm-title">{pending.title || 'Agent wants to:'}</div>
      {#if detail}
        <div class="perm-command">{@html detailHtml}</div>
      {/if}
  <div class="perm-actions">
    {#each options as option (option.optionId)}
      <BusyButton
        class={option.optionId === 'reject' ? 'no' : option.optionId === 'allow_always' || option.optionId === 'always' ? 'always' : 'yes'}
        onclick={() => chatStore.respondPermission(option.optionId)}
      >
        {option.name.toLowerCase()}
      </BusyButton>
    {/each}
  </div>
</div>

<style>
  .perm-panel {
    border: var(--border-w) solid var(--border);
    padding: var(--sp-8) var(--sp-10) var(--sp-11);
    display: flex;
    flex-direction: column;
    gap: var(--sp-8);
  }

  .perm-title {
    font-size: var(--fs-title);
  }

  .perm-command {
    font-family: var(--mono);
    font-size: var(--fs-sm);
    line-height: var(--lh-base);
    background: var(--bg-code);
    padding: var(--sp-4);
    max-height: 200px;
    overflow: auto;
    overscroll-behavior: contain;
    white-space: pre-wrap;
    word-break: break-word;
    overflow-wrap: anywhere;
  }

  .perm-actions {
    display: flex;
    gap: var(--sp-8);
    margin-top: var(--sp-5);
  }

  .perm-actions :global(button) {
    min-width: 70px;
    height: var(--control-sm);
    font-size: var(--fs-md);
    border: var(--border-w) solid var(--border);
  }

  .perm-actions :global(.yes) {
    background: var(--primary-bg);
    color: var(--primary-fg);
  }

  .perm-actions :global(.yes:hover) {
    background: var(--primary-bg-hover);
  }

  .perm-actions :global(.always) {
    background: var(--bg);
    color: var(--fg);
    border-color: var(--fg);
  }

  /* Outlined button: hover must stay an outline. Filling with the ink color
     inverted the button and put ink-on-ink text under it. */
  .perm-actions :global(.always:hover) {
    background: var(--bg-hover-alt);
    color: var(--fg);
  }

  .perm-actions :global(.no) {
    background: var(--border-soft);
    color: var(--fg);
  }

  .perm-actions :global(.no:hover) {
    background: var(--bg-hover-alt);
  }
</style>
