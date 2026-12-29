import { Box, LinearProgress, Stack, Typography } from "@mui/material";
import { formatBytes } from "../utils/format";
import { layerDone, layerPercent, PullLayer, pullTotals } from "../api/pullBars";
import { MONO } from "../theme";

export type { PullLayer };

/** A pull's progress as /ws/images/pull and /ws/containers/update send it: overall, then per layer. */
export function PullProgress({ status, layers }: { status: string; layers: Record<string, PullLayer> }) {
  const entries = Object.entries(layers);
  const { current, total, done, percent } = pullTotals(Object.values(layers));
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="body2" color="text.secondary" gutterBottom>
        {status}
        {entries.length > 0 && ` · ${done}/${entries.length} layers`}
        {total > 0 && ` · ${formatBytes(current)} / ${formatBytes(total)}`}
      </Typography>
      <LinearProgress variant={percent !== null ? "determinate" : "indeterminate"} value={percent ?? undefined} />
      <Stack spacing={0.5} sx={{ mt: 1.5, maxHeight: 220, overflow: "auto" }}>
        {entries.map(([id, l]) => (
          <Stack key={id} direction="row" spacing={1.5} alignItems="center">
            <Typography sx={{ fontFamily: MONO, fontSize: 12, width: 100 }}>{id}</Typography>
            <Box sx={{ flex: 1 }}>
              <LinearProgress
                variant={layerPercent(l) !== null ? "determinate" : "indeterminate"}
                value={layerPercent(l) ?? undefined}
                color={layerDone(l) ? "success" : "primary"}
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
