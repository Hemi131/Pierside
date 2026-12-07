import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControlLabel,
  Link,
  ListItemText,
  Menu,
  MenuItem,
  Paper,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import GppMaybeOutlinedIcon from "@mui/icons-material/GppMaybeOutlined";
import GppGoodOutlinedIcon from "@mui/icons-material/GppGoodOutlined";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import { openExternal } from "../../api/ddclient";
import { downloadFromBackend } from "../../api/download";
import {
  activeDatabaseJob,
  activeJobFor,
  cancelScans,
  PHASE_LABEL,
  SEVERITIES,
  useScanFailureToasts,
  useScanJobs,
  useScanSummaries,
  useEnableJava,
  useStartScan,
  type ScannerSettings,
  type ScanResult,
  type Severity,
} from "../../api/scans";
import { EmptyState, SearchField } from "../../components/common";
import { SEVERITY_LABEL, useSeverityColor } from "../../components/SeverityCounts";
import { useFeedback } from "../../components/Feedback";
import { useResource } from "../../hooks/useResource";
import { useEngine } from "../../hooks/useEngine";
import { UpdateDatabaseButton } from "./UpdateDatabaseButton";
import { MONO } from "../../theme";
import { relativeTime } from "../../utils/format";

const PAGE = 200;

function SeverityBadge({ sev }: { sev: Severity }) {
  const color = useSeverityColor();
  return (
    <Box component="span" sx={{ display: "inline-block", px: 0.75, py: 0.125, borderRadius: 0.5, fontSize: 11, fontWeight: 600, color: "#fff", bgcolor: color(sev) }}>
      {SEVERITY_LABEL[sev]}
    </Box>
  );
}

function SbomMenu({ imageId, name }: { imageId: string; name: string }) {
  const { toast } = useFeedback();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [busy, setBusy] = useState(false);
  const base = name.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^_+|_+$/g, "") || imageId.slice(7, 19);
  const get = async (format: "cyclonedx" | "spdx-json", ext: string) => {
    setAnchor(null);
    setBusy(true);
    try {
      await downloadFromBackend(`/scans/${imageId}/sbom?format=${format}`, `${base}.${ext}`);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <Button variant="outlined" startIcon={busy ? <CircularProgress size={14} /> : <DownloadOutlinedIcon />} disabled={busy} onClick={(e) => setAnchor(e.currentTarget)}>
        SBOM
      </Button>
      <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}>
        <MenuItem onClick={() => void get("cyclonedx", "cdx.json")}>
          <ListItemText primary="CycloneDX (JSON)" secondary="The packages found in the image" />
        </MenuItem>
        <MenuItem onClick={() => void get("spdx-json", "spdx.json")}>
          <ListItemText primary="SPDX (JSON)" secondary="The packages found in the image" />
        </MenuItem>
      </Menu>
    </>
  );
}

/**
 * What the result says about the image's Java archives: nothing when it has none or they were checked;
 * otherwise how many weren't checked, and why, with the way to switch Java scanning on (on the active
 * engine: results are shared across engines, the setting isn't).
 */
function JavaNotice({ r, engineId, engineName, javaOn, onEnabled, jobRunning }: {
  r: ScanResult;
  engineId: string | undefined;
  engineName: string;
  javaOn: boolean | undefined;
  onEnabled: () => void;
  jobRunning: boolean;
}) {
  const enableJava = useEnableJava();
  const skipped = r.javaSkipped ?? true;
  const n = r.javaArchives;
  if (!skipped) {
    return r.javaStale ? (
      <Alert severity="warning" sx={{ mb: 1 }}>
        The engine couldn't download a newer Java database, so an older one was used for the Java archives.
      </Alert>
    ) : null;
  }
  if (n === 0) return null;
  if (n == null) {
    return (
      <Alert severity="info" sx={{ mb: 1 }}>
        Java archives (JAR, WAR, …) weren't checked, and this scan is from before Pierside counted them. Scan again to see whether the image has any.
      </Alert>
    );
  }
  const sample = r.javaSample ?? [];
  const what = `This image has ${n} Java archive${n === 1 ? "" : "s"}${sample.length ? ` (${sample.slice(0, 3).join(", ")}${n > 3 ? ", …" : ""})` : ""} whose libraries weren't checked`;
  if (r.javaNote === "missing" || r.javaNote === "failed") {
    return (
      <Alert severity="warning" sx={{ mb: 1 }}>
        {what}: {r.javaNote === "missing" ? "the engine couldn't download the Java database" : "the engine's Java database couldn't be read"}. Update the database, then scan again.
      </Alert>
    );
  }
  return (
    <Alert severity="info" sx={{ mb: 1 }}>
      {what}.{" "}
      {javaOn ? (
        <>Java scanning is on for {engineName} now{jobRunning ? " (its database is being downloaded)" : ""}: scan again to check them.</>
      ) : (
        engineId && (
          <Link component="button" onClick={() => void enableJava(engineId, engineName).then((on) => on && onEnabled())} sx={{ verticalAlign: "baseline" }}>
            Check Java archives on {engineName}…
          </Link>
        )
      )}
    </Alert>
  );
}

/** The image's last scan: findings with filters, rescan, SBOM download. */
export function VulnerabilitiesTab({ imageId, imageRef }: { imageId: string; imageRef: string }) {
  const summaries = useScanSummaries();
  const scanned = !!summaries.data?.[imageId];
  const result = useResource<ScanResult>(scanned ? `/scans/${imageId}` : null, ["scan"]);
  const jobs = useScanJobs();
  const job = activeJobFor(jobs, imageId);
  const activeEngine = useEngine().engine?.engine;
  const engineId = activeEngine?.id;
  const dbJob = activeDatabaseJob(jobs, engineId);
  const settings = useResource<ScannerSettings>(engineId ? `/scans/settings?engine=${encodeURIComponent(engineId)}` : null, ["scan"]);
  const failed = [...jobs].reverse().find((j) => j.imageId === imageId && j.state === "error");
  const startScan = useStartScan();
  useScanFailureToasts();
  const color = useSeverityColor();

  const [shown, setShown] = useState<Set<Severity>>(new Set(SEVERITIES));
  const [fixableOnly, setFixableOnly] = useState(false);
  const [search, setSearch] = useState("");
  const [limit, setLimit] = useState(PAGE);

  const r = result.data;
  const rows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return (r?.vulns ?? []).filter(
      (v) =>
        shown.has(v.severity) &&
        (!fixableOnly || v.fixed) &&
        (!q || v.id.toLowerCase().includes(q) || v.pkg.toLowerCase().includes(q) || (v.title ?? "").toLowerCase().includes(q) || v.target.toLowerCase().includes(q)),
    );
  }, [r, shown, fixableOnly, search]);

  const scanButton = job ? (
    <Button variant="outlined" startIcon={<CircularProgress size={14} />} onClick={() => void cancelScans(job.id)}>
      Cancel scan
    </Button>
  ) : (
    <Button variant={scanned ? "outlined" : "contained"} startIcon={<GppMaybeOutlinedIcon />} onClick={() => void startScan([imageRef])}>
      {scanned ? "Scan again" : "Scan for vulnerabilities"}
    </Button>
  );

  const running = job ?? dbJob;
  const progress = running && (
    <Alert severity="info" icon={<CircularProgress size={18} />} sx={{ mb: 1.5 }}>
      {!job && running.kind === "database" ? "Updating the vulnerability database: " : ""}
      {PHASE_LABEL[running.phase]}… {running.phase === "updating-db" && job && "(once a day; the first time can take a few minutes)"}
      {running.phase === "updating-java-db" && "(once a week; can take a few minutes)"}
    </Alert>
  );

  if (summaries.data === null) {
    return (
      <Stack alignItems="center" sx={{ py: 6 }}>
        <CircularProgress size={24} />
      </Stack>
    );
  }
  if (!scanned) {
    return (
      <Box>
        {progress}
        {failed && !job && (
          <Alert severity="error" sx={{ mb: 1.5 }}>
            The last scan failed: {failed.error}
          </Alert>
        )}
        <EmptyState icon={<GppMaybeOutlinedIcon sx={{ fontSize: 48 }} />} title="Not scanned yet">
          <Typography sx={{ mb: 2 }}>
            Trivy looks for known vulnerabilities in the image's OS packages and language libraries, on this engine and without sending the image anywhere.
          </Typography>
          {scanButton}
        </EmptyState>
      </Box>
    );
  }
  if (!r) {
    return result.error ? (
      <Alert severity="error">{result.error}</Alert>
    ) : (
      <Stack alignItems="center" sx={{ py: 6 }}>
        <CircularProgress size={24} />
      </Stack>
    );
  }

  const total = SEVERITIES.reduce((s, k) => s + r.counts[k], 0);
  const toggle = (k: Severity) =>
    setShown((s) => {
      const n = new Set(s);
      if (n.has(k)) n.delete(k);
      else n.add(k);
      return n.size ? n : new Set(SEVERITIES);
    });

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      {progress}
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }} useFlexGap flexWrap="wrap">
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1, minWidth: 260 }}>
          Scanned {relativeTime(r.scannedAt)} with Trivy {r.trivyVersion ?? ""}
          {r.dbUpdatedAt ? ` · database from ${relativeTime(r.dbUpdatedAt)}` : ""} · {r.packages} packages{r.os ? ` · ${r.os}` : ""}
          {r.javaSkipped === false ? ` · Java archives checked${r.javaDbUpdatedAt ? ` (Java database from ${relativeTime(r.javaDbUpdatedAt)})` : ""}` : ""}
        </Typography>
        {scanButton}
        <UpdateDatabaseButton />
        <SbomMenu imageId={imageId} name={r.ref || imageRef} />
      </Stack>
      {r.outdated && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          This result is from a vulnerability database over a week old. Scan again to see what's known now.
        </Alert>
      )}
      {r.staleDb && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          The engine couldn't download a newer vulnerability database, so an older one was used.
        </Alert>
      )}
      <JavaNotice
        r={r}
        engineId={engineId}
        engineName={activeEngine?.name ?? "this engine"}
        javaOn={settings.data?.java}
        onEnabled={() => void settings.reload()}
        jobRunning={dbJob?.kind === "java-db"}
      />
      {r.eosl && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {r.os ?? "The image's OS"} no longer gets security updates: vulnerabilities found later won't be fixed in it.
        </Alert>
      )}
      {total === 0 ? (
        <EmptyState icon={<GppGoodOutlinedIcon sx={{ fontSize: 48, color: "success.main" }} />} title="No known vulnerabilities">
          <Typography>
            None of the {r.packages} packages found has a known vulnerability.
          </Typography>
        </EmptyState>
      ) : (
        <>
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1.5 }} useFlexGap flexWrap="wrap">
            {SEVERITIES.filter((k) => r.counts[k]).map((k) => (
              <Box
                key={k}
                component="button"
                onClick={() => toggle(k)}
                aria-pressed={shown.has(k)}
                sx={{
                  cursor: "pointer",
                  border: 1,
                  borderColor: shown.has(k) ? color(k) : "divider",
                  bgcolor: shown.has(k) ? color(k) : "transparent",
                  color: shown.has(k) ? "#fff" : "text.secondary",
                  borderRadius: 1,
                  px: 1,
                  py: 0.25,
                  font: "inherit",
                  fontSize: 12,
                  fontWeight: 600,
                }}
              >
                {r.counts[k]} {SEVERITY_LABEL[k]}
              </Box>
            ))}
            <FormControlLabel
              control={<Switch size="small" checked={fixableOnly} onChange={(e) => setFixableOnly(e.target.checked)} />}
              label={`Fixable only (${r.fixable})`}
              sx={{ ml: 1 }}
            />
            <Box sx={{ flex: 1 }} />
            <SearchField value={search} onChange={setSearch} placeholder="Search CVE, package" />
          </Stack>
          <Paper variant="outlined" sx={{ overflow: "auto", flex: "0 1 auto", minHeight: 0 }}>
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: 90 }}>Severity</TableCell>
                  <TableCell>Vulnerability</TableCell>
                  <TableCell>Package</TableCell>
                  <TableCell sx={{ width: 160 }}>Installed</TableCell>
                  <TableCell sx={{ width: 160 }}>Fixed in</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rows.length === 0 && (
                  <TableRow>
                    <TableCell colSpan={5} sx={{ py: 5, textAlign: "center", color: "text.secondary" }}>
                      Nothing matches the filters.
                    </TableCell>
                  </TableRow>
                )}
                {rows.slice(0, limit).map((v, i) => (
                  <TableRow key={`${v.id}-${v.pkg}-${v.target}-${i}`} hover>
                    <TableCell>
                      <SeverityBadge sev={v.severity} />
                    </TableCell>
                    <TableCell sx={{ maxWidth: 420 }}>
                      {v.url ? (
                        <Link component="button" underline="hover" onClick={() => openExternal(v.url!)} sx={{ fontFamily: MONO, fontSize: 12.5 }}>
                          {v.id}
                        </Link>
                      ) : (
                        <Typography component="span" sx={{ fontFamily: MONO, fontSize: 12.5 }}>
                          {v.id}
                        </Typography>
                      )}
                      {v.title && (
                        <Typography variant="body2" color="text.secondary" noWrap title={v.title}>
                          {v.title}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell sx={{ maxWidth: 280 }}>
                      <Typography noWrap sx={{ fontWeight: 500 }} title={v.pkg}>
                        {v.pkg}
                      </Typography>
                      <Typography variant="body2" color="text.secondary" noWrap title={v.target}>
                        {v.target}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 12, wordBreak: "break-all" }}>{v.installed}</TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 12, wordBreak: "break-all" }}>
                      {v.fixed ?? (
                        <Tooltip title={v.status ? `Status: ${v.status.replace(/_/g, " ")}` : "No fixed version known"}>
                          <Typography component="span" color="text.disabled">
                            {v.status === "will_not_fix" ? "Won't fix" : "—"}
                          </Typography>
                        </Tooltip>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {rows.length > limit && (
              <Stack alignItems="center" sx={{ py: 1 }}>
                <Button onClick={() => setLimit((l) => l + PAGE)}>Show more ({rows.length - limit} left)</Button>
              </Stack>
            )}
          </Paper>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            {rows.length} of {total} shown
          </Typography>
        </>
      )}
    </Box>
  );
}
