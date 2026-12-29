/**
 * The engine this page shows. It is the one that was active when the page loaded; a switch in this window
 * reloads the page, but another window can switch the backend at any time. Volumes, images and projects go
 * by name, which are often the same on two servers, so every request about the engine's things says which
 * engine its page shows and the backend refuses it when another one is active (services/pageengine.py): a
 * change would happen on the wrong one, and an answer would show another engine's things as this one's.
 *
 * No imports, so tests can load it alone (dev/tests/test_page_engine.mjs).
 */

let engine: string | undefined;

/** Called with the active engine's id whenever the backend says it: the first one is the page's. Returns
 *  whether the page shows another engine than that. */
export function seenEngine(id: string | undefined): boolean {
  if (!id) return false;
  engine ??= id;
  return id !== engine;
}

/** Requests that don't concern the engine the page shows: Pierside's own settings, other engines, and
 *  jobs addressed by their id (following and stopping one must work wherever the backend is by now). */
const GLOBAL = /^\/(engines|notifications|standalone|commands|settings-transfer|glance|registries|mcp-access|diag|ws-info|download-state|system\/(version|host|licenses)|compose\/settings|image-updates\/settings|scans\/(settings|database\/java))(\/|\?|$)/;
const JOB = /^\/((volumes|images)\/(copy|push)|(builds|compose)\/run|forwards)\/[^/]+$|^\/scans\/jobs(\/|\?|$)/;

/** The record of a build this window ran with the user's own docker CLI: the local engine's, wherever the backend is by its end. */
const RECORD = /^\/builds\/runs(\?|$)/;

/** A request the backend refused because it is on another engine than the page: EngineMoved says so. */
export const isEngineChanged = (e: unknown): boolean => {
  const d = (e as { detail?: unknown } | null)?.detail;
  return !!d && typeof d === "object" && "engineChanged" in d;
};

/** `url` for the engine the page shows (`always`: for a WebSocket or a download the caller wants bound). */
export function onPageEngine(method: string, url: string, always = false): string {
  if (!engine) return url;
  if (!always && (GLOBAL.test(url) || (method === "POST" && RECORD.test(url)) || ((method === "DELETE" || method === "GET") && JOB.test(url)))) return url;
  return `${url}${url.includes("?") ? "&" : "?"}pageEngine=${encodeURIComponent(engine)}`;
}

/** The page's engine as a query parameter, for a WebSocket. */
export function pageEngineParam(): Record<string, string> {
  return engine ? { pageEngine: engine } : {};
}

// ---- switched away in another window ---------------------------------------------------------------------

export interface MovedTo {
  id: string;
  name: string;
}

let moved: MovedTo | null = null;
const listeners = new Set<() => void>();

/** The backend is on this engine now, not the page's (null: back on the page's). */
export function setMoved(to: MovedTo | null): void {
  if (moved?.id === to?.id) return;
  moved = to;
  listeners.forEach((l) => l());
}

export const movedTo = (): MovedTo | null => moved;

export function onMoved(l: () => void): () => void {
  listeners.add(l);
  return () => void listeners.delete(l);
}

// What a reload would lose (an edit not saved, a command that runs in this window): it waits for these.
const holds = new Set<object>();

/** Keeps the page from reloading by itself until the returned function is called. */
export function holdPage(): () => void {
  const h = {};
  holds.add(h);
  return () => void holds.delete(h);
}

export const pageHeld = (): boolean => holds.size > 0;
