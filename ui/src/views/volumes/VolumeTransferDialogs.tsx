/**
 * Volume backup to a file, restore from one, clone and copy to another engine. The backend streams the
 * volume's contents as a tar (services/volumexfer.py); copies are background jobs (volumecopy.py).
 */
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  LinearProgress,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ComputerIcon from "@mui/icons-material/Computer";
import CloudOutlinedIcon from "@mui/icons-material/CloudOutlined";
import UploadFileOutlinedIcon from "@mui/icons-material/UploadFileOutlined";
import BackupOutlinedIcon from "@mui/icons-material/BackupOutlined";
import SettingsBackupRestoreOutlinedIcon from "@mui/icons-material/SettingsBackupRestoreOutlined";
import FileCopyOutlinedIcon from "@mui/icons-material/FileCopyOutlined";
import DriveFileMoveOutlinedIcon from "@mui/icons-material/DriveFileMoveOutlined";
import { api, ApiError } from "../../api/ddclient";
import { downloadFromBackend, streamDownload, uploadToBackend, type DownloadState } from "../../api/download";
import { markJobSeen } from "../../api/notifications";
import { OtherCopies } from "../../components/OtherCopies";
import { useCopyJobs } from "../../hooks/useCopyJobs";
import { useFeedback } from "../../components/Feedback";
import { navigate } from "../../hooks/useRoute";
import { formatBytes } from "../../utils/format";
import { MONO } from "../../theme";
import type { EngineList } from "../engines/engineApi";

/** `autoRemove`: started with --rm, so stopping it would delete it; `swarm`: a service's, which Swarm would replace at once; `paused`: it would run afterwards. */
interface VolumeUser {
  id: string;
  name: string;
  autoRemove?: boolean;
  swarm?: boolean;
  paused?: boolean;
}

interface TransferInfo {
  protected: boolean;
  running: VolumeUser[];
  /** Only when asked for (`empty=1`). */
  empty?: boolean;
}

const q = encodeURIComponent;
const NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/;

function useTransferInfo(volume: string | null, open: boolean, empty = false) {
  const [info, setInfo] = useState<TransferInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setInfo(null);
    setError(null);
    if (!open || !volume) return;
    let gone = false;
    api
      .get<TransferInfo>(`/volumes/${q(volume)}/transfer${empty ? "?empty=1" : ""}`)
      .then((i) => !gone && setInfo(i))
      .catch((e) => !gone && setError((e as Error).message));
    return () => {
      gone = true;
    };
  }, [volume, open, empty]);
  return { info, error };
}

const canStop = (users: VolumeUser[]) => !users.some((u) => u.autoRemove || u.swarm || u.paused);
/** Whether "stop them meanwhile" is ticked at first: when containers use the volume and all of them can be stopped. */
const stopByDefault = (info: TransferInfo | null) => !!info?.running.length && canStop(info.running);

/** Why some of these can't be stopped, or nothing. */
function CantStop({ users }: { users: VolumeUser[] }) {
  const rm = users.filter((u) => u.autoRemove).map((u) => u.name);
  const swarm = users.filter((u) => u.swarm && !u.autoRemove).map((u) => u.name);
  const paused = users.filter((u) => u.paused && !u.autoRemove && !u.swarm).map((u) => u.name);
  if (!rm.length && !swarm.length && !paused.length) return null;
  return (
    <>
      {rm.length > 0 && (
        <>
          Not possible here: {rm.join(", ")} {rm.length === 1 ? "was" : "were"} started with <code>--rm</code>, so Docker would delete {rm.length === 1 ? "it" : "them"} and{" "}
          {rm.length === 1 ? "its" : "their"} unnamed volumes.{" "}
        </>
      )}
      {swarm.length > 0 && (
        <>
          {rm.length > 0 ? "Nor for" : "Not possible here:"} {swarm.join(", ")}
          {rm.length > 0 ? ": " : " "}
          {swarm.length === 1 ? "belongs to a Swarm service" : "belong to Swarm services"}, and Swarm would start another one at once. Scale the service to 0 first.{" "}
        </>
      )}
      {paused.length > 0 && (
        <>
          {rm.length + swarm.length > 0 ? "Nor for" : "Not possible here:"} {paused.join(", ")}
          {rm.length + swarm.length > 0 ? ": " : " "}
          {paused.length === 1 ? "is" : "are"} paused, and would run afterwards. Resume or stop {paused.length === 1 ? "it" : "them"} first.
        </>
      )}
    </>
  );
}

// Docker's archive has no place for them.
const LEFT_OUT = "Access control lists (ACLs) and extended attributes are left out, and the empty parts of sparse files take up space.";

/** The running (or paused) containers using the volume: a copy taken while they write may be inconsistent. */
function RunningUsers({ info, stop, setStop, what, disabled }: { info: TransferInfo | null; stop: boolean; setStop: (v: boolean) => void; what: string; disabled?: boolean }) {
  if (!info || info.running.length === 0) return null;
  const names = info.running.map((r) => r.name);
  return (
    <Alert severity="warning">
      {names.length === 1 ? <b>{names[0]}</b> : <>{names.length} containers</>} use{names.length === 1 ? "s" : ""} this volume. Data they write during the {what} may not
      be consistent in the result.
      {names.length > 1 && <Box sx={{ fontFamily: MONO, fontSize: 12, mt: 0.5 }}>{names.join(", ")}</Box>}
      <FormControlLabel
        sx={{ display: "flex", mt: 0.5 }}
        control={<Checkbox size="small" checked={stop} onChange={(e) => setStop(e.target.checked)} disabled={disabled || !canStop(info.running)} />}
        label={`Stop ${names.length === 1 ? "it" : "them"} during the ${what} and start ${names.length === 1 ? "it" : "them"} again afterwards`}
      />
      <CantStop users={info.running} />
    </Alert>
  );
}

// ---- backup ------------------------------------------------------------------------------------------

export function BackupDialog({ volume, size, onClose }: { volume: string | null; size?: number; onClose: () => void }) {
  const open = !!volume;
  const { info, error: infoError } = useTransferInfo(volume, open);
  const [stop, setStop] = useState(false);
  const [gzip, setGzip] = useState(true);
  const [busy, setBusy] = useState(false);
  const [download, setDownload] = useState<DownloadState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const shown = useRef(0); // which download this dialog shows: an earlier one goes on, and its failure is a notification

  useEffect(() => {
    shown.current++;
    setDownload(null);
    setError(null);
    setBusy(false);
  }, [volume]);
  const started = download?.state === "started" || download?.state === "done";
  const preparing = download?.state === "waiting" || download?.state === "preparing";
  useEffect(() => setStop(stopByDefault(info)), [info]);

  const filename = () => `${volume}-${new Date().toISOString().slice(0, 16).replace(/[-:]/g, "").replace("T", "-")}.tar${gzip ? ".gz" : ""}`;

  const start = async () => {
    if (!volume) return;
    const my = ++shown.current;
    setBusy(true);
    setError(null);
    setDownload(null);
    try {
      const link = await api.post<{ path: string; id: string }>(`/volumes/${q(volume)}/backup-link`, { gzip, stop });
      if (shown.current === my) setDownload({ state: "waiting", error: null });
      await streamDownload(link, (s) => shown.current === my && setDownload(s));
    } catch (e) {
      if (shown.current !== my) return;
      setDownload(null);
      setError((e as Error).message);
    } finally {
      if (shown.current === my) setBusy(false);
    }
  };

  // Where the host doesn't save a download from a frame: the old way, through memory.
  const throughMemory = async () => {
    if (!volume) return;
    setBusy(true);
    setError(null);
    try {
      await downloadFromBackend(`/volumes/${q(volume)}/backup?gzip=${gzip}&stop=${stop}`, filename());
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Back up volume</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ mt: 0.5 }}>
          <Box>
            <Typography variant="body2" color="text.secondary">
              Volume
            </Typography>
            <Typography sx={{ fontFamily: MONO, wordBreak: "break-all" }}>
              {volume}
              {size !== undefined && size >= 0 && (
                <Typography component="span" color="text.secondary">
                  {" "}
                  · {formatBytes(size)}
                </Typography>
              )}
            </Typography>
          </Box>
          <Typography variant="body2" color="text.secondary">
            Everything in the volume is saved to one file on your computer, with owners, permissions and links, as it streams. Restore it later into a new or empty volume,
            here or on another engine. {LEFT_OUT}
          </Typography>
          <FormControlLabel control={<Checkbox size="small" checked={gzip} onChange={(e) => setGzip(e.target.checked)} disabled={started || preparing} />} label="Compress (.tar.gz)" />
          <RunningUsers info={info} stop={stop} setStop={setStop} what="backup" disabled={started || preparing} />
          {preparing && (
            <Alert severity="info" icon={<CircularProgress size={18} />}>
              Preparing… {stop && info?.running.length ? "The containers are stopped first. " : ""}You can close this: Pierside tells you if it fails.
            </Alert>
          )}
          {(started || download?.state === "failed") && (
            <Alert severity={started ? "success" : "error"}>
              {started ? (
                <>
                  {download?.state === "done" ? "The whole volume was sent" : "The download has started"} and is saved where your downloads go.{" "}
                  {download?.state === "started" && stop && info?.running.length ? "The stopped containers start again when it has finished. " : ""}
                </>
              ) : (
                `The backup failed: ${download?.error}`
              )}
              <Box component="span" sx={{ display: "block", mt: 0.5 }}>
                Nothing arrived?{" "}
                <Button size="small" onClick={() => void throughMemory()} disabled={busy} sx={{ p: 0, minWidth: 0, verticalAlign: "baseline" }}>
                  Download it in one piece instead
                </Button>{" "}
                (held in memory until complete: for smaller volumes).
              </Box>
            </Alert>
          )}
          {(error || infoError) && <Alert severity="error">{error || infoError}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={onClose}>
          {started || preparing || download?.state === "failed" ? "Close" : "Cancel"}
        </Button>
        {!started && (
          <Button variant="contained" onClick={() => void start()} disabled={busy || preparing || !info || info.protected} startIcon={busy ? <CircularProgress size={14} /> : undefined}>
            {download?.state === "failed" ? "Try again" : "Back up"}
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

// ---- restore -----------------------------------------------------------------------------------------

/** "db-data-20261208-1412.tar.gz" → "db-data". */
function nameFromFile(file: string): string {
  const base = file.replace(/\.(tar\.gz|tgz|tar)$/i, "").replace(/-\d{8}-\d{4}$/, "");
  const clean = base.replace(/[^a-zA-Z0-9_.-]/g, "-").replace(/^[^a-zA-Z0-9]+/, "");
  return clean || "restored";
}

/**
 * `into`: restore into this existing volume; null: into a new volume (named in the dialog).
 * `open` separate from `into` so the dialog can be opened for a new volume.
 */
export function RestoreDialog({ open, into, onClose, onDone }: { open: boolean; into: string | null; onClose: () => void; onDone: (volume: string) => void }) {
  const { toast, confirm } = useFeedback();
  const { info, error: infoError } = useTransferInfo(into, open, true);
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [stop, setStop] = useState(false);
  const [sent, setSent] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const abort = useRef<AbortController | null>(null);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setFile(null);
    setName("");
    setSent(null);
    setError(null);
  }, [open, into]);
  useEffect(() => setStop(stopByDefault(info)), [info]);

  const target = into ?? name.trim();
  const validName = into !== null || NAME_RE.test(name.trim());
  const uploading = sent !== null;

  const send = async (replace: boolean): Promise<void> => {
    if (!file) return;
    const ctl = new AbortController();
    abort.current = ctl;
    let arrived = 0;
    const ref = crypto.getRandomValues(new Uint32Array(3)).join("-");
    setSent(0);
    setError(null);
    try {
      const params = `volume=${q(target)}&create=${into === null}&replace=${replace}&stop=${stop}&ref=${ref}`;
      await uploadToBackend(`/volumes/restore?${params}`, file, (n) => setSent((arrived = n)), ctl.signal);
      markJobSeen(`volumerestore:${ref}`);
      toast("success", `${file.name} restored into ${target}`);
      onDone(target);
      onClose();
    } catch (e) {
      if ((e as Error).name === "AbortError") {
        // All of it sent: the backend goes on to the end, and doesn't notice that nobody waits.
        if (arrived >= file.size) setError(`The whole backup had arrived already, so ${target} is still being restored.`);
        else setError(into === null ? "Cancelled. The new volume was removed." : "Cancelled. The volume's contents are as they were.");
        return;
      }
      const detail = e instanceof ApiError ? (e.detail as { needsReplace?: boolean } | undefined) : undefined;
      if (detail?.needsReplace && !replace) {
        setSent(null);
        if (await askReplace()) return await send(true);
        return;
      }
      markJobSeen(`volumerestore:${ref}`);
      setError((e as Error).message);
    } finally {
      abort.current = null;
      setSent(null);
    }
  };

  const askReplace = () =>
    confirm({
      title: `Replace the contents of ${target}?`,
      message: `${target} has data in it. It is deleted once the whole backup has been unpacked beside it; if that fails, nothing changes. The volume needs room for both meanwhile.`,
      confirmLabel: "Replace",
      destructive: true,
    });

  const start = async () => {
    if (into !== null && info?.empty === false && !(await askReplace())) return;
    await send(into !== null && info?.empty === false);
  };

  return (
    <Dialog open={open} onClose={uploading ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{into ? "Restore into volume" : "Restore a volume from a backup"}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ mt: 0.5 }}>
          <input
            ref={input}
            type="file"
            accept=".tar,.gz,.tgz,application/gzip,application/x-tar"
            hidden
            onChange={(e) => {
              const f = e.target.files?.[0] ?? null;
              e.target.value = "";
              setFile(f);
              if (f && into === null) setName(nameFromFile(f.name));
            }}
          />
          <Stack direction="row" spacing={1.5} alignItems="center">
            <Button variant="outlined" startIcon={<UploadFileOutlinedIcon />} onClick={() => input.current?.click()} disabled={uploading}>
              Choose file…
            </Button>
            <Typography sx={{ fontFamily: file ? MONO : undefined, minWidth: 0, wordBreak: "break-all" }} color={file ? "text.primary" : "text.secondary"}>
              {file ? `${file.name} · ${formatBytes(file.size)}` : "A .tar.gz or .tar backup"}
            </Typography>
          </Stack>
          {into === null ? (
            <TextField
              label="New volume"
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={uploading}
              error={name !== "" && !validName}
              helperText={name !== "" && !validName ? "Use letters, digits, '_', '.', '-' (must start with a letter or digit)" : " "}
            />
          ) : (
            <Box>
              <Typography variant="body2" color="text.secondary">
                Into
              </Typography>
              <Typography sx={{ fontFamily: MONO, wordBreak: "break-all" }}>{into}</Typography>
              {info?.empty === false && (
                <Alert severity="warning" sx={{ mt: 1 }}>
                  This volume has data in it. It's deleted after the whole backup has been unpacked beside it.
                </Alert>
              )}
            </Box>
          )}
          <RunningUsers info={info} stop={stop} setStop={setStop} what="restore" disabled={uploading} />
          {uploading && file && (
            <Box>
              <Typography variant="body2" sx={{ mb: 0.75 }}>
                Restoring… <b>{formatBytes(sent)}</b> of {formatBytes(file.size)}
              </Typography>
              <LinearProgress variant="determinate" value={file.size ? Math.min(100, (sent! / file.size) * 100) : 0} />
            </Box>
          )}
          {(error || infoError) && <Alert severity="error">{error || infoError}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {uploading ? (
          <Button variant="outlined" color="error" onClick={() => abort.current?.abort()}>
            Cancel restore
          </Button>
        ) : (
          <>
            <Button variant="outlined" onClick={onClose}>
              Cancel
            </Button>
            <Button variant="contained" onClick={() => void start()} disabled={!file || !target || !validName || (into !== null && (!info || info.protected))}>
              Restore
            </Button>
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}

// ---- clone / copy to another engine ------------------------------------------------------------------

interface VolumeCopyJob {
  id: string;
  volume: string;
  source: string;
  target: string;
  targetName: string;
  name: string;
  state: "running" | "done" | "error" | "cancelled";
  cancelling?: boolean;
  phase: "connecting" | "preparing" | "stopping" | "transferring" | "replacing" | "starting";
  bytes: number;
  total: number | null;
  error: string | null;
  /** With an error: the running containers that use the target volume; the copy needs them stopped. */
  inUse?: VolumeUser[];
  elapsed?: number;
}

const PHASE: Record<VolumeCopyJob["phase"], string> = {
  connecting: "Connecting…",
  preparing: "Preparing…",
  stopping: "Stopping the containers using it…",
  transferring: "Copying…",
  replacing: "Replacing the target's old contents…",
  starting: "Starting the containers again…",
};

export function CopyVolumeDialog({
  volume,
  size,
  clone,
  open,
  onClose,
  onDone,
}: {
  volume: string | null;
  size?: number;
  /** Opened as "Clone": the engine you're on is preselected. */
  clone: boolean;
  open: boolean;
  onClose: () => void;
  onDone: () => void;
}) {
  const { toast } = useFeedback();
  const [engines, setEngines] = useState<EngineList | null>(null);
  const [target, setTarget] = useState("");
  const [name, setName] = useState("");
  const [stop, setStop] = useState(false);
  const [replace, setReplace] = useState(false);
  const [jobId, setJobId] = useState<string | null>(null); // the copy this opening of the dialog shows
  const [error, setError] = useState<string | null>(null);
  const shownRef = useRef<string | null>(null);
  shownRef.current = open ? jobId : null;

  // Each copy is followed to its end; one the dialog doesn't show then is reported as a toast.
  const { jobs, put, cancel, lost } = useCopyJobs<VolumeCopyJob>("/volumes/copy", (j) => {
    if (j.state === "done") onDone();
    // The backend kept the result in the notification center: read when the dialog showed it.
    if (shownRef.current === j.id) markJobSeen(`volumecopy:${j.id}`);
    else if (j.state === "done") toast("success", `${j.volume} copied to ${j.name} on ${j.targetName}`, { keep: false });
    else if (j.state === "error") toast("error", `Copying ${j.volume} to ${j.targetName} failed: ${j.error}`, { keep: false });
  });
  const job = jobs.find((j) => j.id === jobId) ?? null;
  const elsewhere = jobs.filter((j) => j.state === "running" && j.id !== jobId);
  const running = job?.state === "running";
  const { info, error: infoError } = useTransferInfo(running ? null : volume, open);
  const starting = useRef(false); // one copy per click, also when two come before the first answer

  const defaultName = (engineId: string, list: EngineList | null) => {
    const active = list?.engines.find((e) => e.active)?.id;
    return engineId === active ? `${volume}-copy` : (volume ?? "");
  };

  useEffect(() => {
    if (!open) return;
    // The form is always the opened volume's: never the target, name or "replace" chosen for another one.
    setError(null);
    setReplace(false);
    setJobId(jobs.find((j) => j.state === "running" && j.volume === volume)?.id ?? null);
    api
      .get<EngineList>("/engines")
      .then((l) => {
        setEngines(l);
        const active = l.engines.find((e) => e.active);
        const other = l.engines.find((e) => !e.active);
        const t = clone || !other ? (active?.id ?? "") : other.id;
        setTarget(t);
        setName(defaultName(t, l));
      })
      .catch((e) => setError((e as Error).message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, volume, clone]);
  useEffect(() => setStop(stopByDefault(info)), [info]);

  const start = async (stopTarget = false) => {
    if (!volume || !target || starting.current) return;
    starting.current = true;
    setError(null);
    try {
      const j = await api.post<VolumeCopyJob>("/volumes/copy", { volume, target, name: name.trim(), stop, replace, stopTarget, size: size !== undefined && size > 0 ? size : null });
      put(j);
      setJobId(j.id);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      starting.current = false;
    }
  };

  const activeId = engines?.engines.find((e) => e.active)?.id;
  const isClone = target === activeId;
  const validName = NAME_RE.test(name.trim()) && !(isClone && name.trim() === volume);
  const percent = job?.total ? Math.min(99, (job.bytes / job.total) * 100) : null;

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{isClone ? "Clone volume" : "Copy volume to another engine"}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ mt: 0.5 }}>
          <Box>
            <Typography variant="body2" color="text.secondary">
              Volume
            </Typography>
            <Typography sx={{ fontFamily: MONO, wordBreak: "break-all" }}>
              {volume}
              {!running && size !== undefined && size >= 0 && (
                <Typography component="span" color="text.secondary">
                  {" "}
                  · {formatBytes(size)}
                </Typography>
              )}
            </Typography>
          </Box>
          <TextField
            select
            label="Copy to"
            value={engines ? (running ? job.target : target) : ""}
            onChange={(e) => {
              const t = e.target.value;
              if (name === defaultName(target, engines)) setName(defaultName(t, engines));
              setTarget(t);
            }}
            disabled={running || !engines}
          >
            {(engines?.engines ?? []).map((e) => (
              <MenuItem key={e.id} value={e.id}>
                <Stack direction="row" spacing={1} alignItems="center">
                  {e.type === "ssh" ? <CloudOutlinedIcon fontSize="small" /> : <ComputerIcon fontSize="small" />}
                  <span>{e.name}</span>
                  <Typography variant="body2" color="text.secondary">
                    {e.active ? "this engine (clone)" : e.type === "ssh" ? `${e.user}@${e.host}` : ""}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>
          {engines && engines.engines.length === 1 && !clone && (
            <Alert
              severity="info"
              action={
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => {
                    onClose();
                    navigate("engines");
                  }}
                >
                  Engines
                </Button>
              }
            >
              There's no other engine to copy to. Add a remote engine over SSH first, or clone the volume here.
            </Alert>
          )}
          <TextField
            label="Volume name there"
            value={running ? job.name : name}
            onChange={(e) => setName(e.target.value)}
            disabled={running}
            error={name !== "" && !validName}
            helperText={name !== "" && !validName ? (isClone && name.trim() === volume ? "A clone needs a name of its own" : "Use letters, digits, '_', '.', '-' (must start with a letter or digit)") : "A new volume, or an empty one with this name"}
          />
          <FormControlLabel
            control={<Checkbox size="small" checked={replace} onChange={(e) => setReplace(e.target.checked)} disabled={running} />}
            label="If a volume with this name has data in it, replace its contents"
          />
          {!running && <RunningUsers info={info} stop={stop} setStop={setStop} what="copy" />}
          <Typography variant="body2" color="text.secondary">
            The volume's contents are streamed {isClone ? "into the new volume" : "from the engine you're on straight into the target"}, with owners, permissions and links. Nothing is stored in
            between. {LEFT_OUT}
          </Typography>
          {job && (
            <Box>
              {running && (
                <>
                  <Typography variant="body2" sx={{ mb: 0.75 }}>
                    {job.cancelling ? "Cancelling…" : PHASE[job.phase]} {job.bytes > 0 && <b>{formatBytes(job.bytes)}</b>}
                    {job.bytes > 0 && job.total ? ` of about ${formatBytes(job.total)}` : ""}
                  </Typography>
                  {percent !== null && job.phase === "transferring" ? <LinearProgress variant="determinate" value={percent} /> : <LinearProgress />}
                </>
              )}
              {job.state === "done" && (
                <Alert severity="success">
                  {job.source === job.target ? "Cloned" : `Copied to ${job.targetName}`} as <b>{job.name}</b>: {formatBytes(job.bytes)} in {job.elapsed}s.
                </Alert>
              )}
              {job.state === "error" && (
                <Alert
                  severity={job.inUse?.length ? "warning" : "error"}
                  action={
                    job.inUse?.length && canStop(job.inUse) ? (
                      <Button color="inherit" size="small" sx={{ whiteSpace: "nowrap" }} onClick={() => void start(true)} disabled={!validName || !info}>
                        Stop {job.inUse.length === 1 ? "it" : "them"} meanwhile
                      </Button>
                    ) : undefined
                  }
                >
                  {job.error}
                  {job.inUse && !canStop(job.inUse) && (
                    <Box sx={{ mt: 0.5 }}>
                      <CantStop users={job.inUse} />
                    </Box>
                  )}
                </Alert>
              )}
              {job.state === "cancelled" && <Alert severity="info">Copy cancelled. A volume it had created was removed.</Alert>}
            </Box>
          )}
          <OtherCopies jobs={elsewhere.map((j) => ({ id: j.id, text: `${j.volume} to ${j.name} on ${j.targetName}`, bytes: j.bytes, cancelling: j.cancelling }))} onCancel={cancel} lost={lost} />
          {(error || infoError) && <Alert severity="error">{error || infoError}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {running ? (
          <>
            <Button variant="outlined" color="error" onClick={() => job && cancel(job.id)} disabled={job.cancelling}>
              {job.cancelling ? "Cancelling…" : "Cancel copy"}
            </Button>
            <Button variant="outlined" onClick={onClose}>
              Continue in background
            </Button>
          </>
        ) : (
          <>
            <Button variant="outlined" onClick={onClose}>
              {job?.state === "done" ? "Close" : "Cancel"}
            </Button>
            {job?.state !== "done" && (
              <Button variant="contained" onClick={() => void start()} disabled={!target || !volume || !validName || !info || info.protected} startIcon={!engines ? <CircularProgress size={14} /> : undefined}>
                {isClone ? "Clone" : "Copy"}
              </Button>
            )}
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}

// ---- one hook for the views --------------------------------------------------------------------------

export type TransferKind = "backup" | "restore" | "clone" | "copy";

/** The ⋮ menu entries of a volume (list row and detail header). */
export const TRANSFER_ITEMS: { kind: TransferKind; label: string; icon: JSX.Element }[] = [
  { kind: "backup", label: "Back up to file", icon: <BackupOutlinedIcon fontSize="small" /> },
  { kind: "restore", label: "Restore from backup…", icon: <SettingsBackupRestoreOutlinedIcon fontSize="small" /> },
  { kind: "clone", label: "Clone", icon: <FileCopyOutlinedIcon fontSize="small" /> },
  { kind: "copy", label: "Copy to another engine…", icon: <DriveFileMoveOutlinedIcon fontSize="small" /> },
];

/** The four actions and their dialogs (the copy dialog stays mounted so a copy left running is followed). */
export function useVolumeTransfers(onChanged: () => void) {
  const [backup, setBackup] = useState<{ volume: string; size?: number } | null>(null);
  const [restore, setRestore] = useState<{ into: string | null } | null>(null);
  const [copy, setCopy] = useState<{ volume: string; size?: number; clone: boolean } | null>(null);
  const [copyOpen, setCopyOpen] = useState(false);

  const open = (kind: TransferKind, volume: string | null, size?: number) => {
    if (kind === "backup" && volume) setBackup({ volume, size });
    else if (kind === "restore") setRestore({ into: volume });
    else if (volume) {
      setCopy({ volume, size, clone: kind === "clone" });
      setCopyOpen(true);
    }
  };

  const dialogs = (
    <>
      <BackupDialog volume={backup?.volume ?? null} size={backup?.size} onClose={() => setBackup(null)} />
      <RestoreDialog open={!!restore} into={restore?.into ?? null} onClose={() => setRestore(null)} onDone={onChanged} />
      <CopyVolumeDialog volume={copy?.volume ?? null} size={copy?.size} clone={copy?.clone ?? false} open={copyOpen} onClose={() => setCopyOpen(false)} onDone={onChanged} />
    </>
  );
  return { open, dialogs };
}
