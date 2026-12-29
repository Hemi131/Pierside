/**
 * The notification center's data (backend: services/notifications.py). One store per window, read at
 * start and again whenever the backend says the list changed (event `notifications`), so read / unread
 * is the same in every window on the backend.
 *
 * Entries made here (toasts, local Compose runs) are sent in batches; while the backend can't be reached
 * they wait (at most MAX_WAITING) and go with the next batch.
 */
import { useSyncExternalStore } from "react";
import { api } from "./ddclient";
import { readPref, writePref } from "./prefs";

export type NotificationSource = "alert" | "job" | "toast" | "update" | "ai";
export type NotificationSeverity = "error" | "warning" | "info" | "success";

export interface NotificationLink {
  route: string[];
  /** The engine the route belongs to; another than the active one means switching first. */
  engineId?: string;
  /** Alerts about a container: its name, to find it after it was recreated or removed. */
  name?: string;
}

export interface Notification {
  id: string;
  /** Seconds since the epoch: the last time (folded repeats move it), and the first. */
  at: number;
  firstAt: number;
  source: NotificationSource;
  severity: NotificationSeverity;
  engineId?: string | null;
  engineName?: string | null;
  title: string;
  text: string;
  link?: NotificationLink | null;
  key?: string | null;
  count: number;
  read: boolean;
  ref?: string;
  alert?: { kind: string; name: string; containerId: string; serviceId: string; muteKey: string };
}

export interface NotificationSettings {
  /** Alert key -> muted until (seconds since the epoch). */
  mutes: Record<string, number>;
  /** Seconds since the epoch; 0 = not paused. */
  pausedUntil: number;
}

interface State {
  loaded: boolean;
  items: Notification[];
  unread: number;
  unreadErrors: boolean;
  settings: NotificationSettings;
}

let state: State = { loaded: false, items: [], unread: 0, unreadErrors: false, settings: { mutes: {}, pausedUntil: 0 } };
const listeners = new Set<() => void>();

function set(next: Partial<State>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}

function recount(items: Notification[]): Partial<State> {
  return { items, unread: items.filter((i) => !i.read).length, unreadErrors: items.some((i) => !i.read && i.severity === "error") };
}

export function useNotifications(): State {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => void listeners.delete(l);
    },
    () => state,
  );
}

export function notificationSettings(): NotificationSettings {
  return state.settings;
}

// ---- reading --------------------------------------------------------------------------------------------

let loadTimer: number | undefined;
let loading = false;
let loadAgain = false;

async function load() {
  if (loading) {
    loadAgain = true;
    return;
  }
  loading = true;
  try {
    const r = await api.get<{ items: Notification[]; unread: number; unreadErrors: boolean; settings: NotificationSettings }>("/notifications");
    set({ loaded: true, items: r.items, unread: r.unread, unreadErrors: r.unreadErrors, settings: r.settings });
  } catch {
    /* an older backend, or not reachable now: the next change tries again */
  } finally {
    loading = false;
    if (loadAgain) {
      loadAgain = false;
      refreshNotifications();
    }
  }
}

/** Read the list again soon (several changes in a row: once). */
export function refreshNotifications(): void {
  window.clearTimeout(loadTimer);
  loadTimer = window.setTimeout(() => void load(), 300);
}

let started = false;
/** Once per window: the first read, the move of mutes kept in this window's prefs to the backend, and
 *  sending what waited. */
export function startNotifications(): void {
  if (started) return;
  started = true;
  void load().then(migrateMutes);
}

const OLD_MUTES_PREF = "alerts.mutes";
const OLD_PAUSE_PREF = "alerts.pausedUntil";

async function migrateMutes() {
  const mutes = readPref<Record<string, number>>(OLD_MUTES_PREF);
  const paused = readPref<number>(OLD_PAUSE_PREF);
  if (!mutes && !paused) return;
  const now = Date.now();
  const addMutes = Object.fromEntries(Object.entries(mutes ?? {}).filter(([, t]) => t > now).map(([k, t]) => [k, t / 1000]));
  try {
    await saveSettings({ addMutes, ...(paused && paused > now ? { pausedUntil: paused / 1000 } : {}) });
    writePref(OLD_MUTES_PREF, null);
    writePref(OLD_PAUSE_PREF, null);
  } catch {
    /* next start */
  }
}

// ---- adding -------------------------------------------------------------------------------------------

export interface NewNotification {
  source: "toast" | "job";
  severity: NotificationSeverity;
  title?: string;
  text: string;
  engineId?: string;
  link?: NotificationLink;
  read?: boolean;
}

const MAX_WAITING = 50;
let waiting: { entry: NewNotification; resolve: (id: string | undefined) => void }[] = [];
let sendTimer: number | undefined;
let currentEngine: string | undefined;

/** The active engine: what a toast is about when it says nothing else. Set by NotificationsSync. */
export function setCurrentEngine(id: string | undefined): void {
  currentEngine = id;
}

/** Keep an entry; resolves its id once the backend has it (undefined if it never got there). */
export function addNotification(entry: NewNotification): Promise<string | undefined> {
  return new Promise((resolve) => {
    waiting.push({ entry: { engineId: currentEngine, ...entry }, resolve });
    while (waiting.length > MAX_WAITING) waiting.shift()!.resolve(undefined);
    window.clearTimeout(sendTimer);
    sendTimer = window.setTimeout(() => void send(), 300);
  });
}

let sending = false;
async function send() {
  sendTimer = undefined;
  if (sending || !waiting.length) return;
  sending = true;
  const batch = waiting;
  waiting = [];
  try {
    const { ids } = await api.post<{ ids: string[] }>("/notifications", { items: batch.map((b) => b.entry) });
    batch.forEach((b, i) => b.resolve(ids[i]));
  } catch (e) {
    const status = (e as { status?: number }).status;
    if (status && status >= 400 && status < 500) batch.forEach((b) => b.resolve(undefined)); // refused: retrying won't help
    else {
      const all = [...batch, ...waiting];
      all.slice(0, Math.max(0, all.length - MAX_WAITING)).forEach((b) => b.resolve(undefined));
      waiting = all.slice(-MAX_WAITING);
      window.clearTimeout(sendTimer);
      sendTimer = window.setTimeout(() => void send(), 10_000);
    }
  } finally {
    sending = false;
    if (waiting.length && sendTimer === undefined) sendTimer = window.setTimeout(() => void send(), 300);
  }
}

// ---- read / unread, removing ------------------------------------------------------------------------

/** Mark entries read (or unread again). Shown at once here; the backend tells the other windows. */
export function markNotifications(ids: string[], read = true): void {
  if (!ids.length) return;
  const wanted = new Set(ids);
  set(recount(state.items.map((i) => (wanted.has(i.id) ? { ...i, read } : i))));
  void api.post("/notifications/read", { ids, read }).catch(() => refreshNotifications());
}

export function markAllNotificationsRead(): void {
  set(recount(state.items.map((i) => (i.read ? i : { ...i, read: true }))));
  void api.post("/notifications/read", { all: true }).catch(() => refreshNotifications());
}

/** The result of a job (e.g. `imagecopy:<id>`) was seen where it ran: its entry needs no attention. */
export function markJobSeen(ref: string): void {
  if (document.hidden) return; // finished in a window nobody is looking at: it stays unread
  void api.post("/notifications/read", { refs: [ref] }).catch(() => undefined);
}

export function removeNotification(id: string): void {
  set(recount(state.items.filter((i) => i.id !== id)));
  void api.del(`/notifications/${encodeURIComponent(id)}`).catch(() => refreshNotifications());
}

export function clearNotifications(readOnly: boolean): void {
  set(recount(readOnly ? state.items.filter((i) => !i.read) : []));
  void api.del(`/notifications${readOnly ? "?read=true" : ""}`).catch(() => refreshNotifications());
}

// ---- mutes and the pause ------------------------------------------------------------------------------

export function saveSettings(s: { mutes?: Record<string, number>; addMutes?: Record<string, number>; removeMutes?: string[]; pausedUntil?: number }): Promise<NotificationSettings> {
  return api.put<NotificationSettings>("/notifications/settings", s).then((r) => {
    set({ settings: r });
    return r;
  });
}

/** Until when (ms) alerts about `key` are silenced, by a mute or the pause; 0 = not. */
export function mutedUntil(key: string, nowMs = Date.now()): number {
  const { mutes, pausedUntil } = state.settings;
  const paused = pausedUntil * 1000;
  const muted = (mutes[key] ?? 0) * 1000;
  return Math.max(paused > nowMs ? paused : 0, muted > nowMs ? muted : 0);
}

export function muteAlerts(keys: string[], untilMs: number): Promise<NotificationSettings> {
  return saveSettings({ addMutes: Object.fromEntries(keys.map((k) => [k, untilMs / 1000])) });
}

export function unmuteAlert(key: string): Promise<NotificationSettings> {
  return saveSettings({ removeMutes: [key] }); // not this window's list: another one may have muted something since
}

export function pauseAlerts(untilMs: number): Promise<NotificationSettings> {
  return saveSettings({ pausedUntil: untilMs / 1000 });
}

// ---- opening the panel --------------------------------------------------------------------------------

/** Opens the notification panel from anywhere (the alert snackbar's "All notifications"). */
export function openNotifications(): void {
  window.dispatchEvent(new Event("pierside:open-notifications"));
}

export function onOpenNotifications(l: () => void): () => void {
  window.addEventListener("pierside:open-notifications", l);
  return () => window.removeEventListener("pierside:open-notifications", l);
}
