// Clipboard writes for both runtime modes.
//
// Inside the VS Code webview the UI runs in a sandboxed iframe: the page has
// no clipboard permission, so the browser's own Ctrl/Cmd+C leaves the
// clipboard empty. Hosted copies therefore go through the extension host,
// which owns a real clipboard API. The standalone browser keeps using the
// standard clipboard APIs (with a legacy execCommand fallback).

import { getVsCodeApi, isVsCodeHost, onHostMessage } from './bridge';

// A missing reply (host restarting, view disposed) must not hang the caller.
const HOST_TIMEOUT_MS = 2000;

type Waiter = (ok: boolean) => void;

const waiters = new Map<number, Waiter>();
let nextCopyId = 0;
let hostListenerReady = false;

function ensureHostListener(): void {
  if (hostListenerReady) return;
  hostListenerReady = true;
  onHostMessage((msg: any) => {
    if (!msg || msg.type !== 'raggie-copy-result') return;
    if (typeof msg.id !== 'number') return;
    const done = waiters.get(msg.id);
    if (!done) return;
    waiters.delete(msg.id);
    done(msg.ok === true);
  });
}

function copyViaHost(text: string): Promise<boolean> {
  const api = getVsCodeApi();
  if (!api) return Promise.resolve(false);
  ensureHostListener();
  const id = ++nextCopyId;
  return new Promise<boolean>((resolve) => {
    const timer = setTimeout(() => {
      waiters.delete(id);
      resolve(false);
    }, HOST_TIMEOUT_MS);
    waiters.set(id, (ok) => {
      clearTimeout(timer);
      resolve(ok);
    });
    api.postMessage({ type: 'raggie-copy', id, text });
  });
}

// Legacy path for browsers where navigator.clipboard is unavailable (plain
// http origins) or denied.
function copyWithTextarea(text: string): boolean {
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

async function copyInBrowser(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Permission or focus problem: try the legacy path instead.
  }
  return copyWithTextarea(text);
}

/** Copy text to the OS clipboard. Resolves false when the write failed. */
export async function copyText(text: string): Promise<boolean> {
  if (!text) return false;
  if (isVsCodeHost()) {
    return copyViaHost(text);
  }
  return copyInBrowser(text);
}
