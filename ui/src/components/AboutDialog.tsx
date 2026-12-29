/** Footer version label, the "Update available" notice, and the About dialog with the update commands. */
import { useEffect, useState } from "react";
import { Alert, Box, Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, IconButton, LinearProgress, Link, Stack, Switch, ToggleButton, ToggleButtonGroup, Tooltip, Typography } from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { api, openExternal } from "../api/ddclient";
import { getImageUpdateSettings, setImageUpdateChecks } from "../api/imageUpdates";
import { canReadLogins, getRegistrySettings, setUseLogins } from "../api/registries";
import { host } from "../host";
import { mayLeave } from "../api/unsaved";
import type { AutostartState, OnClose, OwnEngineStatus } from "../host/types";
import { copyText, formatBytes } from "../utils/format";
import { MONO, setThemeChoice, ThemeChoice, useThemeChoice } from "../theme";
import { useFeedback } from "./Feedback";
import { LicensesDialog } from "./LicensesDialog";
import { openAlertSettings } from "./NotificationCenter";
import { OwnEngineSettingsDialog } from "./OwnEngineSettingsDialog";
import { SettingsExportDialog, SettingsImportDialog } from "./SettingsTransferDialogs";

interface VersionInfo {
  version: string;
  /** A numbered release (dev and edge builds never check for updates). */
  release: boolean;
  check: boolean;
  latest: string | null;
  updateAvailable: boolean;
  releaseUrl: string;
  /** This version's own release page (What's new in it); null for a build that isn't a release. */
  notesUrl?: string | null;
  commands: string[];
  error: string | null;
}

const RECHECK_MS = 6 * 3600 * 1000; // the backend itself asks GitHub at most once a day

/** Pierside closed for an update whose installer Windows then didn't start, and opened again (Layout). */
export function UpdateRefused() {
  const { toast } = useFeedback();
  useEffect(() => {
    void host.appUpdate?.takeError?.().then((e) => {
      if (e)
        toast(
          "error",
          `The update wasn't installed: its installer couldn't be started (${e}). A virus scanner or a policy of this computer may block it. This version still works; the installer is also at github.com/Hemi131/Pierside/releases.`,
        );
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}

/**
 * Pierside's app: no commands to run, a new version of the app brings its backend along. Asked only
 * once the backend's own check (which the user can switch off) found a newer release; the app then
 * looks for its own package of that release (latest.json), which can come a few minutes later.
 */
function AppUpdate({ latest }: { latest: string | null }) {
  const update = host.appUpdate;
  const [state, setState] = useState<"checking" | "ready" | "none" | "installing" | "failed">(update ? "checking" : "none");
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [ownEngine, setOwnEngine] = useState(false); // the app runs on it, so the update stops it
  useEffect(() => {
    void host.dockerPrefix?.().then((p) => setOwnEngine(p[0] === "wsl.exe" && p[2] === "pierside-engine"));
  }, []);

  useEffect(() => {
    if (!update) return;
    update.check().then(
      (u) => setState(u && u.version === latest ? "ready" : "none"),
      () => setState("none"),
    );
  }, [update, latest]);

  const install = async () => {
    if (!(await mayLeave())) return; // an unsaved edit ends with the app
    setState("installing");
    try {
      await update!.install((done, total) => setProgress(total ? Math.round((done / total) * 100) : null));
    } catch (e) {
      setError(String((e as Error)?.message ?? e));
      setState("failed");
    }
  };

  if (state === "checking") return <LinearProgress sx={{ mt: 2 }} />;
  if (state === "ready" || state === "installing") {
    return (
      <Box sx={{ mt: 1.5 }}>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
          Pierside downloads the new version, installs it and starts again. Your engines, keys and settings are kept, and the backend is updated on the next start. Compose
          runs, builds and shells under way end{ownEngine ? ", and the containers on Pierside's own engine stop until the new version has started" : ""}.
        </Typography>
        {state === "installing" ? (
          <LinearProgress variant={progress === null ? "indeterminate" : "determinate"} value={progress ?? 0} />
        ) : (
          <Button variant="contained" onClick={() => void install()}>
            Update and restart
          </Button>
        )}
      </Box>
    );
  }
  return (
    <>
      {state === "failed" && (
        <Alert severity="error" sx={{ mt: 1.5 }}>
          The update failed: {error}
        </Alert>
      )}
      <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
        Install the new version of the app from the release page. Your engines, keys and settings are kept.
      </Typography>
    </>
  );
}

/** Pierside's app: start at sign-in, and whether that start opens minimized. Read each time About opens,
 *  since the system's own startup settings (Task Manager) can switch it off meanwhile. */
/** Pierside's own engine, when it is installed: what it is, its disk, its network rules, Settings and Remove. */
function OwnEngine({ open }: { open: boolean }) {
  const own = host.ownEngine!;
  const { toast, confirm } = useFeedback();
  const [state, setState] = useState<OwnEngineStatus | null>(null);
  const [removing, setRemoving] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  useEffect(() => {
    if (open) void own.status().then(setState, () => setState(null));
  }, [open, own]);
  if (!state?.installed) return null;
  const remove = async () => {
    const ok = await confirm({
      title: "Remove Pierside's engine?",
      message:
        "This deletes the engine's WSL distro with all its containers, images, volumes and networks. That includes what Pierside keeps on this engine (the volume pierside-app-data): the SSH engines you added and their keys, AI access connections, scan results and other settings. Pierside's backends on other engines keep theirs. You can set the engine up again later from the start screen.",
      confirmLabel: "Remove",
      destructive: true,
    });
    if (!ok) return;
    setRemoving(true);
    try {
      await own.remove();
      setState({ ...state, installed: false });
      toast("success", "Pierside's engine was removed");
    } catch (e) {
      toast("error", `Couldn't remove Pierside's engine: ${String((e as Error)?.message ?? e)}`);
    } finally {
      setRemoving(false);
    }
  };
  const facts = [
    state.version && `Version ${state.version}`,
    state.diskBytes !== null && `${formatBytes(state.diskBytes)} on disk`,
    state.running ? "running" : "stopped",
    state.configCustom && "own daemon settings",
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <Box sx={{ mt: 2 }}>
      <Stack direction="row" alignItems="center" spacing={2}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography>Pierside's engine</Typography>
          <Typography variant="body2" color="text.secondary">
            {facts}. A WSL2 distro just for Pierside; it stops when Pierside quits. Its disk grows with images and volumes; Settings → Disk compacts it.
          </Typography>
        </Box>
        <Button size="small" variant="outlined" disabled={removing} onClick={() => setSettingsOpen(true)}>
          Settings…
        </Button>
        <Button size="small" variant="outlined" color="error" disabled={removing} onClick={() => void remove()}>
          Remove…
        </Button>
      </Stack>
      <OwnEngineSettingsDialog
        open={settingsOpen}
        onClose={() => {
          setSettingsOpen(false);
          void own.status().then(setState, () => undefined);
        }}
      />
      {state.updateWaits && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          A new version of Pierside's engine couldn't be installed, so the one you have was started. Pierside tries again the next time it starts. {state.updateWaits}
        </Alert>
      )}
      {state.rulesRestored && (
        <Alert severity="info" sx={{ mt: 1 }}>
          Something else on this computer removed the engine's network rules (another WSL distro's firewall, for example); Pierside set them again at{" "}
          {new Date(state.rulesRestored).toLocaleString()}. Until then its containers couldn't reach the internet.
        </Alert>
      )}
    </Box>
  );
}

/** What closing the window does (the app on Windows), and the start at sign-in, which follows it. */
function AppWindow() {
  const { toast } = useFeedback();
  const [close, setClose] = useState<{ choice: OnClose | null } | null>(null);
  const read = () =>
    host.closeBehavior?.get().then(setClose, (e) => {
      setClose(null);
      toast("error", `Couldn't read what closing the window does: ${String((e as Error)?.message ?? e)}`);
    });
  useEffect(() => {
    void read();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const change = (choice: OnClose) => {
    setClose({ choice });
    host.closeBehavior!.set(choice).catch((e) => {
      toast("error", `Couldn't change what closing the window does: ${String((e as Error)?.message ?? e)}`);
      void read();
    });
  };
  return (
    <>
      {close && (
        <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 2 }}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography>When I close the window</Typography>
            <Typography variant="body2" color="text.secondary">
              {close.choice === "tray"
                ? "Pierside keeps running next to the clock, with its engine, port forwards and desktop notifications (if switched on in Alert settings)."
                : close.choice === "quit"
                  ? "Pierside ends. Its own engine stops with it, and a WSL distro soon after."
                  : "Pierside asks the first time."}
            </Typography>
          </Box>
          <ToggleButtonGroup
            size="small"
            exclusive
            value={close.choice}
            onChange={(_, v: OnClose | null) => v && change(v)}
            aria-label="When I close the window"
            sx={{ flexShrink: 0 }}
          >
            <ToggleButton value="quit" sx={{ px: 1.5, py: 0.25, textTransform: "none" }}>Quit</ToggleButton>
            <ToggleButton value="tray" sx={{ px: 1.5, py: 0.25, textTransform: "none" }}>Keep in tray</ToggleButton>
          </ToggleButtonGroup>
        </Stack>
      )}
      {host.autostart && <SignInStart tray={close?.choice === "tray"} />}
    </>
  );
}

function SignInStart({ tray }: { tray: boolean }) {
  const autostart = host.autostart!;
  const { toast } = useFeedback();
  const [state, setState] = useState<AutostartState | null>(null);
  const read = () =>
    autostart.get().then(setState, (e) => {
      setState(null);
      toast("error", `Couldn't read whether Pierside starts at sign-in: ${String((e as Error)?.message ?? e)}`);
    });
  useEffect(() => {
    void read();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const change = (next: AutostartState) => {
    setState(next);
    autostart.set(next).catch((e) => {
      toast("error", `Couldn't change the start at sign-in: ${String((e as Error)?.message ?? e)}`);
      void read();
    });
  };
  if (!state) return null;
  return (
    <Box sx={{ mt: 2 }}>
      <FormControlLabel
        sx={{ alignItems: "flex-start" }}
        control={<Switch size="small" checked={state.enabled} onChange={(e) => change({ ...state, enabled: e.target.checked })} sx={{ mt: 0.25 }} />}
        label={
          <>
            <Typography>Start Pierside when you sign in</Typography>
            <Typography variant="body2" color="text.secondary">
              If your engine isn't running yet, the start screen waits for it.
            </Typography>
          </>
        }
      />
      <FormControlLabel
        sx={{ ml: 4.5, display: "flex" }}
        disabled={!state.enabled}
        control={<Checkbox size="small" checked={state.minimized} onChange={(e) => change({ ...state, minimized: e.target.checked })} />}
        label={<Typography variant="body2">{tray ? "Start minimized (in the tray)" : "Start minimized"}</Typography>}
      />
    </Box>
  );
}

/** Open the settings import (the Engines page's hint on a backend with nothing set up yet). */
export function openSettingsImport() {
  window.dispatchEvent(new Event("pierside:import-settings"));
}

export function VersionFooter() {
  const { toast } = useFeedback();
  const [info, setInfo] = useState<VersionInfo | null>(null);
  const [open, setOpen] = useState(false);
  const [licensesOpen, setLicensesOpen] = useState(false);
  const [transfer, setTransfer] = useState<"export" | "import" | null>(null);
  const themeChoice = useThemeChoice();

  // The notification center's "Update available" opens this dialog.
  useEffect(() => {
    const show = () => setOpen(true);
    const importSettings = () => setTransfer("import");
    window.addEventListener("pierside:open-about", show);
    window.addEventListener("pierside:import-settings", importSettings);
    return () => {
      window.removeEventListener("pierside:open-about", show);
      window.removeEventListener("pierside:import-settings", importSettings);
    };
  }, []);

  useEffect(() => {
    const load = () =>
      api
        .get<VersionInfo>("/system/version")
        .then(setInfo)
        .catch(() => undefined); // older backend, or not reachable yet: just show the name
    load();
    const timer = window.setInterval(load, RECHECK_MS);
    return () => window.clearInterval(timer);
  }, []);

  // Pierside's app: how its docker commands start (`docker [--context x]` or `wsl.exe -d <distro> --exec docker`).
  const [prefix, setPrefix] = useState<string[]>(["docker"]);
  useEffect(() => {
    if (open) void host.dockerPrefix?.().then(setPrefix);
  }, [open]);
  const engineText =
    prefix[0] === "wsl.exe" && prefix[2] === "pierside-engine"
      ? "Pierside's own engine, chosen in Pierside."
      : prefix[0] === "wsl.exe"
      ? `Docker Engine in the WSL distro "${prefix[2]}", chosen in Pierside.`
      : prefix[1] === "--context"
        ? `Docker context "${prefix[2]}", chosen in Pierside.`
        : "The docker command's current context.";

  const setCheck = (check: boolean) =>
    api
      .put<VersionInfo>("/system/version", { check })
      .then(setInfo)
      .catch((e) => toast("error", (e as Error).message));

  const [imageChecks, setImageChecksState] = useState<boolean | null>(null);
  useEffect(() => {
    if (open) void getImageUpdateSettings().then((r) => setImageChecksState(r.enabled), () => undefined);
  }, [open]);
  const setImageChecks = (on: boolean) =>
    setImageUpdateChecks(on).then(
      (r) => setImageChecksState(r.enabled),
      (e) => toast("error", (e as Error).message),
    );

  const [useLogins, setUseLoginsState] = useState<boolean | null>(null);
  useEffect(() => {
    if (open) void getRegistrySettings().then((r) => setUseLoginsState(r.useLogins), () => undefined);
  }, [open]);
  const changeUseLogins = (on: boolean) =>
    setUseLogins(on).then(
      (r) => setUseLoginsState(r.useLogins),
      (e) => toast("error", (e as Error).message),
    );

  const commands = info?.commands.join("\n") ?? "";

  return (
    <>
      {info?.updateAvailable && (
        <Button size="small" color="primary" onClick={() => setOpen(true)} sx={{ minHeight: 0, py: 0.25 }}>
          Update available: {info.latest}
        </Button>
      )}
      <Tooltip title="About Pierside">
        <Link component="button" underline="hover" color="inherit" variant="body2" onClick={() => setOpen(true)}>
          Pierside{info ? ` ${info.version}` : ""}
        </Link>
      </Tooltip>
      <Dialog open={open} onClose={() => setOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>Pierside {info?.version}</DialogTitle>
        <DialogContent>
          {info?.updateAvailable ? (
            <>
              <Typography>
                Version {info.latest} is available.{" "}
                <Link component="button" onClick={() => openExternal(info.releaseUrl)} sx={{ verticalAlign: "baseline" }}>
                  What's new
                </Link>
              </Typography>
              {!commands && <AppUpdate latest={info.latest} />}
              {commands && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
                    To update, run this in a terminal on this computer. Your engines, keys and settings are kept.
                  </Typography>
                  <Stack direction="row" alignItems="flex-start" spacing={1} sx={{ mt: 1, p: 1.5, borderRadius: 1, bgcolor: "action.hover" }}>
                    <Box component="pre" sx={{ m: 0, flex: 1, minWidth: 0, fontFamily: MONO, fontSize: 12.5, whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
                      {commands}
                    </Box>
                    <Tooltip title="Copy">
                      <IconButton size="small" onClick={() => void copyText(commands).then(() => toast("success", "Commands copied", { keep: false }))} aria-label="Copy update commands">
                        <ContentCopyIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </Stack>
                </>
              )}
            </>
          ) : info?.release ? (
            <Typography color="text.secondary">
              {!info.check ? "Update check is off." : info.error ? "Couldn't check for a newer version." : "You have the newest version."}
              {info.notesUrl && (
                <>
                  {" "}
                  <Link component="button" onClick={() => openExternal(info.notesUrl!)} sx={{ verticalAlign: "baseline" }}>
                    What's new in {info.version}
                  </Link>
                </>
              )}
            </Typography>
          ) : (
            <Typography color="text.secondary">This is a development build; it doesn't check for updates.</Typography>
          )}
          {info?.release && info.check && info.error && !info.updateAvailable && (
            <Alert severity="warning" sx={{ mt: 1.5 }}>
              {info.error}
            </Alert>
          )}
          {info?.release && (
            <FormControlLabel
              sx={{ mt: 2, alignItems: "flex-start" }}
              control={<Switch size="small" checked={info.check} onChange={(e) => void setCheck(e.target.checked)} sx={{ mt: 0.25 }} />}
              label={
                <>
                  <Typography>Check for new versions</Typography>
                  <Typography variant="body2" color="text.secondary">
                    Once a day Pierside asks GitHub for the newest release number. Nothing about this installation is sent.
                  </Typography>
                </>
              }
            />
          )}
          {imageChecks !== null && (
            <FormControlLabel
              sx={{ mt: 2, alignItems: "flex-start" }}
              control={<Switch size="small" checked={imageChecks} onChange={(e) => void setImageChecks(e.target.checked)} sx={{ mt: 0.25 }} />}
              label={
                <>
                  <Typography>Check registries for newer images</Typography>
                  <Typography variant="body2" color="text.secondary">
                    Every few hours Pierside asks the registries of your running containers' images (Docker Hub, ghcr.io, …) for the newest digest of their tags, without
                    pulling, and shows Update next to the containers that have one.
                  </Typography>
                </>
              }
            />
          )}
          {useLogins !== null && (
            <FormControlLabel
              sx={{ mt: 2, alignItems: "flex-start" }}
              control={<Switch size="small" checked={useLogins} onChange={(e) => void changeUseLogins(e.target.checked)} sx={{ mt: 0.25 }} />}
              label={
                <>
                  <Typography>Use my docker logins for private registries</Typography>
                  <Typography variant="body2" color="text.secondary">
                    When a registry wants a login (update checks, pulls, the scanner, tag lists), Pierside reads your docker login for that registry where the
                    engine's docker CLI keeps it: on this computer (docker login, credential helpers), or on the server for an SSH engine. It is kept in memory
                    for a while and sent only to that registry, never stored or shown to the AI.
                    {!canReadLogins && " This window can't read the logins on your computer; Pierside's app and the extensions can."}
                  </Typography>
                </>
              }
            />
          )}
          {host.chooseContext && (
            <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 2 }}>
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography>Local engine</Typography>
                <Typography variant="body2" color="text.secondary">
                  {engineText} Another engine's backend keeps its own settings.
                </Typography>
              </Box>
              <Button size="small" variant="outlined" onClick={() => void mayLeave().then((ok) => ok && host.chooseContext?.())}>
                Change…
              </Button>
            </Stack>
          )}
          {host.ownEngine && <OwnEngine open={open} />}
          <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 2 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography>Your settings</Typography>
              <Typography variant="body2" color="text.secondary">
                Take your SSH engines, AI access connections, commands and other settings to Pierside elsewhere: the app, an extension, another local engine or another
                computer.
              </Typography>
            </Box>
            <Button size="small" variant="outlined" onClick={() => setTransfer("export")}>
              Export…
            </Button>
            <Button size="small" variant="outlined" onClick={() => setTransfer("import")}>
              Import…
            </Button>
          </Stack>
          <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 2 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography>Appearance</Typography>
              <Typography variant="body2" color="text.secondary">
                {host.kind === "rancher" || host.kind === "docker-desktop"
                  ? `System follows ${host.kind === "rancher" ? "Rancher Desktop's" : "Docker Desktop's"} own theme setting.`
                  : "System follows your computer's light or dark mode."}
              </Typography>
            </Box>
            <ToggleButtonGroup
              size="small"
              exclusive
              value={themeChoice}
              onChange={(_, v: ThemeChoice | null) => v && setThemeChoice(v)}
              aria-label="Appearance"
            >
              <ToggleButton value="system" sx={{ px: 1.5, py: 0.25, textTransform: "none" }}>System</ToggleButton>
              <ToggleButton value="light" sx={{ px: 1.5, py: 0.25, textTransform: "none" }}>Light</ToggleButton>
              <ToggleButton value="dark" sx={{ px: 1.5, py: 0.25, textTransform: "none" }}>Dark</ToggleButton>
            </ToggleButtonGroup>
          </Stack>
          <AppWindow />
          <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
            Desktop notifications, muted and paused alerts:{" "}
            <Link
              component="button"
              onClick={() => {
                setOpen(false);
                openAlertSettings();
              }}
              sx={{ verticalAlign: "baseline" }}
            >
              Alert settings…
            </Link>
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
            <Link component="button" onClick={() => openExternal("https://pierside.dev")} sx={{ verticalAlign: "baseline" }}>
              pierside.dev
            </Link>
            {" · "}
            <Link component="button" onClick={() => openExternal("https://github.com/Hemi131/Pierside")} sx={{ verticalAlign: "baseline" }}>
              github.com/Hemi131/Pierside
            </Link>
            {" · Apache-2.0 · "}
            <Link component="button" onClick={() => setLicensesOpen(true)} sx={{ verticalAlign: "baseline" }}>
              Open-source licenses
            </Link>
            {" · not affiliated with Docker, Inc. or SUSE"}
          </Typography>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button variant="outlined" onClick={() => setOpen(false)}>
            Close
          </Button>
        </DialogActions>
      </Dialog>
      <LicensesDialog open={licensesOpen} onClose={() => setLicensesOpen(false)} />
      <SettingsExportDialog open={transfer === "export"} onClose={() => setTransfer(null)} />
      <SettingsImportDialog open={transfer === "import"} onClose={() => setTransfer(null)} />
    </>
  );
}
