/**
 * Snapshots of stopped containers (backend services/snapshot.py): the snapshot shell's changes and
 * writing them back into the container.
 */
import { api } from "./ddclient";

export type ChangeKind = "added" | "modified" | "deleted";

export interface SnapshotChange {
  path: string;
  kind: ChangeKind;
  /** Written into the container already (and not changed again in the shell since). */
  applied: boolean;
  /** The container's tmpfs this path is on: hidden while it runs, so never written. */
  tmpfs: string | null;
}

export interface SnapshotInfo {
  id: string;
  container: string | null;
  /** Its shell is still connected. */
  open: boolean;
  /** The container is still stopped as it was when the snapshot was taken (else `reason`). */
  valid: boolean;
  reason?: string;
  changes: SnapshotChange[];
}

export interface ApplyResult {
  applied: string[];
  conflicts: string[];
  notApplied: { path: string; reason: string }[];
  failed: { path: string; reason: string }[];
  startedDuring: boolean;
  hiddenByTmpfs: string[];
}

const base = (container: string) => `/containers/${encodeURIComponent(container)}`;

export const snapshotSize = (container: string) => api.get<{ sizeRw: number | null; large: boolean }>(`${base(container)}/snapshot-size`);

export const listSnapshots = (container: string) => api.get<{ snapshots: SnapshotInfo[] }>(`${base(container)}/snapshots`).then((r) => r.snapshots);

export const getSnapshot = (container: string, id: string) => api.get<SnapshotInfo>(`${base(container)}/snapshots/${id}`);

export const applySnapshot = (container: string, id: string, paths: string[]) => api.post<ApplyResult>(`${base(container)}/snapshots/${id}/apply`, { paths });

/** `leaving`: also while its shell is still connected (the UI is leaving that shell). */
export const discardSnapshot = (container: string, id: string, leaving = false) =>
  api.del<{ ok: boolean }>(`${base(container)}/snapshots/${id}${leaving ? "?leaving=true" : ""}`);

/** Changes not yet written into the container. */
export const pendingChanges = (s: SnapshotInfo) => s.changes.filter((c) => !c.applied);

/** Can be written back: not yet written, not a deletion, not on a tmpfs. */
export const writable = (c: SnapshotChange) => !c.applied && c.kind !== "deleted" && !c.tmpfs;
