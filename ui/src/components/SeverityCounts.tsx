import { Box, CircularProgress, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { PHASE_LABEL, SEVERITIES, type ScanJob, type ScanSummary, type Severity } from "../api/scans";
import { relativeTime } from "../utils/format";

const LETTER: Record<Severity, string> = { critical: "C", high: "H", medium: "M", low: "L", unknown: "U" };
export const SEVERITY_LABEL: Record<Severity, string> = { critical: "Critical", high: "High", medium: "Medium", low: "Low", unknown: "Unknown" };

/** Background colours per severity (own choice: dark red → red → orange → amber → grey). */
export function useSeverityColor() {
  const dark = useTheme().palette.mode === "dark";
  return (s: Severity) =>
    ({
      critical: dark ? "#c62828" : "#a31515",
      high: dark ? "#e5534b" : "#d93025",
      medium: dark ? "#d9822b" : "#e37400",
      low: dark ? "#b8a000" : "#c49a00",
      unknown: dark ? "#6e7681" : "#8a8f98",
    })[s];
}

function Box1({ sev, n, faded }: { sev: Severity; n: number; faded: boolean }) {
  const color = useSeverityColor();
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        minWidth: 30,
        height: 18,
        px: 0.5,
        borderRadius: 0.5,
        fontSize: 11,
        fontWeight: 600,
        lineHeight: 1,
        color: n ? "#fff" : "text.disabled",
        bgcolor: n ? color(sev) : "action.hover",
        opacity: faded ? 0.55 : 1,
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {n}
      {LETTER[sev]}
    </Box>
  );
}

/**
 * Severity counts of an image's last scan, like Docker Desktop's: "1C 30H 113M 91L". `compact` shows
 * critical and high only (Containers list). A running scan shows a spinner; never scanned, a dash.
 * `onOpen` makes it a button (the image's Vulnerabilities tab); the click doesn't reach the row.
 */
export function SeverityCounts({ summary, job, compact = false, onOpen }: { summary?: ScanSummary; job?: ScanJob; compact?: boolean; onOpen?: () => void }) {
  const content = counts(summary, job, compact);
  if (!content || !onOpen) return content;
  return (
    <Box
      component="span"
      role="button"
      tabIndex={0}
      aria-label="Show vulnerabilities"
      onClick={(e) => {
        e.stopPropagation();
        e.preventDefault();
        onOpen();
      }}
      onKeyDown={(e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        e.stopPropagation();
        e.preventDefault();
        onOpen();
      }}
      sx={{ display: "inline-flex", cursor: "pointer", borderRadius: 0.5, "&:hover": { filter: "brightness(1.15)" }, "&:focus-visible": { outline: 2, outlineColor: "primary.main", outlineOffset: 1 } }}
    >
      {content}
    </Box>
  );
}

function counts(summary: ScanSummary | undefined, job: ScanJob | undefined, compact: boolean) {
  if (job) {
    return (
      <Tooltip title={`${PHASE_LABEL[job.phase]}…`}>
        <Stack direction="row" spacing={0.75} alignItems="center" component="span">
          <CircularProgress size={12} />
          {!compact && (
            <Typography variant="body2" color="text.secondary" component="span">
              {job.state === "queued" ? "Queued" : "Scanning"}
            </Typography>
          )}
        </Stack>
      </Tooltip>
    );
  }
  if (!summary) {
    return compact ? null : (
      <Tooltip title="Not scanned yet">
        <Typography component="span" color="text.disabled">
          —
        </Typography>
      </Tooltip>
    );
  }
  const shown = compact ? (["critical", "high"] as Severity[]) : SEVERITIES.slice(0, 4);
  const total = SEVERITIES.reduce((s, k) => s + summary.counts[k], 0);
  const tip = [
    total ? SEVERITIES.filter((k) => summary.counts[k]).map((k) => `${summary.counts[k]} ${SEVERITY_LABEL[k].toLowerCase()}`).join(", ") : "No known vulnerabilities",
    summary.fixable ? `${summary.fixable} with a fix` : null,
    `Scanned ${relativeTime(summary.scannedAt)}`,
    summary.outdated ? "The vulnerability database it used is over a week old: scan again" : null,
    summary.staleDb ? "Scanned with an old database (the engine couldn't download a new one)" : null,
    summary.eosl ? "The image's OS no longer gets security updates" : null,
    (summary.javaSkipped ?? true) && summary.javaArchives
      ? `${summary.javaArchives} Java archive${summary.javaArchives === 1 ? "" : "s"} not checked`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
  if (compact && !summary.counts.critical && !summary.counts.high) return null;
  return (
    <Tooltip title={tip}>
      <Stack direction="row" spacing={0.5} component="span" sx={{ display: "inline-flex" }}>
        {shown.map((k) => (compact && !summary.counts[k] ? null : <Box1 key={k} sev={k} n={summary.counts[k]} faded={summary.outdated} />))}
      </Stack>
    </Tooltip>
  );
}
