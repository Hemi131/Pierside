/**
 * Whether the Run / Edit form can be sent (the backend's `check_wanted` has the same rules).
 * Only types are imported, so dev/tests/test_settings_rules.mjs can load it alone.
 */
import type { ContainerSettings, PortEntry, VolumeEntry } from "./containerEdit";

export const NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]+$/;
export const NAME_RULE = "Letters, digits, _ . - (at least 2, starting with a letter or digit)";

/** Empty, a number, or a range Docker takes a free one of (`-p 8000-8010:80`). */
function hostPortOk(host: string): boolean {
  const m = /^(\d{1,5})(?:-(\d{1,5}))?$/.exec(host);
  if (!m) return !host;
  return m[2] === undefined ? Number(m[1]) <= 65535 : Number(m[1]) > 0 && Number(m[1]) < Number(m[2]) && Number(m[2]) <= 65535;
}

/** A row that says something but not where it goes. Left out silently, the container would run without it. */
function halfRow(v: ContainerSettings): string | null {
  // `ref`: a mount the container has. Its path cleared isn't "remove it": the row's button does that.
  const vol = v.volumes.find((x) => !x.target.trim() && (x.source.trim() || x.ref));
  if (vol) return `Give the container path for ${vol.source.trim() || "the volume"}, or remove its row`;
  const port = v.ports.find((p) => !String(p.container).trim() && String(p.host ?? "").trim());
  if (port) return `Give the container port for host port ${String(port.host).trim()}, or remove its row`;
  const env = v.env.find((e) => !e.key.trim() && e.value);
  if (env) return "A variable has a value but no name: name it or remove its row";
  const label = v.labels.find((l) => !l.key.trim() && l.value);
  if (label) return "A label has a value but no name: name it or remove its row";
  return null;
}

/** Whether the form can be sent: names, ports and sizes readable, no half-filled row. */
export function settingsProblem(v: ContainerSettings, mode: "run" | "edit"): string | null {
  if (mode === "edit" && !v.name.trim()) return "A container needs a name";
  if (v.name.trim() && !NAME_RE.test(v.name.trim())) return NAME_RULE;
  if (Number.isNaN(v.memory)) return "The memory limit isn't a size";
  if (v.memory > 0 && v.memory < 6 * 1024 ** 2) return "The memory limit must be at least 6m";
  if (Number.isNaN(v.cpus) || v.cpus < 0) return "CPUs must be a number";
  if (v.ports.some((p) => p.container.trim() && !/^\d+(\/(tcp|udp|sctp))?$/.test(p.container.trim()))) return "A container port is a number, e.g. 80 or 53/udp";
  if (v.ports.some((p) => p.container.trim() && !hostPortOk(p.host.trim()))) return "A host port is a number up to 65535, or a range like 8000-8010";
  if (v.volumes.some((x) => x.target.trim() && !x.target.trim().startsWith("/"))) return "A container path starts with /";
  if (v.volumes.some((x) => x.target.trim() && !x.source.trim() && x.kind !== "anonymous" && x.kind !== "tmpfs" && !(mode === "run" && x.fixed))) return "A volume needs a host path or volume name";
  if (v.entrypoint?.length === 0 && !v.cmd) return "Without an entrypoint the container needs a command";
  if (v.env.some((e) => e.key.includes("="))) return "A variable name can't contain =";
  if (v.networks.some((n) => !n.name.trim())) return "Choose a network or remove the empty row";
  return halfRow(v);
}

const portOf = (p: string) => (p.includes("/") ? p.trim() : `${p.trim()}/tcp`);

/** Run: the image's own ports and volumes, before the rows typed while they were being read. */
export function withDefaults(v: ContainerSettings, d: { exposedPorts: string[]; volumes: string[] }): ContainerSettings {
  const ports: PortEntry[] = d.exposedPorts.filter((c) => !v.ports.some((p) => p.container.trim() && portOf(p.container) === portOf(c))).map((c) => ({ host: "", container: c, fixed: true }));
  const volumes: VolumeEntry[] = d.volumes.filter((t) => !v.volumes.some((x) => x.target.trim() === t)).map((t) => ({ source: "", target: t, readOnly: false, fixed: true }));
  return { ...v, ports: [...ports, ...v.ports], volumes: [...volumes, ...v.volumes] };
}
