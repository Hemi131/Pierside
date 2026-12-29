/**
 * Reading what `docker buildx build|bake --progress=plain` and `docker buildx history` print (Builds view).
 * No imports, so dev/tests/test_build_parse.mjs can load it alone. The shapes were recorded from buildx
 * 0.38 against Rancher Desktop's moby 29.9 (BuildKit 0.34, the `docker` driver):
 *
 *   #5 [base 2/2] RUN echo hello > /hello      a step's first line names it
 *   #5 0.512 hello                             its output, with seconds since it started
 *   #5 DONE 1.4s | #5 CACHED | #5 ERROR: …     how it ended (CANCELED when stopped)
 *   #7 naming to docker.io/library/app:1 done
 *   View build details: docker-desktop://dashboard/build/<builder>/<node>/<ref>
 *   View build details:                        (bake: then one "  <target>: docker-desktop://…" line each)
 *
 * The legacy builder (no buildx) prints "Step 2/5 : RUN …" and "Successfully tagged app:1".
 */

export type StepState = "running" | "done" | "cached" | "error" | "canceled";

export interface BuildStep {
  n: number;
  name: string;
  state: StepState;
  /** Seconds, from its DONE line. */
  seconds: number | null;
}

export interface BuildRef {
  builder: string;
  ref: string;
  /** The bake target it belongs to (bake only). */
  target: string | null;
}

const STEP = /^#(\d+) (.*)$/;
const DONE = /^DONE (\d+(?:\.\d+)?)s$/;
const NAMING = /^#\d+ naming to (\S+?)(?: [\d.]+s)?(?: done)?$/;
const TAGGED = /^Successfully tagged (\S+)$/;
const LEGACY_STEP = /^Step (\d+)\/(\d+) : (.*)$/;
const REF = /docker-desktop:\/\/dashboard\/build\/([^/\s]+)\/([^/\s]+)\/([a-z0-9]+)\s*$/;
const BAKE_TARGET = /^\s+([^\s:]+):\s+docker-desktop:\/\//;

/** Steps, images, refs and errors of one build's output, fed line by line while it runs. */
export class BuildProgress {
  steps = new Map<number, BuildStep>();
  images: string[] = [];
  refs: BuildRef[] = [];
  /** "ERROR: …" lines outside a step: what the build failed with. */
  errors: string[] = [];
  /** The legacy builder's "Step i/n". */
  legacy: { step: number; of: number } | null = null;

  feed(line: string): void {
    const m = STEP.exec(line);
    if (m) {
      const n = Number(m[1]);
      const rest = m[2];
      const step = this.steps.get(n);
      if (!step) {
        if (n > 0) this.steps.set(n, { n, name: rest, state: "running", seconds: null });
      } else if (rest === "CACHED") step.state = "cached";
      else if (rest === "CANCELED") step.state = "canceled";
      else if (rest.startsWith("ERROR")) step.state = "error";
      else {
        const d = DONE.exec(rest);
        if (d) {
          step.state = "done";
          step.seconds = Number(d[1]);
        }
      }
      const name = NAMING.exec(line);
      if (name && !this.images.includes(name[1])) this.images.push(name[1]);
      return;
    }
    const tagged = TAGGED.exec(line);
    if (tagged && !this.images.includes(tagged[1])) this.images.push(tagged[1]);
    const legacy = LEGACY_STEP.exec(line);
    if (legacy) this.legacy = { step: Number(legacy[1]), of: Number(legacy[2]) };
    const ref = REF.exec(line);
    if (ref) {
      const t = BAKE_TARGET.exec(line);
      const r = { builder: ref[1], ref: ref[3], target: t ? t[1] : null };
      if (!this.refs.some((x) => x.ref === r.ref)) this.refs.push(r);
    }
    if (/^ERROR[:\s]/.test(line)) this.errors.push(line.replace(/^ERROR:?\s*/, ""));
  }

  list(): BuildStep[] {
    return [...this.steps.values()].sort((a, b) => a.n - b.n);
  }

  /** Counts for a progress bar: steps seen, finished (done or cached), cached. */
  counts(): { total: number; finished: number; cached: number } {
    if (this.legacy) return { total: this.legacy.of, finished: Math.max(this.legacy.step - 1, 0), cached: 0 };
    let finished = 0;
    let cached = 0;
    for (const s of this.steps.values()) {
      if (s.state === "done" || s.state === "cached") finished++;
      if (s.state === "cached") cached++;
    }
    return { total: this.steps.size, finished, cached };
  }

  /** The step running now, for a one-line status. */
  current(): string | null {
    const running = this.list().filter((s) => s.state === "running");
    return running.length ? running[running.length - 1].name : null;
  }

  /** The step that failed, with its own output lines from `lines`. */
  failedStep(lines: string[]): { step: BuildStep; output: string[] } | null {
    const step = this.list().find((s) => s.state === "error");
    if (!step) return null;
    const prefix = `#${step.n} `;
    return { step, output: lines.filter((l) => l.startsWith(prefix)).map((l) => l.slice(prefix.length)).slice(1) };
  }
}

export function parseBuild(lines: string[]): BuildProgress {
  const p = new BuildProgress();
  lines.forEach((l) => p.feed(l));
  return p;
}

/** "docker.io/library/app:1" -> "app:1", "docker.io/me/app:1" -> "me/app:1". */
export function shortImage(name: string): string {
  return name.replace(/^docker\.io\/library\//, "").replace(/^docker\.io\//, "");
}

// ---- docker buildx history ----------------------------------------------------------------------------

/** `lost`: a build on a server whose connection was lost (never BuildKit's own). */
export type RecordStatus = "running" | "completed" | "failed" | "canceled" | "lost";

export interface HistoryRecord {
  /** The record's own id (the last part of BuildKit's builder/node/ref). */
  ref: string;
  builder: string;
  name: string;
  status: RecordStatus;
  createdAt: number; // ms
  completedAt: number | null;
  total: number;
  completed: number;
  cached: number;
}

function status(s: string | undefined): RecordStatus {
  const v = (s ?? "").toLowerCase();
  if (v === "completed") return "completed";
  if (v === "running") return "running";
  if (v === "canceled" || v === "cancelled") return "canceled";
  return "failed";
}

/** `docker buildx history ls --format json`: one JSON object per line. */
export function parseHistoryList(lines: string[]): HistoryRecord[] {
  const out: HistoryRecord[] = [];
  for (const line of lines) {
    const t = line.trim();
    if (!t.startsWith("{")) continue;
    try {
      const o = JSON.parse(t) as Record<string, unknown>;
      const full = String(o.ref ?? "");
      const parts = full.split("/");
      const created = Date.parse(String(o.created_at ?? ""));
      const completed = o.completed_at ? Date.parse(String(o.completed_at)) : NaN;
      out.push({
        ref: parts[parts.length - 1],
        builder: parts.length === 3 ? parts[0] : "",
        name: String(o.name ?? ""),
        status: status(o.status as string),
        createdAt: Number.isNaN(created) ? 0 : created,
        completedAt: Number.isNaN(completed) ? null : completed,
        total: Number(o.total_steps ?? 0),
        completed: Number(o.completed_steps ?? 0),
        cached: Number(o.cached_steps ?? 0),
      });
    } catch {
      // not a record (a warning line)
    }
  }
  return out.filter((r) => r.ref);
}

/** What the Builds view shows of `docker buildx history inspect <ref> --format json`. */
export interface RecordDetails {
  name: string;
  context: string;
  dockerfile: string;
  target: string;
  status: RecordStatus;
  startedAt: number | null;
  durationMs: number | null;
  steps: { total: number; completed: number; cached: number };
  buildArgs: { name: string; value: string }[];
  platforms: string[];
  noCache: boolean;
  materials: string[];
  error: string | null;
}

export function parseInspect(text: string): RecordDetails | null {
  let o: Record<string, unknown>;
  try {
    o = JSON.parse(text) as Record<string, unknown>;
  } catch {
    return null;
  }
  const config = (o.Config ?? {}) as Record<string, unknown>;
  const pairs = (v: unknown) => (Array.isArray(v) ? (v as { Name?: string; Value?: string }[]).map((p) => ({ name: String(p.Name ?? ""), value: String(p.Value ?? "") })) : []);
  const started = Date.parse(String(o.StartedAt ?? ""));
  const err = o.Error as { Message?: string } | undefined;
  const target = String(o.Target ?? config.Target ?? "");
  return {
    name: String(o.Name ?? ""),
    context: String(o.Context ?? ""),
    dockerfile: String(o.Dockerfile ?? ""),
    target,
    status: status(o.Status as string),
    startedAt: Number.isNaN(started) ? null : started,
    durationMs: typeof o.Duration === "number" ? o.Duration / 1e6 : null,
    steps: { total: Number(o.NumTotalSteps ?? 0), completed: Number(o.NumCompletedSteps ?? 0), cached: Number(o.NumCachedSteps ?? 0) },
    buildArgs: pairs(o.BuildArgs),
    platforms: Array.isArray(o.Platform) ? (o.Platform as string[]) : [],
    noCache: config.NoCache === true || (Array.isArray(config.NoCache) && (config.NoCache as unknown[]).length > 0),
    materials: Array.isArray(o.Materials) ? (o.Materials as { URI?: string }[]).map((m) => String(m.URI ?? "")).filter(Boolean) : [],
    error: err?.Message ? String(err.Message) : null,
  };
}

/** `docker buildx build --call=targets,format=json`: the Dockerfile's stages, the default one marked. */
export function parseTargets(text: string): { name: string; isDefault: boolean; description: string }[] {
  try {
    const o = JSON.parse(text) as { targets?: { name?: string; default?: boolean; description?: string }[] };
    return (o.targets ?? []).filter((t) => t.name).map((t) => ({ name: String(t.name), isDefault: !!t.default, description: String(t.description ?? "") }));
  } catch {
    return [];
  }
}

/** `docker buildx bake --list=type=targets,format=json`: targets and groups (a group names its targets). */
export function parseBakeList(text: string): { name: string; group: boolean; description: string }[] {
  try {
    const o = JSON.parse(text) as { name?: string; group?: boolean; description?: string }[];
    return (Array.isArray(o) ? o : []).filter((t) => t.name).map((t) => ({ name: String(t.name), group: !!t.group, description: String(t.description ?? "") }));
  } catch {
    return [];
  }
}

/** `docker buildx bake --print`: the default group's targets (older buildx without --list). */
export function parseBakePrint(text: string): string[] {
  try {
    const o = JSON.parse(text) as { group?: Record<string, { targets?: string[] }>; target?: Record<string, unknown> };
    return Object.keys(o.target ?? {});
  } catch {
    return [];
  }
}

// ---- failures -----------------------------------------------------------------------------------------

/**
 * A plain-language explanation of a failed build from its output, or null. `where` names the machine the
 * CLI ran on ("this computer" / "the server …").
 */
export function explainBuildError(lines: string[], where: string): string | null {
  const text = lines.join("\n");
  if (/'buildx' is not a docker command|unknown command: docker buildx|docker: unknown command: buildx/i.test(text)) {
    return `Docker Buildx isn't installed on ${where}. Install the buildx plugin (e.g. the docker-buildx-plugin or docker-buildx package), then try again.`;
  }
  if (/unknown command "history"|unknown command: docker buildx history/i.test(text)) {
    return `The buildx on ${where} is too old to keep a build history. Update the buildx plugin.`;
  }
  if (/(^|\s)docker: (command )?not found|'docker' is not recognized|docker: No such file or directory/i.test(text)) {
    return `The docker CLI isn't available on ${where}.`;
  }
  if (/permission denied.*docker(\.sock)?|Got permission denied while trying to connect/i.test(text)) {
    return `The user can't access the Docker socket on ${where}. Add it to the docker group (or use rootless Docker).`;
  }
  if (/Cannot connect to the Docker daemon|error during connect|failed to connect to the docker API/i.test(text)) {
    return `The Docker engine on ${where} isn't reachable.`;
  }
  if (/failed to read dockerfile|open .*Dockerfile.*: (no such file|The system cannot find)/i.test(text)) {
    return `There is no Dockerfile where the build looked. Choose the Dockerfile, or check the folder.`;
  }
  if (/unable to prepare context|path .* not found|context .* not found|lstat .*: no such file or directory|The system cannot find the (file|path)/i.test(text)) {
    return `The folder to build isn't there on ${where}.`;
  }
  if (/couldn't find a bake definition|failed to find target|could not find any target matching/i.test(text)) {
    return `Bake didn't find that target, or no bake file (docker-bake.hcl, compose.yaml) in the folder.`;
  }
  if (/target stage ".*" could not be found/i.test(text)) {
    return `The Dockerfile has no stage with that target name.`;
  }
  if (/pull access denied|insufficient_scope|authorization failed|401 Unauthorized|unauthorized: /i.test(text)) {
    return `A base image couldn't be pulled: it doesn't exist, or its registry needs a login. Log in on ${where} with docker login <registry>, then build again.`;
  }
  if (/exec format error|no match for platform|failed to solve: .*platform/i.test(text)) {
    return `The build needs another CPU's platform, which the engine can't run without emulation (QEMU / binfmt).`;
  }
  if (/docker exporter does not currently support exporting manifest lists|multi-platform build is not supported for the docker driver/i.test(text)) {
    return `Building for several platforms at once needs the engine's containerd image store (or a docker-container builder). Build one platform at a time.`;
  }
  if (/no space left on device/i.test(text)) {
    return `The engine ran out of disk space. Clear the build cache or prune unused images, then try again.`;
  }
  return null;
}
