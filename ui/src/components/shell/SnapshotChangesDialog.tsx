/**
 * The changes made in a snapshot shell of a stopped container, and writing the chosen ones back into
 * it (backend services/snapshot.py `apply`). Refused by the backend once the container has run since
 * the snapshot; deletions and paths on a tmpfs can't be written. With `leaving`, it is what the shell
 * asks when the user leaves a snapshot with changes: write them and leave, discard them and leave, or
 * stay; leaving removes the snapshot.
 */
import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Tooltip,
  Typography,
} from "@mui/material";
import { applySnapshot, discardSnapshot, getSnapshot, writable, type ApplyResult, type SnapshotChange, type SnapshotInfo } from "../../api/snapshots";
import { MONO } from "../../theme";
import { useFeedback } from "../Feedback";

const KIND_COLOR = { added: "success", modified: "info", deleted: "error" } as const;

function why(c: SnapshotChange): string | null {
  if (c.applied) return "Already written into the container.";
  if (c.kind === "deleted") return "Docker can't delete files in a stopped container. Start it and delete this there.";
  if (c.tmpfs) return `On a tmpfs (${c.tmpfs}) in this container: hidden while it runs.`;
  return null;
}

export function SnapshotChangesDialog({
  open,
  container,
  snapshotId,
  onClose,
  onDiscarded,
  leaving,
}: {
  open: boolean;
  container: string;
  snapshotId: string;
  onClose: () => void;
  /** After Discard (only offered once its shell has ended). */
  onDiscarded?: () => void;
  /** Asked on leaving the shell: `onLeave` once the snapshot is removed; Close is `stayLabel`. */
  leaving?: { stayLabel: string; onLeave: () => void };
}) {
  const { toast, confirm } = useFeedback();
  const [info, setInfo] = useState<SnapshotInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ApplyResult | null>(null);

  const load = async () => {
    try {
      const s = await getSnapshot(container, snapshotId);
      setInfo(s);
      setError(null);
      setChosen(new Set(s.changes.filter(writable).map((c) => c.path)));
    } catch (e) {
      setError((e as Error).message);
    }
  };

  useEffect(() => {
    if (!open) return;
    setResult(null);
    setInfo(null);
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, container, snapshotId]);

  const toggle = (path: string) =>
    setChosen((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });

  const apply = async () => {
    setBusy(true);
    try {
      const r = await applySnapshot(container, snapshotId, [...chosen]);
      setResult(r);
      const n = r.applied.length;
      if (r.startedDuring) toast("warning", `The container started while Pierside wrote its files: ${n} written, the rest not.`);
      else if (r.conflicts.length || r.failed.length) toast("warning", `${n} written; ${r.conflicts.length + r.failed.length} not (see the list).`);
      else toast("success", `${n} change${n === 1 ? "" : "s"} written into the container.`);
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  // Leaving: the snapshot goes with the shell (also while its socket is still ending in the backend).
  const leave = async () => {
    setBusy(true);
    try {
      await discardSnapshot(container, snapshotId, true);
      leaving?.onLeave();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  const writeAndLeave = async () => {
    setBusy(true);
    let r: ApplyResult;
    try {
      r = await applySnapshot(container, snapshotId, [...chosen]);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
      return;
    }
    const n = r.applied.length;
    if (!r.startedDuring && !r.conflicts.length && !r.failed.length && !r.notApplied.length) {
      toast("success", `${n} change${n === 1 ? "" : "s"} written into the container.`);
      await leave();
      return;
    }
    // Something wasn't written: show what, and leave only when the user says so.
    setResult(r);
    toast("warning", r.startedDuring ? `The container started while Pierside wrote its files: ${n} written, the rest not.` : `${n} written; the rest not (see the list).`);
    await load();
    setBusy(false);
  };

  const discard = async () => {
    const ok = await confirm({
      title: "Discard the snapshot?",
      message: "Its changes that weren't written into the container are lost.",
      confirmLabel: "Discard",
      destructive: true,
    });
    if (!ok) return;
    try {
      await discardSnapshot(container, snapshotId);
      onDiscarded?.();
      onClose();
    } catch (e) {
      toast("error", (e as Error).message);
    }
  };

  const failed = new Map([...(result?.failed ?? []), ...(result?.notApplied ?? [])].map((x) => [x.path, x.reason]));
  const conflicts = new Set(result?.conflicts ?? []);

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} maxWidth="md" fullWidth>
      <DialogTitle>{leaving ? "Leave the snapshot shell?" : "Changes in the snapshot"}</DialogTitle>
      <DialogContent dividers>
        {leaving && (
          <Typography variant="body2" sx={{ mb: 1 }}>
            These changes aren't written into the container yet. Write the ones you choose, or discard them; the snapshot is removed when you leave.
          </Typography>
        )}
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
          What changed in the snapshot shell since Pierside copied the stopped container. The ones you choose are written into the container, with their owners and
          permissions, only while it is still stopped as it was. A file that changed in the container since the snapshot is left alone (a conflict).
        </Typography>
        {error && (
          <Alert severity="error" sx={{ mb: 1 }}>
            {error}
          </Alert>
        )}
        {info && !info.valid && (
          <Alert severity="warning" sx={{ mb: 1 }}>
            {info.reason ?? "The container has run since this snapshot was taken."} Nothing can be written back from this snapshot; open a new snapshot shell while it is
            stopped.
          </Alert>
        )}
        {result?.startedDuring && (
          <Alert severity="warning" sx={{ mb: 1 }}>
            The container started while Pierside wrote into it; it stopped there.
            {result.hiddenByTmpfs.length > 0 && ` Written under a tmpfs, and hidden while it runs: ${result.hiddenByTmpfs.join(", ")}.`}
          </Alert>
        )}
        {!info && !error && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
            <CircularProgress size={24} />
          </Box>
        )}
        {info && info.changes.length === 0 && <Typography color="text.secondary">No changes in the snapshot.</Typography>}
        {info && info.changes.length > 0 && (
          <List dense disablePadding sx={{ maxHeight: 420, overflow: "auto" }}>
            {info.changes.map((c) => {
              const reason = why(c);
              const outcome = conflicts.has(c.path) ? "Changed in the container since the snapshot: not written." : failed.get(c.path);
              return (
                <ListItem key={c.path} disableGutters dense>
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <Tooltip title={reason ?? ""}>
                      <span>
                        <Checkbox
                          size="small"
                          edge="start"
                          checked={chosen.has(c.path)}
                          disabled={!!reason || !info.valid || busy}
                          onChange={() => toggle(c.path)}
                        />
                      </span>
                    </Tooltip>
                  </ListItemIcon>
                  <ListItemText
                    primary={
                      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                        <Chip size="small" variant="outlined" color={KIND_COLOR[c.kind]} label={c.kind} sx={{ minWidth: 76 }} />
                        <Typography component="span" sx={{ fontFamily: MONO, fontSize: 13, wordBreak: "break-all" }}>
                          {c.path}
                        </Typography>
                        {c.applied && <Chip size="small" label="written" color="success" />}
                      </Box>
                    }
                    secondary={outcome ?? (c.applied ? null : reason)}
                    secondaryTypographyProps={{ color: outcome ? "warning.main" : "text.secondary" }}
                  />
                </ListItem>
              );
            })}
          </List>
        )}
      </DialogContent>
      {leaving ? (
        <DialogActions>
          <Button color="error" onClick={() => void leave()} disabled={busy} sx={{ mr: "auto" }}>
            {result ? "Discard the rest and leave" : "Discard and leave"}
          </Button>
          <Button onClick={onClose} disabled={busy}>
            {leaving.stayLabel}
          </Button>
          {!result && (
            <Button variant="contained" onClick={() => void writeAndLeave()} disabled={busy || !info?.valid || chosen.size === 0}>
              {busy ? "Writing…" : `Write ${chosen.size || ""} and leave`}
            </Button>
          )}
        </DialogActions>
      ) : (
        <DialogActions>
          {info && !info.open && (
            <Button color="error" onClick={discard} disabled={busy} sx={{ mr: "auto" }}>
              Discard snapshot
            </Button>
          )}
          <Button onClick={onClose} disabled={busy}>
            Close
          </Button>
          <Button variant="contained" onClick={apply} disabled={busy || !info?.valid || chosen.size === 0}>
            {busy ? "Writing…" : `Write ${chosen.size || ""} into the container`}
          </Button>
        </DialogActions>
      )}
    </Dialog>
  );
}

export const choosableCount = (s: SnapshotInfo | null) => (s ? s.changes.filter(writable).length : 0);
