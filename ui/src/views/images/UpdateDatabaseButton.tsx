import { useEffect, useState } from "react";
import { Button, CircularProgress, IconButton, Tooltip } from "@mui/material";
import UpdateIcon from "@mui/icons-material/Update";
import SettingsOutlinedIcon from "@mui/icons-material/SettingsOutlined";
import { ScannerSourceDialog } from "./ScannerSourceDialog";
import { api } from "../../api/ddclient";
import { activeDatabaseJob, cancelScans, getDatabaseState, JAVA_DB_SIZE, PHASE_LABEL, updateDatabase, useScanJobs, type DatabaseState, type ScannerState } from "../../api/scans";
import { useFeedback } from "../../components/Feedback";
import { useEngine } from "../../hooks/useEngine";
import { relativeTime } from "../../utils/format";

/**
 * Download the newest vulnerability database to the active engine now (it is otherwise refreshed before
 * a scan once it is a day old). Highlighted when a clearly newer one is published: the backend reads its
 * ~1 KB manifest from the registry, cached 30 min, whenever this button is shown (Images page, an image's
 * Vulnerabilities tab).
 */
export function UpdateDatabaseButton() {
  const { toast, confirm } = useFeedback();
  const active = useEngine().engine?.engine;
  const engineId = active?.id;
  const where = active?.name ?? "this engine";
  const job = activeDatabaseJob(useScanJobs(), engineId);
  const [state, setState] = useState<DatabaseState | null>(null);
  const [sourceOpen, setSourceOpen] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    if (job) return; // read again once the update is over
    let live = true;
    setState(null);
    getDatabaseState()
      .then((d) => live && setState(d))
      .catch(() => live && setState(null));
    return () => void (live = false);
  }, [job, engineId, reload]);

  const sourceButton = (
    <>
      <Tooltip title={`Scanner settings of ${where}: Java archives, and where it gets Trivy and its databases from (e.g. a company mirror)`}>
        <IconButton onClick={() => setSourceOpen(true)} aria-label="Scanner settings">
          <SettingsOutlinedIcon fontSize="small" />
        </IconButton>
      </Tooltip>
      <ScannerSourceDialog
        open={sourceOpen}
        engineId={engineId}
        onClose={() => {
          setSourceOpen(false);
          setReload((n) => n + 1);
        }}
      />
    </>
  );

  const update = async () => {
    try {
      // Nothing downloaded on this engine yet: ask first, as a first scan does.
      const st = await api.get<ScannerState>("/scans/scanner");
      if (!st.scannerPresent || !st.databasePresent) {
        const downloads = [
          !st.scannerPresent && `the scanner (${st.image}, about 70 MB)`,
          !st.databasePresent && "its vulnerability database (about 2 GB on disk, in the volume pierside-scan-cache)",
          st.java && !st.javaDbPresent && `the Java database (${JAVA_DB_SIZE})`,
        ].filter(Boolean);
        const ok = await confirm({
          title: "Download the vulnerability database?",
          message: `Pierside scans images with Trivy, on the engine. ${where} downloads ${downloads.join(" and ")}.`,
          confirmLabel: "Download",
        });
        if (!ok) return;
      }
      await updateDatabase();
    } catch (e) {
      toast("error", (e as Error).message);
    }
  };

  if (job) {
    return (
      <>
        <Tooltip title={`${PHASE_LABEL[job.phase]} on ${job.engineName}… Click to cancel; the database there stays as it was.`}>
          <Button variant="outlined" startIcon={<CircularProgress size={14} />} onClick={() => void cancelScans(job.id)}>
            Cancel update
          </Button>
        </Tooltip>
        {sourceButton}
      </>
    );
  }
  const info = state?.database;
  // An engine without a database has nothing to be behind: no highlight there (the backend calls it newer).
  const newer = !!info && !!state?.newer;
  const published =
    state == null
      ? ""
      : state.published == null
        ? "Couldn't check whether a newer one is out."
        : newer
          ? `A newer one is out: built ${relativeTime(state.published)}.`
          : `It is the newest ${state.source ? `on ${state.source}` : "published one"} (checked ${relativeTime(state.publishedCheckedAt)}).`;
  const java = state?.java;
  const javaTip = !java?.on
    ? ""
    : java.database
      ? ` Java archives are checked too: the Java database was built ${relativeTime(java.database.updatedAt)}; it is refreshed once a week, and by this button when over a day old.`
      : " Java archives are checked too, but the Java database isn't on the engine yet: this downloads it (about 1 GB).";
  const tip = (!state
    ? `Download the newest vulnerability database to ${where} now.`
    : info
    ? `The vulnerability database on ${where} was built ${relativeTime(info.updatedAt)}${info.downloadedAt ? ` and downloaded ${relativeTime(info.downloadedAt)}` : ""}. ${published} ` +
      "It is refreshed by itself before a scan once it is a day old; this downloads the newest published one now."
    : `${where} has no vulnerability database yet. This downloads it now; a first scan does too.`) + javaTip;
  return (
    <>
      <Tooltip title={tip}>
        <Button variant={newer ? "contained" : "outlined"} color={newer ? "warning" : "primary"} startIcon={<UpdateIcon />} onClick={() => void update()}>
          {newer ? "New database out" : "Update database"}
        </Button>
      </Tooltip>
      {sourceButton}
    </>
  );
}
