// Ctrl/Cmd+C handling for the hosted (VS Code webview) UI.
//
// The webview's own copy is dead: the iframe has no clipboard permission, so
// selecting text and pressing the shortcut leaves the clipboard empty. This
// listener re-sends whatever is selected through the clipboard bridge, which
// asks the extension host to write it.
//
// preventDefault is deliberately never called. When a platform does run its
// native copy as well, both paths write the same text; inputs keep their own
// copy behavior too.

import { copyText } from './clipboard';
import { toast } from './toast.svelte';

function isCopyShortcut(e: KeyboardEvent): boolean {
  return (
    (e.ctrlKey || e.metaKey) &&
    !e.altKey &&
    !e.shiftKey &&
    e.key.toLowerCase() === 'c'
  );
}

/** Selected text for a keydown target, or '' when nothing is selected. */
function selectedText(target: EventTarget | null): string {
  if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
    const start = target.selectionStart ?? 0;
    const end = target.selectionEnd ?? 0;
    return end > start ? target.value.slice(start, end) : '';
  }
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed) return '';
  return selection.toString();
}

export function installCopyShortcut(): void {
  window.addEventListener(
    'keydown',
    (e) => {
      if (!isCopyShortcut(e)) return;
      const text = selectedText(e.target);
      if (!text.trim()) return;
      void copyText(text).then((ok) => {
        if (!ok) {
          toast('copy failed: the clipboard is not reachable here', 'error');
        }
      });
    },
    // Capture: read the selection before any app handler can change it.
    true,
  );
}
