import { Box, Button, Typography } from "@mui/material";
import OpenInNewIcon from "@mui/icons-material/OpenInNew";
import { EmptyState } from "./common";
import { host } from "../host";

/** Shown when the standalone window is opened without a valid (unused, unexpired) link. */
export function StandaloneNoSession() {
  if (host.reconnect) {
    // Pierside's app: it can open a new session itself.
    return (
      <Box sx={{ height: "100vh", display: "flex", alignItems: "center", justifyContent: "center", bgcolor: "background.default" }}>
        <EmptyState icon={<OpenInNewIcon sx={{ fontSize: 48 }} />} title="Pierside's session ended">
          <Typography variant="body1" sx={{ mb: 2 }}>
            The link this window was opened with has expired or was already used.
          </Typography>
          <Button variant="contained" onClick={() => host.reconnect?.()}>
            Reconnect
          </Button>
        </EmptyState>
      </Box>
    );
  }
  return (
    <Box sx={{ height: "100vh", display: "flex", alignItems: "center", justifyContent: "center", bgcolor: "background.default" }}>
      <EmptyState icon={<OpenInNewIcon sx={{ fontSize: 48 }} />} title="Open Pierside from Rancher Desktop">
        <Typography variant="body1">
          This window needs a fresh link. In Rancher Desktop, open <b>Pierside</b> and click <b>Open in separate window</b> at the bottom of its sidebar.
          Links work once and expire after a minute.
        </Typography>
      </EmptyState>
    </Box>
  );
}
