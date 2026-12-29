import { useSyncExternalStore } from "react";
import { api, ApiError } from "../../api/ddclient";
import { dropEdits, mayLeave, maySwitch, type Losing } from "../../api/unsaved";

export interface EngineMeta {
  id: string;
  name: string;
  type: "local" | "ssh";
  publicHost?: string;
  target?: string;
  color?: string;
  /** SSH engines: see EngineEntry.signIn. */
  signIn?: SignInState;
}

/** saved: connects after a restart too; memory: until Pierside's backend restarts; needed: signed out
 *  (nothing to log in with); refused: signed out (the server refused what Pierside had). */
export type SignInState = "saved" | "memory" | "needed" | "refused";

export const isSignedOut = (s: SignInState | undefined) => s === "needed" || s === "refused";

export interface EngineEntry {
  id: string;
  name: string;
  type: "local" | "ssh";
  active: boolean;
  host?: string;
  port?: number;
  user?: string;
  socketPath?: string;
  mode?: "socket" | "stdio";
  publicHost?: string;
  fingerprint?: string | null;
  hasKey?: boolean;
  /** A saved password (not one kept in memory only). */
  hasPassword?: boolean;
  /** How it signs in: "" = not known (imported without its key or password). */
  authKind?: "key" | "password" | "";
  keyEncrypted?: boolean;
  signIn?: SignInState;
  /** Where its password / passphrase is: saved, in memory until a restart, or none. */
  secret?: "saved" | "memory" | null;
  color?: string;
}

export interface EngineList {
  engines: EngineEntry[];
  active: EngineMeta;
  error: string | null;
}

/**
 * Second line under an SSH engine's name: its address, unless the name already is the address (the
 * default when no name was given), which would just show it twice.
 */
export function engineSubtitle(name: string, address: string | undefined): string {
  return address && !isDefaultName(name, address) ? address : "SSH engine";
}

/** Whether an engine's name is just its address: `user@host`, which `address` may follow with `:port`. */
export function isDefaultName(name: string, address: string | undefined): boolean {
  return !!address && address.replace(/:\d+$/, "") === name;
}

/** Rename an engine ("" = back to the default, user@host) or set its colour ("" = none). */
export function updateEngine(id: string, patch: { name?: string; color?: string }): Promise<unknown> {
  return api.patch(`/engines/${encodeURIComponent(id)}`, patch);
}

/** A request URL for the server a page shows: the backend refuses it if another engine is active by then
 *  (a second window can still show the old server after a switch). */
export function onEngine(url: string, engineId: string | undefined): string {
  return engineId ? `${url}${url.includes("?") ? "&" : "?"}engine=${encodeURIComponent(engineId)}` : url;
}

/** A switch the user cancelled: nothing changed, nothing to report. */
export class SwitchCancelled extends Error {}

// One switch at a time in this window, whichever page started it, and every page shows the same one.
let switchingTo: string | null = null;
// Cancel was pressed. If the switch connected before that arrived (the backend can't stop it once
// connected), it goes back to where it came from as soon as it is done.
let cancelPressed = false;
const listeners = new Set<() => void>();

/** Called when this window starts or ends a switch. */
export function onSwitching(l: () => void): () => void {
  listeners.add(l);
  return () => void listeners.delete(l);
}

function setSwitching(id: string | null): void {
  switchingTo = id;
  listeners.forEach((l) => l());
}

/** Whether this window is switching engines itself (it reloads when that is done). */
export const isSwitching = () => switchingTo !== null;

/** The engine this window is switching to. */
export function useSwitching(): string | null {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => switchingTo,
  );
}

type SignInListener = (engineId: string, done: (signedIn: boolean) => void) => void;
let signInListener: SignInListener | null = null;

/** EngineSignInHost (Layout) answers sign-in requests; returns the unsubscribe. */
export function onSignInRequest(listener: SignInListener): () => void {
  signInListener = listener;
  return () => {
    if (signInListener === listener) signInListener = null;
  };
}

/** Ask the user to sign in to an engine (EngineSignInHost's dialog); true once they did. */
export function requestSignIn(engineId: string): Promise<boolean> {
  const listener = signInListener;
  if (!listener) return Promise.resolve(false);
  return new Promise((resolve) => listener(engineId, resolve));
}

/** Forget an engine's password / passphrase ("secret", saved and in memory) or its key ("key"). */
export function forgetCredentials(id: string, what: "secret" | "key"): Promise<EngineEntry> {
  return api.del<EngineEntry>(`/engines/${encodeURIComponent(id)}/credentials?what=${what}`);
}

const needsCredentials = (e: unknown) => e instanceof ApiError && (e.detail as { needsCredentials?: boolean } | undefined)?.needsCredentials === true;

const wouldLose = (e: unknown): Losing[] | undefined => (e instanceof ApiError ? (e.detail as { wouldLose?: Losing[] } | undefined)?.wouldLose : undefined);

/** The switch itself, with the questions the backend answers it with, each at most once. */
async function activate(id: string): Promise<void> {
  const url = `/engines/${encodeURIComponent(id)}/activate`;
  let signedIn = false;
  let lose = false;
  for (;;) {
    try {
      await api.post(lose ? `${url}?lose=true` : url);
      return;
    } catch (e) {
      const losing = wouldLose(e);
      if (needsCredentials(e) && !signedIn) {
        // Signed out (imported without its secrets, a password kept only until a restart, refused): sign
        // in, then go on with the switch.
        if (!(await requestSignIn(id))) throw new SwitchCancelled("Switch cancelled");
        signedIn = true;
      } else if (losing && !lose) {
        if (!(await maySwitch(losing)) || cancelPressed) throw new SwitchCancelled("Switch cancelled");
        lose = true;
      } else throw e;
    }
  }
}

/** Switch engines and start over on `hash` (a page of the new engine), reloading the UI so every view
 *  and socket starts clean. Rejects with `SwitchCancelled` after `cancelSwitch()`. */
export async function activateEngine(id: string, hash = "#/containers"): Promise<void> {
  if (switchingTo) throw new Error("Another engine switch is running: wait for it or cancel it first.");
  if (!(await mayLeave())) throw new SwitchCancelled("Switch cancelled");
  if (switchingTo) throw new Error("Another engine switch is running: wait for it or cancel it first.");
  setSwitching(id);
  cancelPressed = false;
  let from: string | undefined;
  try {
    from = (await api.get<EngineList>("/engines")).active?.id;
    await activate(id);
  } catch (e) {
    setSwitching(null);
    throw e instanceof SwitchCancelled || (e as Error).message === "Switch cancelled" ? new SwitchCancelled("Switch cancelled") : e;
  }
  if (cancelPressed && from && from !== id) {
    // Cancelled too late to stop it: back to where it came from, rather than staying (and loading) there.
    setSwitching(from);
    cancelPressed = false;
    try {
      await activate(from);
    } catch {
      /* it stays on the new engine; the reload below shows which one is active */
    }
    dropEdits();
    window.location.reload();
    return;
  }
  dropEdits();
  window.location.hash = hash;
  window.location.reload();
}

/** Stop this window's switch. While it still connects (an offline or overloaded server can hold it until
 *  the time limit) it stops at once; when it has connected already, it goes back once it is done. */
export async function cancelSwitch(): Promise<void> {
  if (!switchingTo) return;
  cancelPressed = true;
  await api.post("/engines/switch/cancel", { engine: switchingTo });
}

/** Show a failed switch, unless it was cancelled. */
export function switchFailed(err: unknown, show: (message: string) => void): void {
  if (!(err instanceof SwitchCancelled)) show((err as Error).message);
}
