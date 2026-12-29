/**
 * Running the docker CLI where the user's own setup is: on this computer through the host's docker CLI
 * (host.dockerCli: its contexts, files and registry logins), or on an SSH engine's server as a backend
 * job the UI polls (backend services/remotecli.py). Used by Compose (api/compose.ts) and image push
 * (api/push.ts).
 */
import { api, ApiError } from "./ddclient";
import { markJobSeen } from "./notifications";
import { host, type CliRun } from "../host";

export interface OutputLine {
  s: "stdout" | "stderr";
  m: string;
  t?: number; // when the line came, ms (a job on the server stamps its lines; else the time it arrives here)
}

/** Exit code reported for a command stopped with cancel() (never mistaken for success). */
export const CANCELLED = -2;

/** The connection to the server was lost while the command ran: how it ended isn't known (the output says so). */
export const LOST = -3;

export interface Run {
  done: Promise<number>; // exit code, CANCELLED or LOST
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
      // 0 = it had finished before the cancel reached it; a killed one reports another code, or none (-1).
      onClose: (code) => resolve(cancelled && code !== 0 ? CANCELLED : code),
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

/** How long a job's polls may fail before its dialog gives up on it. */
const LOST_CONTACT_MS = 60_000;

/**
 * A backend job on the SSH engine's server: `start` creates it and returns its id; `base` + `/<id>`
 * answers GET ?since= and DELETE. `seenRef` (e.g. `compose:`) marks its notification read at the end;
 * null leaves that to the caller (a build nobody may be watching).
 */
export function pollJob(start: () => Promise<{ id: string }>, base: string, seenRef: string | null, onLine: (l: OutputLine) => void, onId?: (id: string) => void): Run {
  let jobId: string | null = null;
  let stopped = false;
  let told = false; // the backend has the cancel
  const sendCancel = async (id: string) => {
    try {
      await api.del(`${base}/${id}`);
      told = true;
    } catch {
      /* asked again with the next poll */
    }
  };
  const done = (async () => {
    const { id } = await start();
    jobId = id;
    onId?.(id);
    // Cancel pressed before the job had an id: cancel it now that it has one.
    if (stopped) await sendCancel(id);
    let since = 0;
    let failingSince = 0;
    for (;;) {
      let r: { state: string; code: number | null; lines: OutputLine[]; next: number };
      try {
        r = await api.get<typeof r>(`${base}/${id}?since=${since}`);
        failingSince = 0;
      } catch (e) {
        // A poll that fails says nothing about the job. Only 404 does: the backend no longer knows it.
        if (e instanceof ApiError && e.status === 404) throw new Error("Pierside lost track of this job (its backend restarted?). It may still be running on the server.");
        failingSince ||= Date.now();
        if (Date.now() - failingSince > LOST_CONTACT_MS) throw new Error(`No contact with this job for a while (${(e as Error).message}). It may still be running on the server; check there before you start it again.`);
        await new Promise((res) => setTimeout(res, 2000));
        continue;
      }
      r.lines.forEach(onLine);
      since = r.next;
      if (r.state !== "running") {
        if (seenRef !== null) markJobSeen(`${seenRef}${id}`); // watched to its end: the notification center's entry is read
        if (r.state === "lost") return LOST;
        const code = r.state === "cancelled" ? CANCELLED : (r.code ?? -1);
        return stopped && code !== 0 ? CANCELLED : code; // 0 = it had finished before the cancel arrived
      }
      if (stopped && !told) await sendCancel(id);
      await new Promise((res) => setTimeout(res, stopped ? 200 : 500));
    }
  })();
  return {
    done,
    cancel: () => {
      stopped = true;
      if (jobId) void sendCancel(jobId);
    },
  };
}
