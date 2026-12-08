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
  /** Why it couldn't be checked (state unknown): auth | notFound | rateLimited | unreachable. */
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

const REASONS: Record<string, string> = {
  auth: "the registry wants a login (a private image, which Pierside can't check without your registry logins, or one the registry doesn't have)",
  notFound: "the registry doesn't have this image or tag",
  rateLimited: "the registry's rate limit was reached; checked again later",
  unreachable: "the registry couldn't be reached",
};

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
      return `Couldn't check for a newer image: ${REASONS[s.reason ?? ""] ?? s.reason ?? "unknown reason"}.`;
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
