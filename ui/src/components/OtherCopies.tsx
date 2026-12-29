import { Alert, Button, Stack, Typography } from "@mui/material";
import { formatBytes } from "../utils/format";

/** In a copy dialog: the copies of other volumes / images still running, each with its own Cancel. */
export function OtherCopies({ jobs, onCancel, lost }: { jobs: { id: string; text: string; bytes: number; cancelling?: boolean }[]; onCancel: (id: string) => void; lost: boolean }) {
  return (
    <>
      {jobs.map((j) => (
        <Stack key={j.id} direction="row" alignItems="center" spacing={1}>
          <Typography variant="body2" color="text.secondary" sx={{ flex: 1, minWidth: 0, wordBreak: "break-all" }}>
            Also copying {j.text}
            {j.bytes > 0 ? ` (${formatBytes(j.bytes)} so far)` : ""}
          </Typography>
          <Button size="small" color="error" onClick={() => onCancel(j.id)} disabled={j.cancelling} aria-label={`Cancel copying ${j.text}`}>
            {j.cancelling ? "Cancelling…" : "Cancel"}
          </Button>
        </Stack>
      ))}
      {lost && <Alert severity="warning">Pierside's backend doesn't answer right now. The copy may still be running; its result will be under Notifications.</Alert>}
    </>
  );
}
