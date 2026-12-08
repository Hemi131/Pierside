import { Box, LinearProgress, Stack, Typography } from "@mui/material";
import { formatBytes } from "../utils/format";
import { MONO } from "../theme";

export interface PullLayer {
  status: string;
  current: number;
  total: number;
}

/** A pull's progress as /ws/images/pull and /ws/containers/update send it: overall, then per layer. */
export function PullProgress({ status, layers }: { status: string; layers: Record<string, PullLayer> }) {
  const entries = Object.entries(layers);
  const total = entries.reduce((s, [, l]) => s + (l.total || 0), 0);
  const current = entries.reduce((s, [, l]) => s + Math.min(l.current || 0, l.total || 0), 0);
  const done = entries.filter(([, l]) => l.status === "Pull complete" || l.status === "Already exists").length;
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="body2" color="text.secondary" gutterBottom>
        {status}
        {entries.length > 0 && ` · ${done}/${entries.length} layers`}
        {total > 0 && ` · ${formatBytes(current)} / ${formatBytes(total)}`}
      </Typography>
      <LinearProgress variant={total > 0 ? "determinate" : "indeterminate"} value={total > 0 ? (current / total) * 100 : undefined} />
      <Stack spacing={0.5} sx={{ mt: 1.5, maxHeight: 220, overflow: "auto" }}>
        {entries.map(([id, l]) => (
          <Stack key={id} direction="row" spacing={1.5} alignItems="center">
            <Typography sx={{ fontFamily: MONO, fontSize: 12, width: 100 }}>{id}</Typography>
            <Box sx={{ flex: 1 }}>
              <LinearProgress
                variant={l.total ? "determinate" : "indeterminate"}
                value={l.total ? (Math.min(l.current, l.total) / l.total) * 100 : undefined}
                color={l.status === "Pull complete" || l.status === "Already exists" ? "success" : "primary"}
              />
            </Box>
            <Typography variant="body2" color="text.secondary" sx={{ width: 150 }} noWrap>
              {l.status}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}
