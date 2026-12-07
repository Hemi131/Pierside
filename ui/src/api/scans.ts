import { useCallback, useEffect, useSyncExternalStore } from "react";
import { api } from "./ddclient";
import { markJobSeen } from "./notifications";
import { useEngine } from "../hooks/useEngine";
import { useFeedback } from "../components/Feedback";
import { relativeTime } from "../utils/format";

/** Vulnerability scans of images (backend routers/scans.py). Results are keyed by image id. */

export const SEVERITIES = ["critical", "high", "medium", "low", "unknown"] as const;
export type Severity = (typeof SEVERITIES)[number];
export type ScanCounts = Record<Severity, number>;

export interface ScanSummary {
  counts: ScanCounts;
  scannedAt: number;
  dbUpdatedAt: number | null;
  staleDb: boolean;
  fixable: number;
  eosl: boolean;
  outdated: boolean;
  javaSkipped?: boolean; // Java archives weren't checked (results before Java scanning: absent = skipped)
  javaArchives?: number | null; // Java archive files in the image; null / absent = not counted
}

export interface Vulnerability {
  id: string;
  severity: Severity;
  pkg: string;
  installed: string;
  fixed: string | null;
  status: string | null;
  title: string | null;
  url: string | null;
  target: string;
  type: string | null;
}

export interface ScanResult extends ScanSummary {
  imageId: string;
  ref: string;
  packages: number;
  os: string | null;
  trivyVersion: string | null;
  method: "image-mount" | "image-save";
  javaSample?: string[]; // the first few Java archives' paths
  javaDbUpdatedAt?: number | null; // when the Java DB used was built (Java checked)
  javaNote?: "off" | "missing" | "failed" | null; // why not checked: switched off, no Java DB on the engine, it couldn't be read
  javaStale?: boolean; // the engine couldn't download a newer Java DB
  vulns: Vulnerability[];
}

export type ScanPhase = "queued" | "connecting" | "pulling" | "updating-db" | "updating-java-db" | "removing" | "scanning" | "saving";

export interface DatabaseInfo {
  updatedAt: number; // when Trivy's database was built (epoch seconds)
  downloadedAt: number | null;
  java?: { updatedAt: number; downloadedAt: number | null } | null; // in jobs' results: the Java DB's
}

/** What Java scanning costs an engine, for the questions before it. */
export const JAVA_DB_SIZE = "about 1 GB to download, 1.6 GB on disk (up to 5 GB while it is updated), refreshed once a week";

export interface ScanJob {
  id: string;
  kind: "scan" | "database" | "java-db" | "java-db-remove"; // database: a new vulnerability database; java-db: the Java DB (or its removal); no image
  imageId: string | null;
  ref: string;
  engine: string;
  engineName: string;
  state: "queued" | "running" | "done" | "error" | "cancelled";
  phase: ScanPhase;
  error: string | null;
  summary: { counts: ScanCounts; fixable: number; staleDb: boolean } | null;
  database: DatabaseInfo | null;
}

export const PHASE_LABEL: Record<ScanPhase, string> = {
  queued: "Waiting for the scans before it",
  connecting: "Connecting to the engine",
  pulling: "Getting the scanner",
  "updating-db": "Downloading the vulnerability database (about 2 GB on disk)",
  "updating-java-db": "Downloading the Java database (about 1 GB)",
  removing: "Removing the Java database",
  scanning: "Scanning",
  saving: "Saving the result",
};

export const isActive = (j: ScanJob) => j.state === "queued" || j.state === "running";

// ---- jobs: one poller for the whole page, running only while a job is queued or running ----------------

let jobs: ScanJob[] = [];
let timer: number | undefined;
let inFlight = false;
const subscribers = new Set<() => void>();
const finishListeners = new Set<(j: ScanJob) => void>();

async function poll() {
  if (inFlight) return;
  inFlight = true;
  try {
    const next = await api.get<ScanJob[]>("/scans/jobs");
    const before = new Map(jobs.map((j) => [j.id, j]));
    jobs = next;
    for (const j of next) {
      const was = before.get(j.id);
      if (was && isActive(was) && !isActive(j)) {
        markJobSeen(`scan:${j.id}`); // its end showed on this page: the notification center's entry is read
        finishListeners.forEach((l) => l(j));
        reloadSummaries();
      }
    }
    subscribers.forEach((s) => s());
  } catch {
    /* the next poll tries again */
  } finally {
    inFlight = false;
  }
  schedule();
}

function schedule() {
  window.clearTimeout(timer);
  timer = undefined;
  if (subscribers.size && jobs.some(isActive)) timer = window.setTimeout(() => void poll(), 1000);
}

export function refreshScanJobs() {
  void poll();
}

function subscribe(cb: () => void) {
  subscribers.add(cb);
  if (subscribers.size === 1) void poll();
  return () => {
    subscribers.delete(cb);
    if (!subscribers.size) window.clearTimeout(timer);
  };
}

export function useScanJobs(): ScanJob[] {
  return useSyncExternalStore(subscribe, () => jobs);
}

/** The newest queued or running job for an image id, if any. */
export function activeJobFor(list: ScanJob[], imageId: string): ScanJob | undefined {
  return list.find((j) => j.imageId === imageId && isActive(j));
}

/** Tells the user (toast) when a scan they started fails, and how a database update ended; mount once per view that starts them. */
export function useScanFailureToasts() {
  const { toast } = useFeedback();
  useEffect(() => {
    const l = (j: ScanJob) => {
      if (j.kind === "java-db") {
        if (j.state === "error") toast("error", `Downloading the Java database failed: ${j.error}`, { keep: false }); // kept by the backend
        else if (j.state === "done") toast("success", `Java database ready on ${j.engineName}. Scan again to check Java archives.`);
        return;
      }
      if (j.kind === "java-db-remove") {
        if (j.state === "error") toast("error", `Removing the Java database failed: ${j.error}`, { keep: false });
        else if (j.state === "done") toast("success", `Java database removed from ${j.engineName}`);
        return;
      }
      if (j.kind === "database") {
        if (j.state === "error") toast("error", `Updating the vulnerability database failed: ${j.error}`, { keep: false });
        else if (j.state === "done" && j.database)
          toast("success", `Vulnerability database updated on ${j.engineName}: the newest one, built ${relativeTime(j.database.updatedAt)}. Scan again to use it.`);
        return;
      }
      if (j.state === "error") toast("error", `Scan of ${j.ref} failed: ${j.error}`, { keep: false });
    };
    finishListeners.add(l);
    return () => void finishListeners.delete(l);
  }, [toast]);
}

// ---- summaries: one shared map (image id -> last scan) for every list and row that shows counts --------

type SummaryMap = Record<string, ScanSummary>;
let summaries: SummaryMap | null = null;
let summaryTimer: number | undefined;
let summaryInterval: number | undefined;
const summarySubscribers = new Set<() => void>();

async function loadSummaries() {
  try {
    summaries = await api.get<SummaryMap>("/scans/summary");
    summarySubscribers.forEach((s) => s());
  } catch {
    /* kept; tried again on the next event or minute */
  }
}

/** Read the map again soon (debounced: many rows may ask at once). */
export function reloadSummaries() {
  window.clearTimeout(summaryTimer);
  summaryTimer = window.setTimeout(() => void loadSummaries(), 300);
}

function subscribeSummaries(cb: () => void) {
  summarySubscribers.add(cb);
  if (summarySubscribers.size === 1) {
    void loadSummaries();
    // Scans started elsewhere (another window, the AI) also send a "scan" event; this is the backstop.
    summaryInterval = window.setInterval(() => void loadSummaries(), 60_000);
  }
  return () => {
    summarySubscribers.delete(cb);
    if (!summarySubscribers.size) window.clearInterval(summaryInterval);
  };
}

/** image id -> its last scan's summary; null until loaded. */
export function useScanSummaryMap(): SummaryMap | null {
  const { onEvent } = useEngine();
  useEffect(() => onEvent((e) => void (e.type === "scan" && reloadSummaries())), [onEvent]);
  return useSyncExternalStore(subscribeSummaries, () => summaries);
}

export function useScanSummaries() {
  return { data: useScanSummaryMap() };
}

export interface ScannerState {
  image: string;
  scannerPresent: boolean;
  databasePresent: boolean;
  imageMount: boolean;
  java: boolean; // Java archives are checked on this engine
  javaDbPresent: boolean;
}

/** Start scans of images (refs or ids) on the active engine; asks first when the engine would download the scanner or its database. */
export function useStartScan() {
  const { toast, confirm } = useFeedback();
  return useCallback(
    async (refs: string[]): Promise<boolean> => {
      if (!refs.length) return false;
      try {
        const st = await api.get<ScannerState>("/scans/scanner");
        if (!st.scannerPresent || !st.databasePresent) {
          const downloads = [
            !st.scannerPresent && `the scanner (${st.image}, about 70 MB)`,
            !st.databasePresent && "its vulnerability database (about 2 GB on disk, in the volume pierside-scan-cache; refreshed once a day)",
            !st.databasePresent && st.java && `the Java database (${JAVA_DB_SIZE})`,
          ].filter(Boolean);
          const ok = await confirm({
            title: "Scan for vulnerabilities?",
            message: `Pierside scans images with Trivy, on this engine. First the engine downloads ${downloads.join(" and ")}. The scan itself runs without network access: image contents never leave the engine.`,
            warning: st.imageMount ? undefined : "This engine is older than Docker Engine 28, so each image is copied into the scanner first: slower, especially over SSH.",
            confirmLabel: refs.length === 1 ? "Scan" : `Scan ${refs.length} images`,
          });
          if (!ok) return false;
        }
        const r = await api.post<{ jobs: ScanJob[]; errors: { ref: string; error: string }[] }>("/scans", { images: refs });
        if (r.errors.length) toast("error", r.errors.map((e) => `${e.ref}: ${e.error}`).join("; "));
        refreshScanJobs();
        return r.jobs.length > 0;
      } catch (e) {
        toast("error", (e as Error).message);
        return false;
      }
    },
    [toast, confirm],
  );
}

/** The database update (or Java database download / removal) running or waiting on that engine (any engine when not given). */
export function activeDatabaseJob(list: ScanJob[], engineId?: string): ScanJob | undefined {
  return list.find((j) => j.kind !== "scan" && isActive(j) && (!engineId || j.engine === engineId));
}

export interface DatabaseState {
  database: DatabaseInfo | null; // the engine's, null when it has none (or it can't be read now)
  java: { on: boolean; database: { updatedAt: number; downloadedAt: number | null } | null }; // Java scanning on the engine, its Java DB
  published: number | null; // when the newest published one was built; null if the registry didn't answer
  publishedCheckedAt: number | null; // when the backend asked the registry (it keeps the answer 30 min)
  newer: boolean; // that one is clearly newer than the engine's
  source: string | null; // the user's own database repository; null = Trivy's defaults
}

/** Where one engine gets the scanner and its database from (null: the defaults), e.g. a company mirror. */
export interface ScannerSettings {
  engine: string;
  engineName: string;
  dbRepository: string | null;
  scannerRepository: string | null;
  insecure: boolean; // don't check TLS for the database download and the newest-database check
  java: boolean; // also check Java archives (with the Java DB)
  javaDbRepository: string | null;
  defaults: { dbRepository: string; scannerRepository: string; scannerTag: string; scannerDigest: string; javaDbRepository: string };
}

export async function getScannerSettings(engine: string): Promise<ScannerSettings> {
  return api.get<ScannerSettings>(`/scans/settings?engine=${encodeURIComponent(engine)}`);
}

/** What is left out stays as it is. */
export async function saveScannerSettings(s: Pick<ScannerSettings, "engine"> & Partial<Pick<ScannerSettings, "dbRepository" | "scannerRepository" | "insecure" | "java" | "javaDbRepository">>): Promise<ScannerSettings> {
  return api.put<ScannerSettings>("/scans/settings", s);
}

/** Bring in the Java DB on an engine now (Java switched on), or remove it from there (switched off). */
export async function javaDatabase(engine: string, on: boolean): Promise<ScanJob> {
  const job = on
    ? await api.post<ScanJob>("/scans/database/java", { engine })
    : await api.del<ScanJob>(`/scans/database/java?engine=${encodeURIComponent(engine)}`);
  refreshScanJobs();
  return job;
}

/** Switch Java scanning on for an engine, after asking (the download's size); true when switched on. */
export function useEnableJava() {
  const { toast, confirm } = useFeedback();
  return useCallback(
    async (engine: string, engineName: string): Promise<boolean> => {
      const ok = await confirm({
        title: "Check Java archives?",
        message: `Libraries inside JAR, WAR and other Java archives are recognised through Trivy's Java database, an index of Maven Central. ${engineName} downloads it into the volume pierside-scan-cache: ${JAVA_DB_SIZE}. On a small server, mind its disk and traffic.`,
        confirmLabel: "Download and check",
      });
      if (!ok) return false;
      try {
        await saveScannerSettings({ engine, java: true });
        await javaDatabase(engine, true);
        return true;
      } catch (e) {
        toast("error", (e as Error).message);
        return false;
      }
    },
    [toast, confirm],
  );
}

/** The engine's database and the newest published one (the backend reads its ~1 KB manifest, cached 30 min). */
export async function getDatabaseState(): Promise<DatabaseState> {
  return api.get<DatabaseState>("/scans/database");
}

/** Download the newest vulnerability database to the active engine now, whatever the age of its own. */
export async function updateDatabase(): Promise<ScanJob> {
  const job = await api.post<ScanJob>("/scans/database");
  refreshScanJobs();
  return job;
}

export async function cancelScans(jobId?: string) {
  await api.del(jobId ? `/scans/jobs/${jobId}` : "/scans/jobs");
  refreshScanJobs();
}

/** Sort key: critical first, then high, … ; never scanned last. */
export function severityRank(s: ScanSummary | undefined): number {
  if (!s) return -1;
  return SEVERITIES.slice(0, 4).reduce((acc, k) => acc * 10_000 + Math.min(s.counts[k], 9_999), 0);
}
