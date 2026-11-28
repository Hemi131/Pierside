/** Footer version label, the "Update available" notice, and the About dialog with the update commands. */
import { useEffect, useState } from "react";
import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, IconButton, LinearProgress, Link, Stack, Switch, ToggleButton, ToggleButtonGroup, Tooltip, Typography } from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { api, openExternal } from "../api/ddclient";
import { host } from "../host";
import { copyText } from "../utils/format";
import { MONO, setThemeChoice, ThemeChoice, useThemeChoice } from "../theme";
import { useFeedback } from "./Feedback";
import { LicensesDialog } from "./LicensesDialog";
import { usePersistentState } from "../hooks/usePersistentState";
import { allowDesktopAlerts, DESKTOP_ALERTS_PREF, desktopAlertsSupported, tryDesktopAlert } from "./EngineAlerts";

interface VersionInfo {
  version: string;
  /** A numbered release (dev and edge builds never check for updates). */
  release: boolean;
  check: boolean;
  latest: string | null;
  updateAvailable: boolean;
  releaseUrl: string;
  commands: string[];
  error: string | null;
}

const RECHECK_MS = 6 * 3600 * 1000; // the backend itself asks GitHub at most once a day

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

  useEffect(() => {
    if (!update) return;
    update.check().then(
      (u) => setState(u && u.version === latest ? "ready" : "none"),
      () => setState("none"),
    );
  }, [update, latest]);

  const install = async () => {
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
          Pierside downloads the new version, installs it and starts again. Your engines, keys and settings are kept, and the backend is updated on the next start.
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

export function VersionFooter() {
  const { toast } = useFeedback();
  const [info, setInfo] = useState<VersionInfo | null>(null);
  const [open, setOpen] = useState(false);
  const [licensesOpen, setLicensesOpen] = useState(false);
  const [desktopAlerts, setDesktopAlerts] = usePersistentState(DESKTOP_ALERTS_PREF, false);
  const themeChoice = useThemeChoice();
  const switchDesktopAlerts = async (on: boolean) => {
    if (!on) return setDesktopAlerts(false);
    if (!(await allowDesktopAlerts())) {
      toast("warning", "Notifications are blocked for Pierside here. Allow them in the browser's or system's settings and try again.");
      return;
    }
    setDesktopAlerts(true);
    const why = await tryDesktopAlert("Pierside", "This is how a container problem will be announced.");
    if (why) toast("warning", why);
  };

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

  // Pierside's app: the docker context it runs the backend on (null: the CLI's current).
  const [context, setContext] = useState<string | null>(null);
  useEffect(() => {
    if (open) void host.dockerContext?.().then(setContext);
  }, [open]);

  const setCheck = (check: boolean) =>
    api
      .put<VersionInfo>("/system/version", { check })
      .then(setInfo)
      .catch((e) => toast("error", (e as Error).message));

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
                      <IconButton size="small" onClick={() => void copyText(commands).then(() => toast("success", "Commands copied"))} aria-label="Copy update commands">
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
          {host.chooseContext && (
            <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 2 }}>
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography>Local engine</Typography>
                <Typography variant="body2" color="text.secondary">
                  {context ? `Docker context "${context}", chosen in Pierside.` : "The docker command's current context."} Another engine's backend keeps its own settings.
                </Typography>
              </Box>
              <Button size="small" variant="outlined" onClick={() => host.chooseContext?.()}>
                Change…
              </Button>
            </Stack>
          )}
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
          {desktopAlertsSupported() && (
            <FormControlLabel
              sx={{ mt: 2, alignItems: "flex-start" }}
              control={<Switch size="small" checked={desktopAlerts} onChange={(e) => void switchDesktopAlerts(e.target.checked)} sx={{ mt: 0.25 }} />}
              label={
                <>
                  <Typography>Desktop notifications for container problems</Typography>
                  <Typography variant="body2" color="text.secondary">
                    When a container runs out of memory, turns unhealthy or keeps restarting, or a Swarm task keeps failing, and Pierside is open but not in front. It watches the engine
                    that is active, and the engines you watch in the background (Engines at a glance), which also report when they can't be reached.
                  </Typography>
                </>
              }
            />
          )}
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
    </>
  );
}
