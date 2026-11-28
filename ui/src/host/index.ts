import { browserHost } from "./browser";
import { detectRancher, rancherHost } from "./rancher";
import { detectTauri, tauriHost } from "./tauri";
import type { Host } from "./types";

export type { CliLine, CliRun, Host, HostKind, Severity } from "./types";

/** The program around the UI, chosen once at start-up: Pierside's app, an extension host (Rancher Desktop or Docker Desktop), or a plain browser. */
export const host: Host = detectTauri() ? tauriHost() : detectRancher() ? rancherHost() : browserHost();
