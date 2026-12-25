/** Settings export / import (backend routers/settingsxfer.py): one JSON file, saved and read by the UI. */
import { api } from "./ddclient";

export type SectionId = "sshEngines" | "aiAccess" | "commands" | "compose" | "alerts" | "scanner" | "general" | "serverAccess" | "forwards" | "viewPrefs";

export interface SectionCount {
  id: SectionId;
  label: string;
  default: boolean;
  /** null: the UI's own (view preferences). */
  count: number | null;
}

export interface Conflict {
  key: string;
  label: string;
  detail: string;
  /** AI access: what the file's connection may do that the one here may not. */
  gains?: string;
}

/** One thing a section brings, as text to read. */
export interface PreviewItem {
  label: string;
  lines: string[];
  /** A command as it is typed. */
  text?: string;
  warnings?: string[];
}

export interface SectionPreview {
  id: SectionId;
  label: string;
  default: boolean;
  count: number;
  conflicts: Conflict[];
  notes: string[];
  items: PreviewItem[];
}

export interface EngineMapping {
  id: string;
  to: string | null;
  how: "local" | "existing" | "new" | "skipped";
  name: string;
  toName: string | null;
  /** user@host:port and the host key's fingerprint, of an engine the import adds. */
  address: string;
  fingerprint: string;
  /** Nothing in the file proves that address: the user has to check it. */
  check: boolean;
}

export interface Preview {
  exportedAt?: string;
  pierside?: string;
  source: { host?: string; localEngine?: string; localEngineName?: string };
  secrets: "none" | "locked" | "unlocked";
  /** The readable part isn't as it was exported. */
  changed: boolean;
  /** Some of its texts had characters that can't be seen; they are written out. */
  hidden: boolean;
  /** Importing the SSH engines needs `addressesChecked`. */
  checkAddresses: boolean;
  engines: EngineMapping[];
  sections: SectionPreview[];
  notes: string[];
}

export interface SectionResult {
  id: SectionId;
  label: string;
  added: number;
  replaced: number;
  skipped: number;
  failed: string[];
}

export interface ImportResult {
  sections: SectionResult[];
  summary: string;
  viewPrefs: Record<string, unknown> | null;
}

export type SettingsFile = Record<string, unknown> & { format: string; secrets?: unknown };

/** What the section is, for the dialogs. */
export const SECTION_HELP: Record<SectionId, string> = {
  sshEngines: "Address, user, host key and colour of each remote engine.",
  aiAccess: "AI access connections with their permissions. Tokens and trust periods stay behind.",
  commands: "Your labelled commands for the terminal.",
  compose: "Where Compose projects' files are and the options you last used.",
  alerts: "Which engines are watched, server alerts and image update alerts.",
  scanner: "Your own registries for the vulnerability scanner.",
  general: "Checking for new versions and newer images, and using your docker logins.",
  serverAccess: "Your permission to use Docker on a server where SSH is denied, and the root terminal.",
  forwards: "Port forwards on this computer. Their containers must exist where you import them.",
  viewPrefs: "Columns, filters, sorting, appearance and other choices made in this view.",
};

export const getSections = () => api.get<{ sections: SectionCount[]; fresh: boolean }>("/settings-transfer/sections");

export const exportSettings = (sections: SectionId[], password: string | null, viewPrefs: Record<string, unknown> | null) =>
  api.post<SettingsFile>("/settings-transfer/export", { sections, password, viewPrefs });

export const previewSettings = (file: SettingsFile, password: string | null, sections: SectionId[] | null) =>
  api.post<Preview>("/settings-transfer/preview", { file, password, sections });

export const importSettings = (file: SettingsFile, password: string | null, sections: SectionId[], replace: string[], addressesChecked: boolean) =>
  api.post<ImportResult>("/settings-transfer/import", { file, password, sections, replace, addressesChecked });

export function fileName(): string {
  const d = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `pierside-settings-${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}.json`;
}

/** Read a chosen file; a message for the user when it isn't JSON at all (the backend judges the rest). */
export async function readSettingsFile(file: File): Promise<SettingsFile> {
  if (file.size > 50 * 1024 * 1024) throw new Error("This file is far too large to be a Pierside settings file.");
  let parsed: unknown;
  try {
    parsed = JSON.parse(await file.text());
  } catch {
    throw new Error("This isn't a Pierside settings file (it isn't JSON).");
  }
  if (!parsed || typeof parsed !== "object" || (parsed as { format?: unknown }).format !== "pierside-settings") {
    throw new Error("This isn't a Pierside settings file.");
  }
  return parsed as SettingsFile;
}

const HOSTS: Record<string, string> = {
  app: "Pierside's app",
  "rancher-extension": "the Rancher Desktop extension",
  "docker-desktop-extension": "the Docker Desktop extension",
};

export function sourceText(p: Preview): string {
  const where = HOSTS[p.source.host ?? ""];
  const parts = [`Exported from Pierside${p.pierside ? ` ${p.pierside}` : ""}${where ? ` (${where}` : ""}${where && p.source.localEngineName ? `, ${p.source.localEngineName})` : where ? ")" : ""}`];
  if (p.exportedAt) {
    const d = new Date(p.exportedAt);
    if (!isNaN(d.getTime())) parts.push(`on ${d.toLocaleString()}`);
  }
  return parts.join(" ") + ".";
}
