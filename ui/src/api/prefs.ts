/**
 * Where view settings (sidebar, filters, sort, column widths, ...) are kept:
 *   - Rancher's view and the dev server: browser storage, as always;
 *   - the separate window: the backend (routers/standalone.py). Its address includes the backend's
 *     host port, which changes when the backend container is recreated, and browser storage is per
 *     address, so it would lose its settings. They are loaded once before the first render and saved
 *     shortly after each change; the two views keep separate settings either way.
 */
import { api, sessionToken, standalone } from "./ddclient";

const PREFIX = "pierside:";
const SAVE_DELAY_MS = 500;

let windowPrefs: Record<string, unknown> | null = null; // set only in the separate window
let saveTimer: number | undefined;
let loaded = true; // false: the settings couldn't be read, so what is kept isn't known

/** Separate window start-up: fetch its settings (falls back to defaults if that fails). */
export async function loadWindowPrefs(): Promise<void> {
  if (!standalone) return;
  try {
    windowPrefs = await api.get<Record<string, unknown>>("/standalone/prefs");
  } catch {
    windowPrefs = {};
    loaded = false;
  }
  // Last changes before the window closes: a keepalive request outlives the page.
  window.addEventListener("pagehide", () => {
    if (saveTimer === undefined || !loaded) return;
    window.clearTimeout(saveTimer);
    saveTimer = undefined;
    void fetch("/standalone/prefs", {
      method: "PUT",
      keepalive: true,
      headers: { "Content-Type": "application/json", "X-Pierside-Token": sessionToken() ?? "" },
      body: JSON.stringify(windowPrefs),
    }).catch(() => undefined);
  });
}

export function readPref<T>(key: string): T | undefined {
  if (windowPrefs) return key in windowPrefs ? (windowPrefs[key] as T) : undefined;
  try {
    const raw = localStorage.getItem(PREFIX + key);
    return raw != null ? (JSON.parse(raw) as T) : undefined;
  } catch {
    return undefined;
  }
}

/** Typed commands and build arguments, not choices: never exported, nor taken from a file. */
const PRIVATE = /^(terminal\.history$|builds\.last\.)/;
const shareable = (prefs: Record<string, unknown>) => Object.fromEntries(Object.entries(prefs).filter(([k]) => !PRIVATE.test(k)));

/** Every view setting of this view (settings export). */
export function allPrefs(): Record<string, unknown> {
  if (windowPrefs) return shareable(windowPrefs);
  const out: Record<string, unknown> = {};
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (!k?.startsWith(PREFIX)) continue;
      try {
        out[k.slice(PREFIX.length)] = JSON.parse(localStorage.getItem(k) ?? "null");
      } catch {
        /* not ours to read */
      }
    }
  } catch {
    /* storage unavailable */
  }
  return shareable(out);
}

/** Save the window's settings. When they couldn't be read at the start, first what is kept: only the ones
 *  changed since then replace it, never the whole of it. */
async function saveWindowPrefs(): Promise<void> {
  if (!loaded) {
    const kept = await api.get<Record<string, unknown>>("/standalone/prefs");
    windowPrefs = { ...kept, ...windowPrefs };
    loaded = true;
  }
  await api.put("/standalone/prefs", windowPrefs);
}

/** Take imported view settings over (each key replaced; others kept), saved before the caller reloads. */
export async function applyPrefs(prefs: Record<string, unknown>): Promise<void> {
  for (const [k, v] of Object.entries(shareable(prefs))) writePref(k, v);
  if (windowPrefs) {
    window.clearTimeout(saveTimer);
    saveTimer = undefined;
    await saveWindowPrefs();
  }
}

export function writePref(key: string, value: unknown): void {
  if (windowPrefs) {
    windowPrefs[key] = value;
    window.clearTimeout(saveTimer);
    saveTimer = window.setTimeout(() => {
      saveTimer = undefined;
      void saveWindowPrefs().catch(() => undefined);
    }, SAVE_DELAY_MS);
    return;
  }
  try {
    localStorage.setItem(PREFIX + key, JSON.stringify(value));
  } catch {
    /* storage unavailable */
  }
}
