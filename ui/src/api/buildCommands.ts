/**
 * The Builds view's pure parts: build and bake command lines from a recipe, build names, and the list that
 * merges builds running in this window, Pierside's kept runs and BuildKit's records. Only import-free
 * modules are imported, so dev/tests/test_build_parse.mjs can load it; api/builds.ts re-exports it.
 */
import { commandFor, resolveIn, type Shell, splitArgs } from "./cliArgs";
import type { BuildProgress, BuildRef, HistoryRecord, RecordStatus } from "./buildParse";

export type EngineType = "local" | "ssh";
export type BuildKind = "build" | "bake";

/** What the user chose for a build: enough to run it again. */
export interface BuildRecipe {
  /** The build context (build); the folder bake runs in (bake). */
  folder: string;
  dockerfile?: string;
  target?: string;
  tags?: string[];
  buildArgs?: { name: string; value: string }[];
  platforms?: string[];
  noCache?: boolean;
  pull?: boolean;
  extra?: string;
  /** Bake: its files (none = buildx looks for docker-bake.hcl, compose.yaml … in the folder). */
  bakeFiles?: string[];
  /** Bake: targets or groups (none = the "default" group). */
  bakeTargets?: string[];
  /** Bake: --set overrides, e.g. "*.platform=linux/amd64". */
  set?: string[];
}

/** A recipe from the stored settings, which can come from an imported file: only what has the right shape. */
export function cleanRecipe(x: unknown): BuildRecipe {
  const r = (x && typeof x === "object" && !Array.isArray(x) ? x : {}) as Record<string, unknown>;
  const out: BuildRecipe = { folder: typeof r.folder === "string" ? r.folder : "" };
  for (const k of ["dockerfile", "target", "extra"] as const) if (typeof r[k] === "string") out[k] = r[k] as string;
  for (const k of ["noCache", "pull"] as const) if (typeof r[k] === "boolean") out[k] = r[k] as boolean;
  for (const k of ["tags", "platforms", "bakeFiles", "bakeTargets", "set"] as const) {
    const v = r[k];
    if (Array.isArray(v)) out[k] = v.filter((s): s is string => typeof s === "string");
  }
  if (Array.isArray(r.buildArgs)) out.buildArgs = r.buildArgs.filter((a) => a && typeof a.name === "string" && typeof a.value === "string");
  return out;
}

/** A run Pierside kept (backend services/builds.py). */
export interface StoredRun {
  id: string;
  kind: BuildKind;
  name: string;
  recipe: BuildRecipe;
  where: EngineType;
  startedAt: number; // s
  duration: number; // s
  code: number;
  state: "done" | "cancelled" | "lost";
  refs: BuildRef[];
  images: string[];
  lines: number;
}

/** What a command needs to know about the engine's docker CLI (api/builds.ts BuildFacts). */
export interface CommandFacts {
  /** buildx's version, null when it isn't installed. */
  buildx: string | null;
  builder: string;
}

const baseName = (path: string) => path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || path;

/** A name like BuildKit's: the folder's, with the target (bake: the targets). */
export function buildName(kind: BuildKind, r: BuildRecipe): string {
  const base = baseName(r.folder.trim()) || "build";
  if (kind === "bake") return `${base} (bake${r.bakeTargets?.length ? `: ${r.bakeTargets.join(", ")}` : ""})`;
  return r.target?.trim() ? `${base} (${r.target.trim()})` : base;
}

/** `docker buildx build …` (or plain `docker build …` without buildx), output as plain lines. */
export function buildArgs(r: BuildRecipe, builder: string, buildx = true): string[] {
  const folder = r.folder.trim();
  const args = buildx ? ["buildx", "build", "--builder", builder, "--progress=plain"] : ["build"];
  if (r.dockerfile?.trim()) args.push("-f", resolveIn(folder, r.dockerfile.trim()));
  if (r.target?.trim()) args.push("--target", r.target.trim());
  for (const t of r.tags ?? []) if (t.trim()) args.push("-t", t.trim());
  for (const a of r.buildArgs ?? []) if (a.name.trim()) args.push("--build-arg", `${a.name.trim()}=${a.value}`);
  const platforms = (r.platforms ?? []).map((p) => p.trim()).filter(Boolean);
  if (platforms.length) args.push("--platform", platforms.join(","));
  if (r.noCache) args.push("--no-cache");
  if (r.pull) args.push("--pull");
  args.push(...splitArgs(r.extra ?? ""));
  args.push(folder);
  return args;
}

/** `docker buildx bake …`, run in the recipe's folder (bake reads paths relative to where it runs). */
export function bakeArgs(r: BuildRecipe, builder: string): string[] {
  const args = ["buildx", "bake", "--builder", builder, "--progress=plain"];
  for (const f of r.bakeFiles ?? []) if (f.trim()) args.push("-f", f.trim());
  for (const s of r.set ?? []) if (s.trim()) args.push("--set", s.trim());
  if (r.noCache) args.push("--no-cache");
  if (r.pull) args.push("--pull");
  args.push(...splitArgs(r.extra ?? ""));
  args.push(...(r.bakeTargets ?? []).map((t) => t.trim()).filter(Boolean));
  return args;
}

export function commandArgs(kind: BuildKind, r: BuildRecipe, f: CommandFacts): string[] {
  return kind === "bake" ? bakeArgs(r, f.builder) : buildArgs(r, f.builder, !!f.buildx);
}

/** For display and copying: `docker …` with arguments quoted where needed. */
export function cliLine(args: string[], shell: Shell = "sh", cwd = ""): string {
  return commandFor(shell, args, cwd);
}

// ---- the list ---------------------------------------------------------------------------------------------

export type LiveState = "running" | "done" | "failed" | "stopped" | "lost";

/** What the list needs of a build running (or run) in this window (api/builds.ts LiveBuild). */
export interface LiveLike {
  id: string;
  kind: BuildKind;
  name: string;
  recipe: BuildRecipe;
  startedAt: number; // ms
  endedAt: number | null;
  state: LiveState;
  progress: BuildProgress;
}

export interface BuildRow<L extends LiveLike = LiveLike> {
  /** The route id: Pierside's run id, or a BuildKit record's ref for a build Pierside didn't start. */
  id: string;
  name: string;
  /** null: a build Pierside didn't start (a terminal's). */
  kind: BuildKind | null;
  status: RecordStatus;
  createdAt: number; // ms
  durationMs: number | null;
  steps: { total: number; completed: number; cached: number } | null;
  images: string[];
  live: L | null;
  run: StoredRun | null;
  /** BuildKit's records of it (bake: one per target). */
  records: HistoryRecord[];
}

const LIVE_STATUS: Record<LiveState, RecordStatus> = { running: "running", done: "completed", failed: "failed", stopped: "canceled", lost: "lost" };

/** A run whose connection was lost: BuildKit's own record of it knows more, once it is there. */
const known = (s: RecordStatus, records: HistoryRecord[]): RecordStatus => {
  if (s !== "lost" || !records.length) return s;
  return records.find((r) => r.status !== "completed")?.status ?? "completed";
};

function sumSteps(records: HistoryRecord[]) {
  if (!records.length) return null;
  return records.reduce((s, r) => ({ total: s.total + r.total, completed: s.completed + r.completed, cached: s.cached + r.cached }), { total: 0, completed: 0, cached: 0 });
}

/** How far a record's start may lie outside a run's time and still be its own (two clocks, CLI start-up). */
export const MATCH_SLACK_MS = 2000;

/**
 * One row per build, newest first: a run and BuildKit's records of it are one row. Matched by the refs in the
 * run's output; a run whose output named none (the CLI on Linux prints no "View build details" line) takes the
 * records no run names that started within its time: the first for a build, all of them for bake.
 */
export function mergeRows<L extends LiveLike>(runs: StoredRun[], lives: L[], records: HistoryRecord[], now = Date.now()): BuildRow<L>[] {
  const byRef = new Map(records.map((r) => [r.ref, r]));
  const named = new Set([...lives.flatMap((b) => b.progress.refs), ...runs.flatMap((r) => r.refs)].map((x) => x.ref));
  const claimed = new Set<string>();
  const byTime = (kind: BuildKind, from: number, to: number) => {
    const found = records
      .filter((r) => !named.has(r.ref) && !claimed.has(r.ref) && r.createdAt >= from - MATCH_SLACK_MS && r.createdAt <= to + MATCH_SLACK_MS)
      .sort((a, b) => a.createdAt - b.createdAt);
    return kind === "bake" ? found : found.slice(0, 1);
  };
  const take = (refs: BuildRef[], kind: BuildKind, from: number, to: number) => {
    const found = refs.length ? refs.flatMap((x) => byRef.get(x.ref) ?? []) : byTime(kind, from, to);
    for (const r of found) claimed.add(r.ref);
    return found;
  };
  const rows: BuildRow<L>[] = [];
  const liveIds = new Set(lives.map((b) => b.id));
  for (const b of lives) {
    const run = runs.find((r) => r.id === b.id) ?? null;
    const recs = take(b.progress.refs, b.kind, b.startedAt, b.endedAt ?? now);
    const c = b.progress.counts();
    rows.push({
      id: b.id,
      name: b.name,
      kind: b.kind,
      status: known(LIVE_STATUS[b.state], recs),
      createdAt: b.startedAt,
      durationMs: (b.endedAt ?? now) - b.startedAt,
      steps: sumSteps(recs) ?? (c.total ? { total: c.total, completed: c.finished, cached: c.cached } : null),
      images: b.progress.images,
      live: b,
      run,
      records: recs,
    });
  }
  for (const run of runs) {
    if (liveIds.has(run.id)) continue;
    const recs = take(run.refs, run.kind, run.startedAt * 1000, (run.startedAt + run.duration) * 1000);
    rows.push({
      id: run.id,
      name: run.name,
      kind: run.kind,
      status: known(run.state === "lost" ? "lost" : run.state === "cancelled" ? "canceled" : run.code === 0 ? "completed" : "failed", recs),
      createdAt: run.startedAt * 1000,
      durationMs: run.duration * 1000,
      steps: sumSteps(recs),
      images: run.images,
      live: null,
      run,
      records: recs,
    });
  }
  for (const r of records) {
    if (claimed.has(r.ref)) continue;
    rows.push({
      id: r.ref,
      name: r.name || "(unnamed)",
      kind: null,
      status: r.status,
      createdAt: r.createdAt,
      durationMs: r.completedAt ? r.completedAt - r.createdAt : r.status === "running" ? now - r.createdAt : null,
      steps: { total: r.total, completed: r.completed, cached: r.cached },
      images: [],
      live: null,
      run: null,
      records: [r],
    });
  }
  return rows.sort((a, b) => b.createdAt - a.createdAt);
}
