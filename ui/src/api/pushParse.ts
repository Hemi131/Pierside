/**
 * Reading `docker push`'s output (no imports: dev/tests/test_push_parse.mjs loads this file alone).
 *
 * Without a terminal the docker CLI prints one `<12 hex>: <status>` line per layer change and no byte
 * counts ("Preparing", "Waiting", "Pushed", "Layer already exists", "Mounted from …"), then
 * `<tag>: digest: sha256:… size: N`. Progress is therefore counted in layers, as the app's start screen
 * does for pulls (app/src-tauri/src/backend.rs PullProgress). With the containerd image store (Rancher's
 * moby 29.9, recorded) a layer may appear only once it is done ("Pushed" with no "Preparing" before), and
 * "Unavailable" while the registry can't be reached; the count is then of what was seen so far.
 */

/** Where an image reference is pushed to, as Docker reads it (like the backend's services/registry.py parse_ref). */
export function refRegistry(ref: string): { registry: string; repo: string; hub: boolean; official: boolean } {
  const noDigest = ref.split("@")[0];
  const [first, ...rest] = noDigest.split("/");
  const isHost = rest.length > 0 && (/[.:]/.test(first) || first === "localhost" || first.toLowerCase() !== first);
  let registry = isHost ? first : "docker.io";
  if (registry === "index.docker.io") registry = "docker.io";
  let path = isHost ? rest.join("/") : noDigest;
  const colon = path.lastIndexOf(":");
  if (colon >= 0) path = path.slice(0, colon);
  const hub = registry === "docker.io";
  const official = hub && (!path.includes("/") || path.startsWith("library/"));
  if (hub && !path.includes("/")) path = `library/${path}`;
  return { registry, repo: path, hub, official };
}

/** `docker login` for the registry of `ref` (Docker Hub needs no argument). */
export function loginCommand(ref: string): string {
  const { registry, hub } = refRegistry(ref);
  return hub ? "docker login" : `docker login ${registry}`;
}

/** `name:tag` → the same name under a Docker Hub account: `user/name:tag`. */
export function hubName(ref: string, account: string): string {
  const last = ref.split("@")[0].split("/").pop() ?? ref;
  return `${account.trim()}/${last}`;
}

const PENDING = new Set(["Preparing", "Waiting", "Pushing", "Unavailable"]);
const DONE = new Set(["Pushed", "Layer already exists"]);

export class PushProgress {
  /** id → pushed */
  private layers = new Map<string, boolean>();
  digest: string | null = null;

  feed(line: string): void {
    const t = line.trim();
    const d = /: digest: (sha256:[0-9a-f]{64})\b/.exec(t);
    if (d) {
      this.digest = d[1];
      return;
    }
    const m = /^([0-9a-f]{12}): (.+)$/.exec(t);
    if (!m) return;
    const [, id, status] = m;
    const done = DONE.has(status) || status.startsWith("Mounted from ");
    if (!done && !PENDING.has(status) && !status.startsWith("Retrying in ")) return;
    this.layers.set(id, (this.layers.get(id) ?? false) || done);
  }

  get total(): number {
    return this.layers.size;
  }

  get pushed(): number {
    return [...this.layers.values()].filter(Boolean).length;
  }

  summary(): string | null {
    if (this.digest) return "Pushed";
    if (!this.total) return null;
    return this.pushed < this.total ? `${this.pushed} of ${this.total} layers pushed` : "Finishing";
  }
}

export interface PushProblem {
  text: string;
  /** A command the user can run to fix it (copied from the dialog). */
  command?: string;
  /** Pushing to Docker Hub needs the account in the name: offer to tag it so. */
  needsAccount?: boolean;
}

/** A plain-language explanation of a failed push, from its output; `where` names the machine ("this computer" / the server). */
export function explainPushError(output: string[], ref: string, where: string): PushProblem | null {
  const text = output.join("\n");
  const { registry, hub, official } = refRegistry(ref);
  if (/(^|\s)docker: (command )?not found|docker: No such file or directory|'docker' is not recognized/i.test(text)) {
    return { text: `The docker CLI isn't available on ${where}.` };
  }
  if (/An image does not exist locally with the tag|tag does not exist|No such image/i.test(text)) {
    return { text: `The engine has no image named ${ref} any more. Tag the image again, then push.` };
  }
  if (official && /denied|unauthorized|authentication required|insufficient_scope/i.test(text)) {
    return {
      text: `${ref} is a name of Docker Hub's official images, which only Docker can push to. Docker Hub needs your account in the name (account/name:tag): tag the image with it, then push that.`,
      needsAccount: true,
    };
  }
  if (/denied|unauthorized|authentication required|no basic auth credentials|insufficient_scope/i.test(text)) {
    const login = loginCommand(ref);
    return {
      text: `${hub ? "Docker Hub" : registry} refused the push: not logged in on ${where}, or that account may not push to this repository. Run \`${login}\` on ${where}, then push again.`,
      command: login,
    };
  }
  if (/server gave HTTP response to HTTPS client/i.test(text)) {
    return { text: `${registry} speaks plain HTTP. The engine has to allow it as an insecure registry (daemon.json "insecure-registries") before it can push there.` };
  }
  if (/x509:|certificate signed by unknown authority|tls: failed to verify/i.test(text)) {
    return { text: `The engine doesn't trust ${registry}'s certificate. Add its CA to the engine (certs.d), or allow it as an insecure registry.` };
  }
  if (/no such host|connection refused|i\/o timeout|dial tcp|network is unreachable|TLS handshake timeout/i.test(text)) {
    return { text: `The engine couldn't reach ${registry}.` };
  }
  if (/Cannot connect to the Docker daemon|error during connect/i.test(text)) {
    return { text: `The Docker engine on ${where} isn't reachable.` };
  }
  return null;
}
