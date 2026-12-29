/**
 * `docker push` with the user's own registry logins: on the local engine through the host's docker CLI
 * on this computer (host.dockerCli, like local Compose), on an SSH engine on the server itself through a
 * backend job (POST /images/push), so the server's logins apply. Never through the engine's API:
 * Pierside has no credentials and keeps none.
 */
import { api } from "./ddclient";
import { pollJob, runDockerCli, type OutputLine, type Run } from "./cli";
import { host } from "../host";

export { CANCELLED, LOST } from "./cli";

/** Whether this window can push on an engine of this type (the separate window has no docker CLI). */
export const canPush = (engine: "local" | "ssh" | undefined) => engine === "ssh" || !!host.dockerCli;

export function pushImage(engine: "local" | "ssh", ref: string, onLine: (l: OutputLine) => void): Run {
  if (engine === "ssh") return pollJob(() => api.post<{ id: string }>("/images/push", { ref }), "/images/push", "push:", onLine);
  return runDockerCli(["push", ref], onLine);
}

export function tagImage(ref: string, target: string): Promise<{ ok: boolean; ref: string }> {
  return api.post(`/images/${encodeURIComponent(ref)}/tag`, { target });
}
