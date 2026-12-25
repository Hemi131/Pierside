/**
 * Edit and Rename a container (backend services/containeredit.py, ws/edit.py).
 * `planEdit` mirrors the backend's `plan`, so the dialog can say before saving whether a change applies
 * live or recreates the container; the backend's own plan is the one applied.
 */
import { api } from "./ddclient";
import { quoteArg, splitArgs } from "./cliArgs";

export interface PortEntry {
  container: string;
  host: string;
  hostIp?: string;
  /** The host port Docker picked for an empty one (shown as a hint). */
  actual?: string | null;
  /** Run dialog: exposed by the image (container port fixed). */
  fixed?: boolean;
}
export interface VolumeEntry {
  /** The original entry (b0 / m0 / a0); none for a new one. */
  ref?: string;
  kind?: "bind" | "volume" | "tmpfs" | "anonymous" | string;
  source: string;
  target: string;
  readOnly: boolean;
  /** Edit: what else the mount has (z, a subpath, ...); an edited row keeps it. */
  options?: string;
  /** Run dialog: a VOLUME of the image. Without a source Docker makes an anonymous volume there. */
  fixed?: boolean;
}
export interface KeyValue {
  key: string;
  value: string;
  fromImage?: boolean;
}
export interface NetworkEntry {
  name: string;
  aliases: string[];
}
export interface RestartPolicy {
  name: "no" | "always" | "unless-stopped" | "on-failure" | string;
  maxRetries: number;
}

/** The form both ways: what the dialog shows and what it sends back. */
export interface ContainerSettings {
  name: string;
  image: string;
  ports: PortEntry[];
  volumes: VolumeEntry[];
  env: KeyValue[];
  restart: RestartPolicy;
  memory: number;
  cpus: number;
  /** null = the image's own. */
  cmd: string[] | null;
  /** null = the image's own, [] = none though the image has one. */
  entrypoint: string[] | null;
  networks: NetworkEntry[];
  labels: KeyValue[];
}

export interface SettingsFacts {
  id: string;
  imageId: string;
  /** Whether the image's name still means the image the container runs: a recreate takes what it means now. */
  imageTag: "same" | "moved" | "gone";
  /** A name for the image it runs, when that isn't "same"; null when the engine doesn't have it any more. */
  keepImage: string | null;
  imageCmd: string[] | null;
  imageEntrypoint: string[] | null;
  exposed: string[];
  cpuSource: "nano" | "quota" | "none";
  networkMode: string;
  networksEditable: boolean;
  autoRemove: boolean;
  running: boolean;
  paused: boolean;
  compose: { project: string; service: string | null; configFiles: string | null; workingDir: string | null } | null;
  refusal: string | null;
}

export interface EditForm {
  settings: ContainerSettings & { facts: SettingsFacts };
  generation: string;
}

export interface LayerChanges {
  count: number;
  paths: { path: string; kind: "modified" | "added" | "deleted" }[];
}

/** A container that uses this one's network, PID or IPC namespace; `why` = Pierside can't recreate it. */
export interface Sharer {
  name: string;
  running: boolean;
  how: string[];
  why: string | null;
}

/** What a recreate does to those, in a sentence or two. */
export function sharersText(sharers: Sharer[]): string {
  const can = sharers.filter((s) => !s.why);
  const list = (xs: Sharer[]) => xs.map((s) => s.name).join(", ");
  const how = [...new Set(can.flatMap((s) => s.how))].join(" and ");
  return [
    can.length ? `${list(can)} ${can.length === 1 ? "shares" : "share"} its ${how} and ${can.length === 1 ? "is" : "are"} recreated too (an old container with changed files is kept, stopped).` : "",
    ...sharers.filter((s) => s.why).map((s) => `${s.name} shares its ${s.how.join(" and ")} but can't be recreated: ${s.why}. It stops working until you make it again.`),
  ]
    .filter(Boolean)
    .join(" ");
}

export const NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]+$/;
export const NAME_RULE = "Letters, digits, _ . - (at least 2, starting with a letter or digit)";
export const KEEP_SUFFIX = "-before-edit";

export type Field = "name" | "image" | "ports" | "volumes" | "env" | "restart" | "memory" | "cpus" | "cmd" | "entrypoint" | "networks" | "labels";
export const FIELD_LABELS: Record<Field, string> = {
  name: "name",
  image: "image",
  ports: "ports",
  volumes: "volumes",
  env: "environment",
  restart: "restart policy",
  memory: "memory limit",
  cpus: "CPU limit",
  cmd: "command",
  entrypoint: "entrypoint",
  networks: "networks",
  labels: "labels",
};
const FIELDS = Object.keys(FIELD_LABELS) as Field[];

const portKey = (p: string) => (p.includes("/") ? p.trim() : `${p.trim()}/tcp`);
const sorted = <T,>(xs: T[]) => xs.map((x) => JSON.stringify(x)).sort();

/** A field's value as the backend's `_norm` compares it. */
function norm(field: Field, v: ContainerSettings[Field]): unknown {
  switch (field) {
    case "ports":
      return sorted((v as PortEntry[]).filter((p) => String(p.container).trim()).map((p) => [portKey(String(p.container)), (p.hostIp ?? "").trim(), String(p.host ?? "").trim()]));
    case "volumes":
      return sorted((v as VolumeEntry[]).filter((x) => x.target.trim()).map((x) => [x.source.trim(), x.target.trim(), !!x.readOnly]));
    case "env":
    case "labels":
      return sorted((v as KeyValue[]).filter((e) => e.key.trim()).map((e) => [e.key.trim(), e.value ?? ""]));
    case "restart": {
      const r = v as RestartPolicy;
      const name = r.name || "no";
      return [name, name === "on-failure" ? Number(r.maxRetries) || 0 : 0];
    }
    case "networks":
      return sorted((v as NetworkEntry[]).map((n) => [n.name, [...n.aliases].sort()]));
    case "memory":
      return Number(v) || 0;
    case "cpus":
      return Math.round((Number(v) || 0) * 1000) / 1000;
    case "cmd":
    case "entrypoint":
      return v ?? null;
    default:
      return typeof v === "string" ? v.trim() : v;
  }
}

export interface EditPlan {
  changed: Field[];
  live: Field[];
  recreate: Field[];
  mode: "none" | "live" | "recreate";
}

export function planEdit(current: ContainerSettings, facts: SettingsFacts, wanted: ContainerSettings): EditPlan {
  const changed = FIELDS.filter((f) => JSON.stringify(norm(f, current[f])) !== JSON.stringify(norm(f, wanted[f])));
  const live: Field[] = [];
  const recreate: Field[] = [];
  for (const f of changed) {
    if (f === "name" || f === "restart") live.push(f);
    else if (f === "memory") (wanted.memory > 0 ? live : recreate).push(f);
    else if (f === "cpus") (wanted.cpus > 0 && facts.cpuSource !== "quota" ? live : recreate).push(f);
    else if (f === "networks") {
      const have = new Map(current.networks.map((n) => [n.name, JSON.stringify([...n.aliases].sort())]));
      const keptSame = wanted.networks.every((n) => !have.has(n.name) || have.get(n.name) === JSON.stringify([...n.aliases].sort()));
      (keptSame && facts.networksEditable ? live : recreate).push(f);
    } else recreate.push(f);
  }
  if (recreate.length && facts.imageTag !== "same" && !changed.includes("image")) {
    changed.push("image");
    recreate.unshift("image");
  }
  return { changed, live, recreate, mode: recreate.length ? "recreate" : live.length ? "live" : "none" };
}

export const fieldList = (fs: Field[]) => fs.map((f) => FIELD_LABELS[f]).join(", ");

// ---- text forms of some fields ----

/** "512m" / "1.5g" / "300000k" / "1073741824" -> bytes; "" -> 0; NaN when unreadable. */
export function parseMemory(text: string): number {
  const t = text.trim().toLowerCase();
  if (!t) return 0;
  const m = /^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$/.exec(t);
  if (!m) return NaN;
  const mult = { "": 1, k: 1024, m: 1024 ** 2, g: 1024 ** 3, t: 1024 ** 4 }[m[2] as "" | "k" | "m" | "g" | "t"];
  return Math.round(parseFloat(m[1]) * mult);
}

export function formatMemory(bytes: number): string {
  if (!bytes) return "";
  for (const [unit, size] of [["g", 1024 ** 3], ["m", 1024 ** 2], ["k", 1024]] as const) {
    if (bytes % size === 0) return `${bytes / size}${unit}`;
  }
  return String(bytes);
}

/** A command as one line (quoted where needed) and back. */
export const argsText = (args: string[] | null) => (args ?? []).map(quoteArg).join(" ");
export const textArgs = (text: string): string[] | null => (text.trim() ? splitArgs(text) : null);

// ---- calls ----

export const loadEditForm = (id: string) => api.get<EditForm>(`/containers/${encodeURIComponent(id)}/edit`);
export const loadLayerChanges = (id: string) => api.get<LayerChanges>(`/containers/${encodeURIComponent(id)}/changes`);
export const loadSharers = (id: string) => api.get<{ sharers: Sharer[] }>(`/containers/${encodeURIComponent(id)}/sharers`).then((r) => r.sharers);
export const renameContainer = (id: string, name: string) => api.post<{ name: string }>(`/containers/${encodeURIComponent(id)}/rename`, { name });

/** Why a container can't be edited or renamed here (as the backend's `refusal`), or null. */
export function editUnavailable(c: { swarmServiceId: string | null; isSystem: boolean; isExtension: boolean }): string | null {
  if (c.swarmServiceId) return "Swarm manages this container; change its service instead";
  if (c.isSystem || c.isExtension) return "Not for system or extension containers";
  return null;
}
