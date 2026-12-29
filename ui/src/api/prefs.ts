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
const changed = new Set<string>(); // not saved yet: only these are sent, another window may have changed others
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
    if (!changed.size) return;
    window.clearTimeout(saveTimer);
    saveTimer = undefined;
    void fetch("/standalone/prefs", {
      method: "PUT",
      keepalive: true,
      headers: { "Content-Type": "application/json", "X-Pierside-Token": sessionToken() ?? "" },
      body: JSON.stringify(changes()),
    }).catch(() => undefined);
  });
}

const changes = () => Object.fromEntries([...changed].map((k) => [k, windowPrefs?.[k] ?? null]));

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

/** Save the settings changed here; the backend keeps the others as they are. When they couldn't be read at the
 *  start, what is kept is read first, for this window to use. */
async function saveWindowPrefs(): Promise<void> {
  if (!loaded) {
    const kept = await api.get<Record<string, unknown>>("/standalone/prefs");
    windowPrefs = { ...kept, ...windowPrefs };
    loaded = true;
  }
  const sent = changes();
  changed.clear();
  try {
    await api.put("/standalone/prefs", sent);
  } catch (e) {
    Object.keys(sent).forEach((k) => changed.add(k)); // with the next change
    throw e;
  }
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
    changed.add(key);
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
