/**
 * Image update checks (backend services/imageupdates.py): for each running container of the active
 * engine, whether its image tag has a newer image in the registry. One shared store for the page,
 * read again when the backend announces a change (event "imageUpdates") or the engine changes.
 */
import { useEffect, useSyncExternalStore } from "react";
import { api } from "./ddclient";
import { useEngine } from "../hooks/useEngine";

export type UpdateState = "update" | "pulled" | "current" | "pinned" | "local" | "unknown";

export interface ImageUpdateStatus {
  state: UpdateState;
  /** The reference the container was created from. */
  ref: string;
  /** Why it couldn't be checked (state unknown): auth | noLogin | authFailed | loginsOff | noHost |
   *  notFound | rateLimited | unreachable. */
  reason?: string;
  /** When the registry was asked (seconds since the epoch). */
  checkedAt?: number;
  name?: string;
  project?: string;
  service?: string;
}

export interface ImageUpdates {
  enabled: boolean;
  engineId: string;
  checkedAt: number | null;
  containers: Record<string, ImageUpdateStatus>;
}

let data: ImageUpdates | null = null;
let timer: number | undefined;
let interval: number | undefined;
const subscribers = new Set<() => void>();

async function load() {
  try {
    data = await api.get<ImageUpdates>("/image-updates");
    subscribers.forEach((s) => s());
  } catch {
    /* kept; tried again on the next event or backstop */
  }
}

/** Read the state again soon (debounced). */
export function reloadImageUpdates() {
  window.clearTimeout(timer);
  timer = window.setTimeout(() => void load(), 300);
}

function subscribe(cb: () => void) {
  subscribers.add(cb);
  if (subscribers.size === 1) {
    void load();
    interval = window.setInterval(() => void load(), 10 * 60_000);
  }
  return () => {
    subscribers.delete(cb);
    if (!subscribers.size) window.clearInterval(interval);
  };
}

/** The active engine's image update state; null until loaded (or while it belongs to another engine). */
export function useImageUpdates(): ImageUpdates | null {
  const { onEvent, engine } = useEngine();
  const engineId = engine?.engine?.id;
  useEffect(() => onEvent((e) => void (e.type === "imageUpdates" && reloadImageUpdates())), [onEvent]);
  const current = useSyncExternalStore(subscribe, () => data);
  useEffect(() => {
    if (engineId && current && current.engineId !== engineId) reloadImageUpdates();
  }, [engineId, current]);
  return current && (!engineId || current.engineId === engineId) ? current : null;
}

/** Look again now, asking the registries again. */
export async function checkImageUpdatesNow(): Promise<ImageUpdates> {
  data = await api.post<ImageUpdates>("/image-updates/check", {});
  subscribers.forEach((s) => s());
  return data;
}

export const getImageUpdateSettings = () => api.get<{ enabled: boolean }>("/image-updates/settings");
export async function setImageUpdateChecks(enabled: boolean) {
  const r = await api.put<{ enabled: boolean }>("/image-updates/settings", { enabled });
  reloadImageUpdates();
  return r;
}

/** The registry a reference's login belongs to, as `docker login` names it. */
export function registryOf(ref: string): string {
  const first = ref.split("/")[0];
  return ref.includes("/") && (/[.:]/.test(first) || first === "localhost" || first !== first.toLowerCase()) ? first : "docker.io";
}

function reasonText(reason: string | undefined, ref: string): string {
  const reg = registryOf(ref);
  switch (reason) {
    case "auth":
      return "the registry wants a login (a private image, or one the registry doesn't have); Pierside asks for your docker login when a Pierside window is open";
    case "noLogin":
      return `the registry wants a login, and there is no docker login for ${reg} where the engine's docker CLI keeps them (docker login ${reg})`;
    case "authFailed":
      return `the registry refused your docker login for ${reg} (expired, or no access to this image)`;
    case "loginsOff":
      return "the registry wants a login, and Pierside doesn't use your docker logins (switched off in About)";
    case "noHost":
      return "the registry wants a login, and this window can't read your docker logins (Pierside's app and the extensions can)";
    case "plainHttp":
      return "the registry isn't on https, so Pierside doesn't send your login there from this computer; Pull asks the engine itself, which may do it";
    case "redirected":
      return "the registry redirected to another address, which wants a login; Pierside doesn't send yours there";
    case "notFound":
      return "the registry doesn't have this image or tag";
    case "rateLimited":
      return "the registry's rate limit was reached; checked again later";
    case "unreachable":
      return "the registry couldn't be reached";
  }
  return reason ?? "unknown reason";
}

/** A sentence for a status's tooltip. */
export function updateText(s: ImageUpdateStatus): string {
  const when = s.checkedAt ? ` (checked ${ago(s.checkedAt)})` : "";
  switch (s.state) {
    case "update":
      return `A newer ${s.ref} is in the registry${when}. Pull & recreate to use it.`;
    case "pulled":
      return `A newer ${s.ref} was already pulled; this container still runs the old one. Recreate it to use the new one.`;
    case "current":
      return `${s.ref} is the newest${when}.`;
    case "pinned":
      return "The image is pinned by its digest, so it never changes.";
    case "local":
      return "The image has no registry digest (built or loaded on this engine), so there's nothing to compare with.";
    default:
      return `Couldn't check for a newer image: ${reasonText(s.reason, s.ref)}.`;
  }
}

function ago(epoch: number): string {
  const s = Math.max(0, Date.now() / 1000 - epoch);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 36 * 3600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

/** Statuses that offer an update. */
export const hasUpdate = (s?: ImageUpdateStatus) => s?.state === "update" || s?.state === "pulled";
