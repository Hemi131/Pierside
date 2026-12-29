/**
 * Running the real `docker compose` for a project Pierside remembers.
 *   - local engine: on the user's machine through the host's docker CLI (host.dockerCli),
 *     in the project folder, because that's where the compose files are;
 *   - SSH engine: on the server, through a backend job (routers/compose.py) the UI polls.
 * Every command runs detached (`up -d`): the output is shown while it runs, the logs afterwards.
 */
import { api } from "./ddclient";
import { CANCELLED, LOST, pollJob, runDockerCli, type OutputLine, type Run } from "./cli";
import { host } from "../host";
import { hostInfo } from "../hooks/useHostInfo";
import { commandFor, resolveIn, type Shell, splitArgs } from "./cliArgs";
import { type ComposeLocation, type DownOptions, downArgs, envFilesOf, projectArgs, pullSteps, pullText, type UpOptions, upArgs } from "./composeArgs";
import { explainComposeError, keptVolumes } from "./composeErrors";

export interface ComposeOptions {
  up?: UpOptions;
  down?: DownOptions;
}

export interface ComposeProject extends ComposeLocation {
  name: string;
  options: ComposeOptions;
  lastSeen: number | null;
  containers: number;
  running: number;
  services: string[];
  /** Pierside has its location neither from Compose nor from the user (or it is on another computer): it is
   * shown, and nothing reads it, until the user confirms it (ComposeDialog). */
  needsConfirm?: boolean;
  /** Some of its files are on another computer (a web or git address, a network share). */
  remote?: boolean;
  /** Its location is known to be the user's; only the remembered options are in question. */
  optionsOnly?: boolean;
  confirm?: { items: { label: string; value: string }[]; hidden: boolean } | null;
}
export interface ComposeProjects {
  engine: { id: string; type: "local" | "ssh" };
  projects: ComposeProject[];
  /** Whether projects stay listed (Down) after their containers are gone; global, default true. */
  keepRemoved?: boolean;
}

export { CANCELLED, LOST, type OutputLine, type Run };
export { resolveIn, splitArgs };
export { downArgs, envFilesOf, projectArgs, pullSteps, pullText, upArgs, type DownOptions, type UpOptions };
export { explainComposeError, keptVolumes };

/** For display and copying: `docker compose …` with arguments quoted where needed. */
export function commandLine(args: string[], shell: Shell = "sh"): string {
  return commandFor(shell, ["compose", ...args]);
}

/** Local engine: only where the host runs the user's docker CLI (not in the separate window). */
export const canRunLocal = () => !!host.dockerCli;

export function runCompose(engine: "local" | "ssh", args: string[], cwd: string, onLine: (l: OutputLine) => void): Run {
  if (engine === "ssh") return pollJob(() => api.post<{ id: string }>("/compose/run", { args, cwd }), "/compose/run", "compose:", onLine);
  if (!canRunLocal()) {
    return { done: Promise.reject(new Error(`Running docker compose on the local engine works inside ${hostInfo().hostName} only`)), cancel: () => undefined };
  }
  // No working directory locally: compose resolves paths relative to the compose file, and a folder
  // that no longer exists would make the process fail to start with a misleading "docker not found".
  void cwd;
  return runDockerCli(["compose", ...args], onLine);
}

/** Several commands in turn, the next only after one that went well: one run for the dialog. */
export function runComposeSteps(engine: "local" | "ssh", steps: string[][], cwd: string, onLine: (l: OutputLine) => void): Run {
  let now: Run | null = null;
  let stopped = false;
  const done = (async () => {
    for (const args of steps) {
      if (stopped) return CANCELLED;
      now = runCompose(engine, args, cwd, onLine);
      const code = await now.done;
      if (code !== 0) return code;
    }
    return 0;
  })();
  return {
    done,
    cancel: () => {
      stopped = true;
      now?.cancel();
    },
  };
}

/** Run to completion and collect stdout (e.g. `config --services`). Rejects with stderr on failure. */
export async function composeOutput(engine: "local" | "ssh", args: string[], cwd: string): Promise<string[]> {
  const out: string[] = [];
  const err: string[] = [];
  const code = await runCompose(engine, args, cwd, (l) => (l.s === "stdout" ? out : err).push(l.m)).done;
  if (code !== 0) throw new Error(err.join("\n").trim() || `docker compose exited with code ${code}`);
  return out;
}

export function saveOptions(name: string, options: ComposeOptions) {
  return api.put(`/compose/projects/${encodeURIComponent(name)}`, { options });
}

/** The user says the location and options they were shown are theirs. Fails (409) when they are others by now. */
export async function confirmProject(p: ComposeProject): Promise<ComposeProject> {
  const { configFiles, workingDir, envFiles, options } = p;
  return { ...p, ...(await api.post<Partial<ComposeProject>>(`/compose/projects/${encodeURIComponent(p.name)}/confirm`, { configFiles, workingDir, envFiles, options })) };
}

export function setKeepRemoved(keepRemoved: boolean) {
  return api.put("/compose/settings", { keepRemoved });
}

/** Local runs need paths of this computer: a project started from WSL/Linux records /home/... paths. */
export function localPathProblem(p: ComposeProject): string | null {
  // The app on Docker Engine in WSL runs the distro's own docker: Linux paths are where it looks.
  const windows = host.platform === "win32" && !host.dockerInWsl?.();
  if (windows && p.configFiles.some((f) => f.startsWith("/"))) {
    return `This project was started from WSL or Linux (${p.configFiles[0]}), so Windows can't open its files. Run docker compose from that environment, or open the compose file through its Windows path (e.g. \\\\wsl$\\Ubuntu\\home\\...).`;
  }
  return null;
}
