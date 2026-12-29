/**
 * Builds view: building images with the user's own docker CLI, and BuildKit's history of builds.
 *
 * Everything runs where the docker CLI and the user's files are (the backend image has none): on this
 * computer through the host's docker CLI for the local engine (host.dockerCli: not in the separate
 * window), on the server for an SSH engine through the backend (routers/builds.py: a job for a build, a
 * short read for the history). Builds use the engine's own `docker`-driver builder (named after the docker
 * context; "default" on a server, where DOCKER_HOST names the engine), never the builder `docker buildx use`
 * chose, so the image lands in the engine and its record in the engine's history.
 *
 * The list merges three sources by BuildKit ref: builds running in this window (the live store below),
 * runs Pierside kept (GET /builds/runs: recipe for Rebuild, log), and BuildKit's records (terminal builds
 * too). A finished local run is recorded through POST /builds/runs; an SSH run records itself.
 */
import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { api } from "./ddclient";
import { CANCELLED, LOST, pollJob, runDockerCli, type OutputLine, type Run } from "./cli";
import { markJobSeen } from "./notifications";
import { host } from "../host";
import { hostInfo } from "../hooks/useHostInfo";
import { BuildProgress, explainBuildError, parseHistoryList, parseInspect, type HistoryRecord, type RecordDetails } from "./buildParse";
import { buildName, commandArgs, type BuildKind, type BuildRecipe, type BuildRow as RowOf, type EngineType, type LiveState, type StoredRun } from "./buildCommands";
import { feedLine, type LogFeed, type LogLine } from "../components/logs/useLogStream";

export { CANCELLED };
export * from "./buildCommands";
/** A row of the list, with this window's own live builds. */
export type BuildRow = RowOf<LiveBuild>;

/** Whether this window can build on an engine of this type (the separate window has no docker CLI). */
export const canBuild = (engine: EngineType | undefined) => engine === "ssh" || (engine === "local" && !!host.dockerCli);

/** Why it can't (null: it can). */
export function buildUnavailable(engine: EngineType | undefined): string | null {
  if (canBuild(engine)) return null;
  return `Builds on this engine use your own docker CLI, so they work in Pierside's app or the ${hostInfo().hostName} tab, not in this window.`;
}

export const whereName = (engine: EngineType, engineName = "") => (engine === "ssh" ? `the server${engineName ? ` ${engineName}` : ""}` : "this computer");

// ---- the docker CLI, where it is ------------------------------------------------------------------------

export interface CliOutput {
  code: number;
  stdout: string[];
  stderr: string[];
}

const READ_TIMEOUT_MS = 60_000;

/** A short docker command run to its end: on this computer (local engine) or on the server (SSH). */
export async function cliOutput(engine: EngineType, args: string[], cwd = ""): Promise<CliOutput> {
  if (engine === "ssh") return api.post<CliOutput>("/builds/cli", { args, cwd });
  if (!host.dockerCli) throw new Error(buildUnavailable("local") ?? "No docker CLI here");
  const stdout: string[] = [];
  const stderr: string[] = [];
  const run = runDockerCli(args, (l) => (l.s === "stdout" ? stdout : stderr).push(l.m), cwd);
  let timer: number | undefined;
  const timeout = new Promise<number>((_, reject) => {
    timer = window.setTimeout(() => {
      run.cancel();
      reject(new Error(`docker ${args.slice(0, 3).join(" ")} didn't finish within ${READ_TIMEOUT_MS / 1000} s`));
    }, READ_TIMEOUT_MS);
  });
  try {
    const code = await Promise.race([run.done, timeout]);
    return { code, stdout, stderr };
  } finally {
    window.clearTimeout(timer);
  }
}

/** What an engine's docker CLI can do for builds. */
export interface BuildFacts {
  /** buildx's version, null when it isn't installed (builds then use the legacy builder, no bake). */
  buildx: string | null;
  /** The builder builds and history reads name: the engine's own `docker`-driver builder. */
  builder: string;
  /** Why buildx couldn't be asked (null: it answered, or isn't installed). */
  problem: string | null;
}

const facts = new Map<string, Promise<BuildFacts>>();

async function probe(engine: EngineType, engineName: string): Promise<BuildFacts> {
  const where = whereName(engine, engineName);
  const v = await cliOutput(engine, ["buildx", "version"]);
  if (v.code !== 0) {
    const text = [...v.stderr, ...v.stdout];
    const missing = /'buildx' is not a docker command|unknown command/i.test(text.join("\n"));
    return { buildx: null, builder: "default", problem: missing ? null : (explainBuildError(text, where) ?? (text.find((l) => l.trim()) || `docker buildx version exited with code ${v.code}`)) };
  }
  const version = /v(\d+\.\d+\.\d+)/.exec(v.stdout.join(" "))?.[1] ?? "?";
  let builder = "default";
  if (engine === "local") {
    // The docker-driver builder of a context has the context's name (DOCKER_CONTEXT in Pierside's app).
    const c = await cliOutput("local", ["context", "show"]).catch(() => null);
    if (c?.code === 0 && c.stdout[0]?.trim()) builder = c.stdout[0].trim();
  }
  return { buildx: version, builder, problem: null };
}

/** The engine's build facts, asked once per engine and page (forget() asks again). */
export function buildFacts(engine: EngineType, engineId: string, engineName = ""): Promise<BuildFacts> {
  let p = facts.get(engineId);
  if (!p) {
    p = probe(engine, engineName);
    facts.set(engineId, p);
    p.catch(() => facts.delete(engineId));
  }
  return p;
}

export function forgetBuildFacts(engineId: string): void {
  facts.delete(engineId);
}

// ---- BuildKit's history -----------------------------------------------------------------------------------

export async function listHistory(engine: EngineType, f: BuildFacts, engineName = ""): Promise<{ records: HistoryRecord[]; problem: string | null }> {
  if (!f.buildx) return { records: [], problem: f.problem ?? `Docker Buildx isn't installed on ${whereName(engine, engineName)}, so there is no build history to show. Builds use the legacy builder.` };
  const r = await cliOutput(engine, ["buildx", "history", "ls", "--builder", f.builder, "--format", "json"]);
  if (r.code !== 0) {
    const text = [...r.stderr, ...r.stdout];
    const tooOld = /unknown command|unknown flag: --format/i.test(text.join("\n"));
    return {
      records: [],
      problem: tooOld
        ? `The buildx on ${whereName(engine, engineName)} (${f.buildx}) is too old to list BuildKit's build history; only builds started in Pierside are shown. Update the buildx plugin to see all builds.`
        : (explainBuildError(text, whereName(engine, engineName)) ?? (text.find((l) => l.trim()) || `docker buildx history ls exited with code ${r.code}`)),
    };
  }
  return { records: parseHistoryList(r.stdout), problem: null };
}

export async function inspectRecord(engine: EngineType, builder: string, ref: string): Promise<RecordDetails | null> {
  const r = await cliOutput(engine, ["buildx", "history", "inspect", "--builder", builder, ref, "--format", "json"]);
  return r.code === 0 ? parseInspect(r.stdout.join("\n")) : null;
}

/** A record's log (buildx prints it on stderr). */
export async function recordLogs(engine: EngineType, builder: string, ref: string): Promise<string[]> {
  const r = await cliOutput(engine, ["buildx", "history", "logs", "--builder", builder, ref]);
  if (r.code !== 0) throw new Error(r.stderr.find((l) => l.trim()) || `docker buildx history logs exited with code ${r.code}`);
  return r.stderr.length ? r.stderr : r.stdout;
}

export async function removeRecord(engine: EngineType, builder: string, ref: string): Promise<void> {
  const r = await cliOutput(engine, ["buildx", "history", "rm", "--builder", builder, ref]);
  if (r.code !== 0) throw new Error(r.stderr.find((l) => l.trim()) || `docker buildx history rm exited with code ${r.code}`);
}

// ---- builds running in this window ------------------------------------------------------------------------

export interface LiveBuild {
  id: string;
  engineId: string;
  engine: EngineType;
  kind: BuildKind;
  name: string;
  recipe: BuildRecipe;
  args: string[];
  startedAt: number; // ms
  endedAt: number | null;
  state: LiveState;
  code: number | null;
  progress: BuildProgress;
  /** Its output so far (the last MAX_LIVE_LINES). */
  lines: LogLine[];
}

interface Live extends LiveBuild {
  run: Run | null;
  watchers: number;
  lineSubs: Set<(lines: LogLine[]) => void>;
  pending: LogLine[];
  flush: number | undefined;
}

const MAX_LIVE_LINES = 20_000;
const MAX_KEPT = 20; // finished builds kept in the window for their pages
const RECORD_LINES = 5000; // what the backend keeps of a run's output

const live = new Map<string, Live>();
const subs = new Set<() => void>();
const endedSubs = new Set<(b: LiveBuild) => void>();
let snapshot: LiveBuild[] = [];
let changeTimer: number | undefined;

function emit() {
  window.clearTimeout(changeTimer);
  changeTimer = undefined;
  snapshot = [...live.values()].map((b) => ({ ...b }));
  subs.forEach((s) => s());
}

/** A change soon (lines arrive many per second; the list needs a few updates a second). */
function emitSoon() {
  if (changeTimer === undefined) changeTimer = window.setTimeout(emit, 250);
}

export function useLiveBuilds(): LiveBuild[] {
  return useSyncExternalStore(
    (cb) => {
      subs.add(cb);
      return () => void subs.delete(cb);
    },
    () => snapshot,
  );
}

export function liveBuild(id: string): LiveBuild | undefined {
  return snapshot.find((b) => b.id === id);
}

/** Called once each build running in this window ends (and is recorded). */
export function onBuildEnded(cb: (b: LiveBuild) => void): () => void {
  endedSubs.add(cb);
  return () => void endedSubs.delete(cb);
}

/** A page shows this build: its end marks the notification read. */
export function watchBuild(id: string): () => void {
  const b = live.get(id);
  if (!b) return () => undefined;
  b.watchers++;
  return () => void b.watchers--;
}

export function stopBuild(id: string): void {
  live.get(id)?.run?.cancel();
}

function newId(): string {
  const bytes = new Uint8Array(6);
  crypto.getRandomValues(bytes);
  return [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function prune() {
  const finished = [...live.values()].filter((b) => b.state !== "running").sort((a, b) => (a.endedAt ?? 0) - (b.endedAt ?? 0));
  for (const b of finished.slice(0, Math.max(finished.length - MAX_KEPT, 0))) live.delete(b.id);
}

function finish(b: Live, code: number) {
  b.code = code;
  b.endedAt = Date.now();
  b.state = code === 0 ? "done" : code === CANCELLED ? "stopped" : code === LOST ? "lost" : "failed";
  if (b.flush !== undefined) {
    window.clearTimeout(b.flush);
    flushLines(b);
  }
  const seen = b.watchers > 0 && !document.hidden;
  const ended = () => {
    prune();
    emit();
    endedSubs.forEach((s) => s({ ...b }));
  };
  if (b.engine === "local") {
    void api
      .post("/builds/runs", {
        id: b.id,
        kind: b.kind,
        name: b.name,
        recipe: b.recipe,
        startedAt: b.startedAt / 1000,
        duration: (b.endedAt - b.startedAt) / 1000,
        code,
        lines: b.lines.slice(-RECORD_LINES).map((l) => ({ m: l.m, s: l.s === "stderr" ? "stderr" : "stdout", t: Math.floor(l.k / 1e6) || null })),
        seen,
      })
      .catch(() => undefined)
      .finally(ended);
  } else {
    if (seen && code !== CANCELLED) markJobSeen(`build:${b.id}`); // the backend recorded it at the job's end
    ended();
  }
}

function flushLines(b: Live) {
  b.flush = undefined;
  const batch = b.pending;
  b.pending = [];
  if (batch.length) b.lineSubs.forEach((s) => s(batch));
}

/**
 * Starts a build on the active engine and returns its id (the route of its page). An SSH engine's build
 * gets its id from the backend's job, so this waits for that answer.
 */
export async function startBuild(o: { engine: EngineType; engineId: string; kind: BuildKind; recipe: BuildRecipe; facts: BuildFacts }): Promise<string> {
  const args = commandArgs(o.kind, o.recipe, o.facts);
  const cwd = o.kind === "bake" ? o.recipe.folder.trim() : "";
  const b: Live = {
    id: "",
    engineId: o.engineId,
    engine: o.engine,
    kind: o.kind,
    name: buildName(o.kind, o.recipe),
    recipe: o.recipe,
    args,
    startedAt: Date.now(),
    endedAt: null,
    state: "running",
    code: null,
    progress: new BuildProgress(),
    lines: [],
    run: null,
    watchers: 0,
    lineSubs: new Set(),
    pending: [],
    flush: undefined,
  };
  const onLine = (l: OutputLine) => {
    const line = feedLine(l.s, l.m, l.t ?? Date.now());
    b.lines.push(line);
    if (b.lines.length > MAX_LIVE_LINES) b.lines.splice(0, b.lines.length - MAX_LIVE_LINES);
    b.progress.feed(l.m);
    b.pending.push(line);
    if (b.flush === undefined) b.flush = window.setTimeout(() => flushLines(b), 50);
    emitSoon();
  };
  if (o.engine === "local") {
    b.id = newId();
    live.set(b.id, b);
    b.run = runDockerCli(args, onLine, cwd);
  } else {
    let gotId: (id: string) => void = () => undefined;
    const idKnown = new Promise<string>((resolve) => (gotId = resolve));
    b.run = pollJob(() => api.post<{ id: string }>("/builds/run", { kind: o.kind, name: b.name, recipe: o.recipe, args, cwd }), "/builds/run", null, onLine, gotId);
    // The POST failing rejects `done` before any id came.
    b.id = await Promise.race([idKnown, b.run.done.then(() => Promise.reject(new Error("The build ended before it started")))]);
    live.set(b.id, b);
  }
  b.run.done.then(
    (code) => finish(b, code),
    (e) => {
      onLine({ s: "stderr", m: `Pierside: ${(e as Error).message}` });
      finish(b, -1);
    },
  );
  emit();
  return b.id;
}

/** The output of a build running (or run) in this window, live. */
export function liveFeed(id: string): LogFeed {
  return {
    subscribe(h) {
      const b = live.get(id);
      if (!b) {
        h.onState?.("error", "This build's output is no longer in this window.");
        return () => undefined;
      }
      h.onReset();
      h.onLines(b.lines.slice(0, b.lines.length - b.pending.length));
      const sub = (lines: LogLine[]) => h.onLines(lines);
      b.lineSubs.add(sub);
      return () => void b.lineSubs.delete(sub);
    },
  };
}

/** A line of a kept log: with its stream and time (ms) when Pierside kept them, else text only. */
export interface KeptLine {
  m: string;
  s?: "stdout" | "stderr";
  t?: number | null;
}

/** Lines that are all there (a kept log, a BuildKit record's log), loaded on subscribe. */
export function staticFeed(load: () => Promise<KeptLine[]>): LogFeed {
  return {
    subscribe(h) {
      let alive = true;
      load().then(
        (lines) => {
          if (!alive) return;
          h.onReset();
          h.onLines(lines.map((l) => feedLine(l.s ?? "stdout", l.m, l.t ?? 0)));
        },
        (e) => alive && h.onState?.("error", (e as Error).message),
      );
      return () => void (alive = false);
    },
  };
}

export interface BuildsData {
  engine: EngineType | undefined;
  facts: BuildFacts | null;
  runs: StoredRun[] | null;
  records: HistoryRecord[];
  /** Why BuildKit's history isn't shown (null: it is, or not asked yet). */
  historyProblem: string | null;
  loading: boolean;
  error: string | null;
  reload: () => void;
}

const REFRESH_MS = 15_000;

/** The active engine's runs and BuildKit history, read again on a build's end and every 15 s while visible. */
export function useBuilds(engine: { id: string; type: EngineType; name: string } | undefined): BuildsData {
  const [runs, setRuns] = useState<StoredRun[] | null>(null);
  const [records, setRecords] = useState<HistoryRecord[]>([]);
  const [f, setF] = useState<BuildFacts | null>(null);
  const [historyProblem, setHistoryProblem] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick((t) => t + 1), []);
  const id = engine?.id;
  const type = engine?.type;
  const name = engine?.name ?? "";

  useEffect(() => {
    setRuns(null);
    setRecords([]);
    setF(null);
    setHistoryProblem(null);
  }, [id]);

  useEffect(() => {
    if (!id || !type) return;
    let alive = true;
    setLoading(true);
    (async () => {
      try {
        const r = await api.get<{ engine: { id: string }; runs: StoredRun[] }>("/builds/runs");
        if (!alive || r.engine.id !== id) return;
        setRuns(r.runs);
        setError(null);
      } catch (e) {
        if (alive) setError((e as Error).message);
      }
      if (!canBuild(type)) {
        if (alive) setHistoryProblem(buildUnavailable(type));
        return;
      }
      try {
        const facts = await buildFacts(type, id, name);
        if (!alive) return;
        setF(facts);
        const h = await listHistory(type, facts, name);
        if (!alive) return;
        setRecords(h.records);
        setHistoryProblem(h.problem);
      } catch (e) {
        if (alive) setHistoryProblem((e as Error).message);
      }
    })().finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, [id, type, name, tick]);

  useEffect(() => onBuildEnded(() => reload()), [reload]);
  useEffect(() => {
    const t = window.setInterval(() => !document.hidden && reload(), REFRESH_MS);
    return () => window.clearInterval(t);
  }, [reload]);

  return { engine: type, facts: f, runs, records, historyProblem, loading, error, reload };
}
