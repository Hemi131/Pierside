/** Pieces the Builds pages share: the active engine, a build's status and its duration. */
import { useMemo } from "react";
import { CircularProgress, Stack, Typography } from "@mui/material";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutline";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import DoNotDisturbOnOutlinedIcon from "@mui/icons-material/DoNotDisturbOnOutlined";
import { useEngine } from "../../hooks/useEngine";
import type { EngineType } from "../../api/builds";
import type { RecordStatus } from "../../api/buildParse";

/** The active engine as the Builds pages need it (undefined until the backend said). */
export function useActiveEngine(): { id: string; type: EngineType; name: string } | undefined {
  const { engine } = useEngine();
  const meta = engine?.engine;
  const id = meta?.id;
  const type = meta?.type;
  const name = meta?.name ?? "";
  return useMemo(() => (id && type ? { id, type: type as EngineType, name } : undefined), [id, type, name]);
}

const LABEL: Record<RecordStatus, string> = { running: "Running", completed: "Completed", failed: "Failed", canceled: "Stopped", lost: "Connection lost" };

export function BuildStatus({ status, size = "small" }: { status: RecordStatus; size?: "small" | "medium" }) {
  const icon =
    status === "running" ? (
      <CircularProgress size={size === "small" ? 14 : 18} />
    ) : status === "completed" ? (
      <CheckCircleOutlineIcon color="success" fontSize={size} />
    ) : status === "failed" ? (
      <ErrorOutlineIcon color="error" fontSize={size} />
    ) : (
      <DoNotDisturbOnOutlinedIcon color="disabled" fontSize={size} />
    );
  return (
    <Stack direction="row" spacing={0.75} alignItems="center" component="span">
      {icon}
      <Typography component="span" variant="body1" color={status === "failed" ? "error" : undefined}>
        {LABEL[status]}
      </Typography>
    </Stack>
  );
}

/** 0.4s, 12.3s, 2m 05s, 1h 02m. */
export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—";
  const s = ms / 1000;
  if (s < 60) return `${s < 10 ? s.toFixed(1) : Math.round(s)}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(Math.round(s % 60)).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}
