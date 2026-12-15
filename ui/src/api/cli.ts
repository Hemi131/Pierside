/**
 * Running the docker CLI where the user's own setup is: on this computer through the host's docker CLI
 * (host.dockerCli: its contexts, files and registry logins), or on an SSH engine's server as a backend
 * job the UI polls (backend services/remotecli.py). Used by Compose (api/compose.ts) and image push
 * (api/push.ts).
 */
import { api } from "./ddclient";
import { markJobSeen } from "./notifications";
import { host, type CliRun } from "../host";

export interface OutputLine {
  s: "stdout" | "stderr";
  m: string;
  t?: number; // when the line came, ms (a job on the server stamps its lines; else the time it arrives here)
}

/** Exit code reported for a command stopped with cancel() (never mistaken for success). */
export const CANCELLED = -2;

export interface Run {
  done: Promise<number>; // exit code, or CANCELLED
  cancel: () => void;
}

/** `docker <args>` on this computer; only where the host runs the user's docker CLI (not in the separate window). */
export function runDockerCli(args: string[], onLine: (l: OutputLine) => void, cwd = ""): Run {
  let proc: CliRun | null = null;
  let cancelled = false;
  const done = new Promise<number>((resolve) => {
    proc = host.dockerCli!(args, {
      ...(cwd ? { cwd } : {}),
      onLine,
      // A killed process may report no code (or 0): it did not succeed.
      onClose: (code) => resolve(cancelled ? CANCELLED : code),
    });
  });
  return {
    done,
    cancel: () => {
      cancelled = true;
      proc?.close();
    },
  };
}

/**
 * A backend job on the SSH engine's server: `start` creates it and returns its id; `base` + `/<id>`
 * answers GET ?since= and DELETE. `seenRef` (e.g. `compose:`) marks its notification read at the end;
 * null leaves that to the caller (a build nobody may be watching).
 */
export function pollJob(start: () => Promise<{ id: string }>, base: string, seenRef: string | null, onLine: (l: OutputLine) => void, onId?: (id: string) => void): Run {
  let jobId: string | null = null;
  let stopped = false;
  const done = (async () => {
    const { id } = await start();
    jobId = id;
    onId?.(id);
    // Cancel pressed before the job had an id: cancel it now that it has one.
    if (stopped) void api.del(`${base}/${id}`);
    let since = 0;
    for (;;) {
      const r = await api.get<{ state: string; code: number | null; lines: OutputLine[]; next: number }>(`${base}/${id}?since=${since}`);
      r.lines.forEach(onLine);
      since = r.next;
      if (r.state !== "running") {
        if (seenRef !== null) markJobSeen(`${seenRef}${id}`); // watched to its end: the notification center's entry is read
        return r.state === "cancelled" || stopped ? CANCELLED : (r.code ?? -1);
      }
      await new Promise((res) => setTimeout(res, stopped ? 200 : 500));
    }
  })();
  return {
    done,
    cancel: () => {
      stopped = true;
      if (jobId) void api.del(`${base}/${jobId}`);
    },
  };
}
