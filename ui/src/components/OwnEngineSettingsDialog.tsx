/**
 * About → Pierside's engine → Settings: the own engine's daemon.json (a form for the usual settings,
 * or the whole file as JSON), its address pool, compacting its disk, and WSL's memory / CPU limits
 * (shown only: .wslconfig applies to every WSL distro), and using it from a terminal (the docker context
 * `pierside`, cli_context.rs; `CliContextPrompt` offers to switch to it once). The app does the work (own_engine.rs); when
 * it runs on this engine a restart or a compaction goes through the start screen, and
 * `OwnEngineResult` says how it ended once the UI is back.
 */
import { lazy, ReactNode, Suspense, useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  LinearProgress,
  Link,
  MenuItem,
  Snackbar,
  Stack,
  Switch,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import { api, openExternal } from "../api/ddclient";
import { host } from "../host";
import { dropEdits, mayLeave } from "../api/unsaved";
import type { CliContextStatus, OwnEngineOutcome, OwnEngineSettings } from "../host/types";
import { useEngine } from "../hooks/useEngine";
import { copyText, formatBytes } from "../utils/format";
import { useFeedback } from "./Feedback";

const CodeEditor = lazy(() => import("./CodeEditor").then((m) => ({ default: m.CodeEditor })));

const WSLCONFIG_DOCS = "https://learn.microsoft.com/windows/wsl/wsl-config#wslconfig";
/** With these, Pierside's own page or a clean stop wouldn't work, or the containers would seem gone (own_engine.rs HARMFUL_KEYS, DATA_ROOT). */
const REFUSED = ["userland-proxy", "userland-proxy-path", "ip-forward", "live-restore", "data-root"];
/** Set by Pierside as dockerd's flags (own_engine.rs LOCKED_KEYS). */
const LOCKED = ["iptables", "ip6tables", "bridge", "bip", "fixed-cidr", "default-address-pools", "labels", "shutdown-timeout", "hosts", "pidfile"];
const LOG_DRIVERS = ["json-file", "local", "none", "syslog", "journald", "gelf", "fluentd", "awslogs", "splunk", "gcplogs", "logentries"];

// The log limits only the drivers that write files know; the others refuse them (own_engine.rs check_log_opts).
const FILE_LIMITS = ["max-size", "max-file", "compress"];
const keepsFiles = (driver: string) => driver === "" || driver === "json-file" || driver === "local";

type Daemon = Record<string, unknown>;

function parse(text: string): Daemon | null {
  try {
    const v = JSON.parse(text);
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Daemon) : null;
  } catch {
    return null;
  }
}

const show = (d: Daemon) => JSON.stringify(d, null, 2) + "\n";
const lines = (v: unknown) => (Array.isArray(v) ? v.filter((x) => typeof x === "string").join("\n") : "");
const same = (a: string, b: string) => {
  const pa = parse(a);
  const pb = parse(b);
  return pa && pb ? JSON.stringify(pa) === JSON.stringify(pb) : a.trim() === b.trim();
};

type ToastSeverity = Parameters<ReturnType<typeof useFeedback>["toast"]>[0];

/** What the UI says about an outcome. */
export function outcomeText(o: OwnEngineOutcome): [ToastSeverity, string] {
  switch (o.kind) {
    case "applied":
      return ["success", `Pierside's engine restarted with the new settings${o.pool ? ` (address pool ${o.pool})` : ""}`];
    case "undone":
      return ["success", "The earlier settings of Pierside's engine are back."];
    case "reverted":
      return ["error", `Pierside's engine didn't start with the new settings, so the earlier ones are back: ${o.error}`];
    case "failed":
      return ["error", `Pierside's engine didn't start: ${o.error}`];
    case "compacted":
      return o.after < o.before
        ? ["success", `Pierside's engine's disk was compacted from ${formatBytes(o.before)} to ${formatBytes(o.after)}`]
        : ["info", `Pierside's engine's disk was compacted, but there was nothing to give back (${formatBytes(o.after)})`];
    case "compactRefused":
      return ["warning", "Nothing was compacted: Windows' permission was refused."];
    case "compactInUse":
      return [
        "warning",
        "Nothing was compacted: WSL still had the engine's disk open. Try again with \"Shut down WSL first\" (Settings → Disk), which stops every WSL distro.",
      ];
    case "compactFailed":
      return ["error", `Compacting the engine's disk failed: ${o.error}`];
  }
}

/** Says how a restart or compaction through the start screen ended, once the UI is back (Layout). */
export function OwnEngineResult() {
  const { toast } = useFeedback();
  useEffect(() => {
    const take = host.ownEngine?.takeResult;
    if (!take) return;
    void take().then(
      (o) => {
        if (o) toast(...outcomeText(o));
      },
      () => undefined,
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}

const DISCARD = { title: "Discard changes?", message: "Your changes to the Docker daemon settings haven't been applied.", confirmLabel: "Discard", destructive: true };

export function OwnEngineSettingsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const own = host.ownEngine!;
  const { toast, confirm } = useFeedback();
  const [tab, setTab] = useState(0);
  const [s, setS] = useState<OwnEngineSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The app runs on this engine: changes restart it now, through the start screen.
  const [inUse, setInUse] = useState(false);

  const [dirty, setDirty] = useState(false); // the Docker daemon tab has changes not applied
  const dismiss = async () => {
    if (dirty && !(await confirm(DISCARD))) return;
    onClose();
  };

  const load = () => {
    setLoadError(null);
    own.settings().then(setS, (e) => setLoadError(String((e as Error)?.message ?? e)));
  };
  useEffect(() => {
    if (!open) return;
    setS(null);
    setTab(0);
    load();
    void host.dockerPrefix?.().then((p) => setInUse(p[0] === "wsl.exe" && p[2] === "pierside-engine"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  return (
    <Dialog open={open} onClose={busy ? undefined : () => void dismiss()} maxWidth="md" fullWidth>
      <DialogTitle>Pierside's engine: settings</DialogTitle>
      <Tabs value={tab} onChange={(_, v) => setTab(v)} sx={{ px: 3, borderBottom: 1, borderColor: "divider" }}>
        <Tab label="Docker daemon" />
        <Tab label="Disk" />
        <Tab label="Resources" />
        {host.cliContext && <Tab label="Terminal" />}
      </Tabs>
      <DialogContent sx={{ minHeight: 420 }}>
        {tab < 3 && loadError && <Alert severity="error">Couldn't read the engine's settings: {loadError}</Alert>}
        {tab < 3 && !s && !loadError && <LinearProgress sx={{ mt: 2 }} />}
        {/* Stays when another tab is shown: it holds what was typed. */}
        {s && (
          <Box hidden={tab !== 0}>
            <DaemonTab s={s} inUse={inUse} busy={busy} setBusy={setBusy} setDirty={setDirty} onClose={onClose} toast={toast} confirm={confirm} />
          </Box>
        )}
        {s && tab === 1 && <DiskTab s={s} dirty={dirty} inUse={inUse} busy={busy} setBusy={setBusy} reload={load} toast={toast} confirm={confirm} />}
        {s && tab === 2 && <ResourcesTab s={s} toast={toast} />}
        {tab === 3 && <TerminalTab inUse={inUse} toast={toast} />}
      </DialogContent>
      <DialogActions>
        <Button onClick={() => void dismiss()} disabled={busy}>
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}

type Feedback = ReturnType<typeof useFeedback>;

function DaemonTab({
  s,
  inUse,
  busy,
  setBusy,
  setDirty,
  onClose,
  toast,
  confirm,
}: {
  s: OwnEngineSettings;
  inUse: boolean;
  busy: boolean;
  setBusy: (b: boolean) => void;
  setDirty: (d: boolean) => void;
  onClose: () => void;
  toast: Feedback["toast"];
  confirm: Feedback["confirm"];
}) {
  const original = useMemo(() => (parse(s.daemonText) ? show(parse(s.daemonText)!) : s.daemonText + "\n"), [s.daemonText]);
  const [text, setText] = useState(original);
  const [asJson, setAsJson] = useState(() => parse(s.daemonText) === null);
  const [pool, setPool] = useState(s.pool ?? "");
  const [error, setError] = useState<string | null>(null);
  const obj = parse(text);
  // The lists as typed (empty lines kept while typing), written to the object without them.
  const [mirrors, setMirrors] = useState("");
  const [insecure, setInsecure] = useState("");
  useEffect(() => {
    if (asJson) return;
    setMirrors(lines(obj?.["registry-mirrors"]));
    setInsecure(lines(obj?.["insecure-registries"]));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [asJson]);

  const change = (f: (d: Daemon) => void) => {
    const d = { ...(obj ?? {}) };
    f(d);
    setText(show(d));
  };
  const setList = (key: string, raw: string) =>
    change((d) => {
      const v = raw
        .split("\n")
        .map((l) => l.trim())
        .filter(Boolean);
      if (v.length) d[key] = v;
      else delete d[key];
    });
  const logOpts = (obj?.["log-opts"] && typeof obj["log-opts"] === "object" ? obj["log-opts"] : {}) as Record<string, string>;
  const setLogOpt = (key: string, value: string) =>
    change((d) => {
      const o = { ...logOpts };
      if (value.trim()) o[key] = value.trim();
      else delete o[key];
      if (Object.keys(o).length) d["log-opts"] = o;
      else delete d["log-opts"];
    });
  const driver = typeof obj?.["log-driver"] === "string" ? (obj["log-driver"] as string) : "";
  const drivers = driver && !LOG_DRIVERS.includes(driver) ? [...LOG_DRIVERS, driver] : LOG_DRIVERS;

  const poolChanged = pool.trim() !== (s.pool ?? "") && pool.trim() !== "";
  const changed = !same(text, original) || poolChanged;
  useEffect(() => {
    setDirty(changed);
    return () => setDirty(false);
  }, [changed, setDirty]);
  const networks = s.networks ?? [];
  const poolLocked = !s.running || networks.length > 0;

  const apply = async (daemon: string, newPool: string | null, reset = false) => {
    setError(null);
    if (inUse) {
      const ok = await confirm({
        title: reset ? "Reset and restart Pierside's engine?" : "Restart Pierside's engine?",
        message:
          "Its containers stop and start again by their restart policies, and Pierside shows its start screen until the engine is back. If the engine doesn't start with the new settings, the earlier ones are put back.",
        confirmLabel: "Restart",
      });
      if (!ok || !(await mayLeave())) return;
    }
    setBusy(true);
    try {
      const r = await host.ownEngine!.apply(daemon, newPool);
      if (r === "saved") {
        toast("success", "Saved: Pierside's engine uses the new settings from its next start");
        onClose();
      } else dropEdits(); // the window goes to the start screen
    } catch (e) {
      setError(String((e as Error)?.message ?? e));
    } finally {
      setBusy(false);
    }
  };
  const reset = async () => {
    const ok = await confirm({
      title: "Reset the engine's settings?",
      message: "The engine's daemon.json becomes empty, so dockerd uses its defaults (with Pierside's own settings). The address pool stays.",
      confirmLabel: "Reset",
      destructive: true,
    });
    if (ok) await apply("{}\n", null, true);
  };

  return (
    <Stack spacing={2} sx={{ mt: 1 }}>
      <Stack direction="row" alignItems="center">
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          Docker's own settings for this engine (its daemon.json). {inUse ? "Applying them restarts the engine." : "They apply at the engine's next start."}
        </Typography>
        <FormControlLabel control={<Switch size="small" checked={asJson} onChange={(e) => setAsJson(e.target.checked)} disabled={asJson && !obj} />} label="Edit as JSON" />
      </Stack>
      {asJson ? (
        <Box sx={{ height: 280, border: 1, borderColor: "divider", borderRadius: 1, overflow: "hidden" }}>
          <Suspense fallback={<LinearProgress />}>
            <CodeEditor path="daemon.json" language="json" value={text} readOnly={busy} wrap onChange={setText} />
          </Suspense>
        </Box>
      ) : (
        <>
          <TextField
            label="Registry mirrors"
            multiline
            minRows={2}
            size="small"
            value={mirrors}
            disabled={busy}
            onChange={(e) => {
              setMirrors(e.target.value);
              setList("registry-mirrors", e.target.value);
            }}
            placeholder="https://mirror.gcr.io"
            helperText="One address a line. Used for Docker Hub images only, tried before Docker Hub itself."
          />
          <TextField
            label="Insecure registries"
            multiline
            minRows={2}
            size="small"
            value={insecure}
            disabled={busy}
            onChange={(e) => {
              setInsecure(e.target.value);
              setList("insecure-registries", e.target.value);
            }}
            placeholder="registry.local:5000"
            helperText="One a line: a host (with its port) or a network (10.0.0.0/8). The engine talks to them over plain HTTP or with certificates it doesn't check."
          />
          <Stack direction="row" spacing={2}>
            <TextField
              select
              label="Log driver"
              size="small"
              sx={{ minWidth: 200 }}
              value={driver}
              disabled={busy}
              onChange={(e) =>
                change((d) => {
                  if (e.target.value) d["log-driver"] = e.target.value;
                  else delete d["log-driver"];
                  // The limits below go with their fields: dockerd doesn't start with a limit the driver doesn't know.
                  if (!keepsFiles(e.target.value) && d["log-opts"] && typeof d["log-opts"] === "object") {
                    const o = { ...(d["log-opts"] as Record<string, unknown>) };
                    for (const k of FILE_LIMITS) delete o[k];
                    if (Object.keys(o).length) d["log-opts"] = o;
                    else delete d["log-opts"];
                  }
                })
              }
            >
              <MenuItem value="">Default (json-file)</MenuItem>
              {drivers.map((d) => (
                <MenuItem key={d} value={d}>
                  {d}
                </MenuItem>
              ))}
            </TextField>
            {keepsFiles(driver) && (
              <>
                <TextField
                  label="Max size of a log file"
                  size="small"
                  value={logOpts["max-size"] ?? ""}
                  disabled={busy}
                  placeholder={driver === "local" ? "20m" : "no limit"}
                  onChange={(e) => setLogOpt("max-size", e.target.value)}
                />
                <TextField
                  label="Files kept"
                  size="small"
                  value={logOpts["max-file"] ?? ""}
                  disabled={busy}
                  placeholder={driver === "local" ? "5" : "1"}
                  onChange={(e) => setLogOpt("max-file", e.target.value)}
                />
              </>
            )}
          </Stack>
          <Typography variant="caption" color="text.secondary">
            A new log driver or log limit applies to containers created afterwards. Other settings: Edit as JSON.
          </Typography>
        </>
      )}
      <TextField
        label="Address pool"
        size="small"
        value={pool}
        disabled={busy || poolLocked}
        onChange={(e) => setPool(e.target.value)}
        placeholder="10.213.0.0/16"
        helperText={
          !s.running
            ? "The engine isn't running: start it (use it in Pierside) to change its address pool, since Pierside checks its networks first."
            : networks.length
              ? `To change it, remove the engine's own networks first (${networks.join(", ")}): their addresses come from the current pool.`
              : "Where the engine's networks get their addresses: a private a.b.0.0/16 that no network of this computer (a VPN, the local network) uses."
        }
      />
      <Typography variant="caption" color="text.secondary">
        Pierside sets {LOCKED.join(", ")} itself (the engine's network rules depend on them), so they can't be in this file. It also refuses {REFUSED.join(", ")}, with which Pierside or the engine's containers wouldn't work.
      </Typography>
      {error && <Alert severity="error">{error}</Alert>}
      <Stack direction="row" spacing={1} justifyContent="flex-end">
        <Button color="error" disabled={busy || same(original, "{}")} onClick={() => void reset()}>
          Reset to defaults
        </Button>
        <Button variant="contained" disabled={busy || !changed || (asJson && !obj)} onClick={() => void apply(text, poolChanged ? pool.trim() : null)}>
          {inUse ? "Apply and restart" : "Save"}
        </Button>
      </Stack>
      {busy && <LinearProgress />}
    </Stack>
  );
}

function DiskTab({
  s,
  dirty,
  inUse,
  busy,
  setBusy,
  reload,
  toast,
  confirm,
}: {
  s: OwnEngineSettings;
  dirty: boolean;
  inUse: boolean;
  busy: boolean;
  setBusy: (b: boolean) => void;
  reload: () => void;
  toast: Feedback["toast"];
  confirm: Feedback["confirm"];
}) {
  const { engine } = useEngine();
  // The clean-up goes through the backend, to its active engine: only when that is this one.
  const canClean = inUse && engine?.engine?.type === "local";
  const [buildCache, setBuildCache] = useState(true);
  const [dangling, setDangling] = useState(true);
  const [stopped, setStopped] = useState(false);
  const [shutdownWsl, setShutdownWsl] = useState(false);
  const [step, setStep] = useState<string | null>(null);
  const free = s.vhdxBytes !== null && s.usedBytes !== null ? Math.max(0, s.vhdxBytes - s.usedBytes) : null;

  const compact = async () => {
    const ok = await confirm({
      title: "Compact the engine's disk?",
      message: (
        <>
          Windows asks for permission (the compaction runs Windows' own diskpart as administrator). The engine stops meanwhile
          {inUse ? ", its containers too (they start again by their restart policies), and Pierside shows its start screen" : ""}. This can take a few minutes for a large disk.
        </>
      ),
      warning: shutdownWsl ? "Shut down WSL first: every WSL distro stops, Docker Desktop's and Rancher Desktop's too, with their containers." : undefined,
      confirmLabel: "Compact",
    });
    if (!ok) return;
    // With the app on this engine the window goes to the start screen, and what was typed with it.
    if (inUse && dirty && !(await confirm(DISCARD))) return;
    if (inUse && !(await mayLeave())) return;
    setBusy(true);
    try {
      if (canClean) {
        const steps: [boolean, string, string][] = [
          [stopped, "Removing stopped containers", "/system/prune/containers"],
          [dangling, "Removing untagged images", "/images/prune?mode=dangling"],
          [buildCache, "Clearing the build cache", "/system/prune/buildCache"],
        ];
        for (const [on, label, url] of steps) {
          if (!on) continue;
          setStep(label);
          await api.post(url);
        }
      }
      setStep("Compacting");
      const o = await host.ownEngine!.compact(shutdownWsl);
      if (o) {
        toast(...outcomeText(o));
        reload();
      } else dropEdits(); // the window goes to the start screen
    } catch (e) {
      toast("error", `Couldn't compact the engine's disk: ${String((e as Error)?.message ?? e)}`);
    } finally {
      setStep(null);
      setBusy(false);
    }
  };

  return (
    <Stack spacing={2} sx={{ mt: 1 }}>
      <Typography variant="body2" color="text.secondary">
        The engine keeps everything on one virtual disk (ext4.vhdx). It grows with images, containers, volumes and the build cache, and doesn't shrink by itself when they're deleted: compacting gives the free space back to Windows.
      </Typography>
      <Fact label="Disk on Windows" value={formatBytes(s.vhdxBytes)} />
      <Fact label="Used inside the engine" value={formatBytes(s.usedBytes)} />
      {free !== null && <Fact label="Could be given back, about" value={formatBytes(free)} />}
      <Box>
        <Typography variant="subtitle2">Clean up first</Typography>
        {canClean ? (
          <Stack>
            <FormControlLabel control={<Checkbox size="small" checked={buildCache} onChange={(e) => setBuildCache(e.target.checked)} />} label="Clear the build cache" />
            <FormControlLabel control={<Checkbox size="small" checked={dangling} onChange={(e) => setDangling(e.target.checked)} />} label="Remove untagged images" />
            <FormControlLabel control={<Checkbox size="small" checked={stopped} onChange={(e) => setStopped(e.target.checked)} />} label="Remove stopped containers" />
          </Stack>
        ) : (
          <Typography variant="body2" color="text.secondary">
            {inUse ? "Switch to the local engine to clean up from here." : "Offered while Pierside uses this engine."} Disk usage shows more of what takes space.
          </Typography>
        )}
      </Box>
      <FormControlLabel
        control={<Checkbox size="small" checked={shutdownWsl} onChange={(e) => setShutdownWsl(e.target.checked)} />}
        label={
          <>
            <Typography variant="body2">Shut down WSL first</Typography>
            <Typography variant="caption" color="text.secondary">
              Only if a compaction said WSL still had the disk open: this stops every WSL distro, Docker Desktop's and Rancher Desktop's too.
            </Typography>
          </>
        }
      />
      <Stack direction="row" spacing={2} alignItems="center" justifyContent="flex-end">
        {step && (
          <Typography variant="body2" color="text.secondary">
            {step}…
          </Typography>
        )}
        <Button variant="contained" disabled={busy} onClick={() => void compact()}>
          Compact disk
        </Button>
      </Stack>
      {busy && <LinearProgress />}
    </Stack>
  );
}

function ResourcesTab({ s, toast }: { s: OwnEngineSettings; toast: Feedback["toast"] }) {
  const c = s.wslconfig;
  const rows: [string, string | null, string, string][] = [
    ["Memory", c?.memory ?? null, "half of this computer's memory", formatBytes(s.memoryBytes)],
    ["Processors", c?.processors?.toString() ?? null, "all of them", s.cpus?.toString() ?? "–"],
    ["Swap", c?.swap ?? null, "a quarter of the memory", formatBytes(s.swapBytes)],
  ];
  const openFile = () => host.ownEngine!.openWslConfig().catch((e) => toast("error", String((e as Error)?.message ?? e)));
  const path = (
    <Box component="span" sx={{ fontFamily: "monospace" }}>
      {s.wslconfigPath ?? "%USERPROFILE%\\.wslconfig"}
    </Box>
  );
  return (
    <Stack spacing={2} sx={{ mt: 1 }}>
      <Typography variant="body2" color="text.secondary">
        WSL decides how much memory and how many processors its distros get, the same for all of them: this engine, Docker Desktop's, Rancher Desktop's and any other. The limits are in {path} ([wsl2] section), and
        Pierside doesn't change them.
      </Typography>
      {!c && (
        <Alert severity="info" variant="outlined">
          This computer has no .wslconfig, so WSL uses its defaults for every distro.
        </Alert>
      )}
      <Box component="table" sx={{ borderCollapse: "collapse", "& td, & th": { py: 0.75, pr: 3, textAlign: "left", borderBottom: 1, borderColor: "divider" } }}>
        <thead>
          <tr>
            <th />
            <Typography component="th" variant="subtitle2">
              .wslconfig
            </Typography>
            <Typography component="th" variant="subtitle2">
              The engine has now
            </Typography>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, set, dflt, now]) => (
            <tr key={label}>
              <Typography component="td" variant="body2">
                {label}
              </Typography>
              <Typography component="td" variant="body2" color={set ? "text.primary" : "text.secondary"}>
                {set ?? `not set (WSL's default: ${dflt})`}
              </Typography>
              <Typography component="td" variant="body2">
                {now}
              </Typography>
            </tr>
          ))}
        </tbody>
      </Box>
      <Alert severity="info">
        A change takes effect after <code>wsl --shutdown</code> in a terminal, which stops every WSL distro with its containers.{" "}
        <Link component="button" onClick={() => openExternal(WSLCONFIG_DOCS)} sx={{ verticalAlign: "baseline" }}>
          The settings, in Microsoft's documentation
        </Link>
      </Alert>
      {c ? (
        <Stack direction="row" justifyContent="flex-end">
          <Button variant="outlined" onClick={() => void openFile()}>
            Open .wslconfig
          </Button>
        </Stack>
      ) : (
        <Typography variant="body2" color="text.secondary">
          To set limits, create {path} with a [wsl2] section, for example <code>memory=8GB</code> and <code>processors=4</code> on lines of their own.
        </Typography>
      )}
    </Stack>
  );
}

const errorText = (e: unknown) => String((e as Error)?.message ?? e);

/** The context's state, refreshed every few seconds while `active` (a download or a new context arrives in
 *  the background). null: not known yet, or the app has no such command (an older app). */
function useCliContext(active: boolean, everyMs: number) {
  const [st, setSt] = useState<CliContextStatus | null>(null);
  const refresh = useCallback(() => {
    void host.cliContext
      ?.status()
      .then(setSt)
      .catch(() => setSt(null));
  }, []);
  useEffect(() => {
    if (!active || !host.cliContext) return;
    refresh();
    const t = window.setInterval(refresh, everyMs);
    return () => window.clearInterval(t);
  }, [active, everyMs, refresh]);
  return [st, refresh] as const;
}

const PS = "docker --context pierside ps";

function TerminalTab({ inUse, toast }: { inUse: boolean; toast: Feedback["toast"] }) {
  const [st, refresh] = useCliContext(true, 3000);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (f: () => Promise<void>, done?: string) => {
    setBusy(true);
    setError(null);
    try {
      await f();
      if (done) toast("success", done);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
      refresh();
    }
  };
  if (!st) return <LinearProgress sx={{ mt: 2 }} />;
  const d = st.download;
  const code = (t: string) => (
    <Box component="code" sx={{ fontFamily: "monospace", px: 0.5, bgcolor: "action.hover", borderRadius: 0.5 }}>
      {t}
    </Box>
  );
  return (
    <Stack spacing={2} sx={{ mt: 1 }}>
      <Typography variant="body2" color="text.secondary">
        Your terminal can use this engine with the docker context {code("pierside")}, as Docker Desktop's CLI uses its own: {code(PS)}. It works while Pierside runs on this
        engine (Pierside serves its connection, the named pipe pierside_engine); otherwise the context leads nowhere and the docker command says it can't connect.
      </Typography>
      <FormControlLabel
        control={<Switch checked={st.enabled} disabled={busy} onChange={(e) => void run(() => host.cliContext!.set(e.target.checked))} />}
        label="Use Pierside's engine from the terminal (docker context pierside)"
      />
      {st.enabled && (
        <>
          {st.context === "ready" && (
            <Alert
              severity={st.pipe.state === "failed" ? "warning" : "success"}
              action={
                <Button color="inherit" size="small" onClick={() => void copyText(PS).then(() => toast("success", "Command copied", { keep: false }))}>
                  Copy command
                </Button>
              }
            >
              The context is ready{st.current ? " and is your terminal's default" : ""}.{" "}
              {st.pipe.state === "serving"
                ? "Pierside serves it now."
                : st.pipe.state === "failed"
                  ? `But Pierside couldn't serve it: ${st.pipe.reason}`
                  : inUse
                    ? "Pierside serves it once the engine has started."
                    : "Pierside serves it while it runs on this engine (it uses another one now)."}
            </Alert>
          )}
          {st.context === "taken" && <Alert severity="warning">{st.detail}</Alert>}
          {st.context === "error" && <Alert severity="error">The docker CLI couldn't read its contexts: {st.detail}</Alert>}
          {st.context === "missing" && (
            <Alert severity="info" action={<Button color="inherit" size="small" disabled={busy} onClick={() => void run(() => host.cliContext!.set(true), "The context pierside is ready")}>Make it now</Button>}>
              The context is made once Pierside runs on this engine.
            </Alert>
          )}
          {st.context === "ready" && !st.current && (
            <Stack direction="row" spacing={2} alignItems="center">
              <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                Make it your terminal's default, so plain {code("docker ps")} uses this engine ({code("docker context use pierside")}; {code("docker context use default")} goes back).
              </Typography>
              <Button variant="outlined" disabled={busy} onClick={() => void run(() => host.cliContext!.use(), "Your terminal's docker now uses Pierside's engine")}>
                Make it the default
              </Button>
            </Stack>
          )}
          {st.dockerHost && <Alert severity="info">DOCKER_HOST is set in Pierside's environment: it wins over every docker context, in terminals that have it too.</Alert>}
        </>
      )}
      <Box>
        <Typography variant="subtitle2">The docker command</Typography>
        <Typography variant="body2" color="text.secondary">
          {st.ownCli
            ? `Your own: ${st.cli}.`
            : d.state === "installed"
              ? `Pierside's (${d.version ? `version ${d.version}, ` : ""}with Compose and Buildx), on your PATH: open a new terminal to use it.`
              : "This computer has no docker command of its own. Pierside downloads one (the Docker CLI with Compose and Buildx) when it runs on this engine, and puts it on your PATH."}
        </Typography>
        {d.state === "downloading" && (
          <Box sx={{ mt: 1 }}>
            <LinearProgress variant={d.fraction !== null ? "determinate" : "indeterminate"} value={(d.fraction ?? 0) * 100} />
            <Typography variant="caption" color="text.secondary">
              Downloading the docker CLI{d.detail ? `: ${d.detail}` : "…"}
            </Typography>
          </Box>
        )}
        {d.state === "failed" && (
          <Alert severity="error" sx={{ mt: 1 }} action={<Button color="inherit" size="small" disabled={busy} onClick={() => void run(() => host.cliContext!.download())}>Try again</Button>}>
            The docker CLI couldn't be downloaded: {d.reason}
          </Alert>
        )}
        {d.state === "absent" && !st.ownCli && d.available && (
          <Button sx={{ mt: 1 }} variant="outlined" size="small" disabled={busy} onClick={() => void run(() => host.cliContext!.download(), "The docker CLI is installed: open a new terminal to use it")}>
            Download now{d.bytes ? ` (about ${formatBytes(d.bytes)})` : ""}
          </Button>
        )}
      </Box>
      {error && <Alert severity="error">{error}</Alert>}
      {busy && <LinearProgress />}
    </Stack>
  );
}

/** Once the context is ready and served, offers once to make it the terminal's default (never done
 *  without asking). Layout; only in Pierside's app on its own engine. */
export function CliContextPrompt() {
  // Only while the app runs on its own engine: elsewhere the pipe isn't served (and nothing to ask).
  const [hidden, setHidden] = useState(true);
  useEffect(() => {
    void host.dockerPrefix?.().then((p) => setHidden(!(p[0] === "wsl.exe" && p[2] === "pierside-engine")));
  }, []);
  const [st] = useCliContext(!hidden, 15000);
  const [error, setError] = useState<string | null>(null);
  const { toast } = useFeedback();
  // Said once, also to who never opens the settings: the terminal's docker can't connect until then.
  const failed = !hidden && st?.enabled && st.context === "ready" && st.pipe.state === "failed" ? st.pipe.reason : null;
  useEffect(() => {
    if (failed) toast("warning", `Your terminal can't use Pierside's engine now (docker context pierside): ${failed}. Pierside itself isn't affected.`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [failed]);
  const show = !!st && !hidden && st.enabled && st.context === "ready" && st.pipe.state === "serving" && !st.current && !st.offered && !st.dockerHost;
  const answer = (f: () => Promise<void>, done?: string) => {
    setError(null);
    f().then(
      () => {
        setHidden(true);
        if (done) toast("success", done);
      },
      (e) => setError(errorText(e)),
    );
  };
  return (
    <Snackbar open={show} anchorOrigin={{ vertical: "bottom", horizontal: "left" }}>
      <Alert
        severity="info"
        variant="outlined"
        sx={{ bgcolor: "background.paper", maxWidth: 520 }}
        action={
          <Stack direction="row" spacing={1}>
            <Button color="inherit" size="small" onClick={() => answer(() => host.cliContext!.use(), "Your terminal's docker now uses Pierside's engine")}>
              Switch now
            </Button>
            <Button color="inherit" size="small" onClick={() => answer(() => host.cliContext!.answered())}>
              Not now
            </Button>
          </Stack>
        }
      >
        Your terminal can use Pierside's engine: {st?.ownCli ? "" : "Pierside installed the docker command, and "}the docker context <b>pierside</b> is ready. Make it the
        terminal's default (docker context use pierside)? It works while Pierside runs on its engine; About → Pierside's engine → Settings → Terminal has it later.
        {error && (
          <Typography variant="body2" color="error" sx={{ mt: 1 }}>
            {error}
          </Typography>
        )}
      </Alert>
    </Snackbar>
  );
}

function Fact({ label, value }: { label: string; value: ReactNode }) {
  return (
    <Stack direction="row" spacing={2}>
      <Typography variant="body2" sx={{ width: 220 }}>
        {label}
      </Typography>
      <Typography variant="body2" color="text.secondary">
        {value}
      </Typography>
    </Stack>
  );
}
