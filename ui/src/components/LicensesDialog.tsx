/** About → Open-source licenses: the texts shipped in the backend image and, in the app, its own. */
import { useEffect, useMemo, useRef, useState } from "react";
import { Alert, Box, Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle, IconButton, List, ListItemButton, ListItemText, ListSubheader, Tooltip } from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { api } from "../api/ddclient";
import { host } from "../host";
import { copyText } from "../utils/format";
import { MONO } from "../theme";
import { useFeedback } from "./Feedback";

interface Entry {
  key: string;
  group: string;
  title: string;
  /** The text, or how to get it. */
  load: () => Promise<string>;
}

const APP_TITLES: Record<string, string> = {
  "app.txt": "Rust crates compiled into the app",
  "webview2.txt": "Microsoft Edge WebView2 loader",
  "linux-libraries.txt": "Libraries and tools bundled in the AppImage",
  "engine.txt": "Pierside's own engine (Alpine packages)",
  "docker-cli.txt": "Docker CLI for terminals (downloaded on demand)",
  "go.txt": "Setup helper: Go standard library and runtime",
  LICENSE: "Pierside (Apache-2.0)",
  NOTICE: "Pierside NOTICE",
  "THIRD_PARTY_NOTICES.md": "Overview of third-party components",
};
const APP_ORDER = ["app.txt", "webview2.txt", "linux-libraries.txt", "engine.txt", "docker-cli.txt", "go.txt", "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"];

export function LicensesDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { toast } = useFeedback();
  const complete = useRef(false);
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [text, setText] = useState<string | null>(null);

  useEffect(() => {
    if (!open || complete.current) return;
    setError("");
    setEntries(null);
    let failed = false;
    let shown = true;
    const out: Entry[] = [];
    const appPart = host.appLicenses
      ? host.appLicenses().then(
          (files) => {
            const sorted = [...files].sort((a, b) => APP_ORDER.indexOf(a.name) - APP_ORDER.indexOf(b.name));
            for (const f of sorted) out.push({ key: `app:${f.name}`, group: "Desktop app", title: APP_TITLES[f.name] ?? f.name, load: async () => f.text });
          },
          (e) => {
            failed = true;
            if (shown) setError(`The app's own licence files couldn't be read: ${String((e as Error)?.message ?? e)}`);
          },
        )
      : Promise.resolve();
    const imagePart = api.get<{ name: string; title: string }[]>("/system/licenses").then(
      (files) => {
        for (const f of files)
          out.push({ key: `image:${f.name}`, group: "Backend and web UI (the image)", title: f.title, load: () => api.get<{ text: string }>(`/system/licenses/${encodeURIComponent(f.name)}`).then((r) => r.text) });
      },
      (e) => {
        failed = true;
        if (shown) setError((prev) => prev || `The backend's licence files couldn't be read: ${(e as Error).message}`);
      },
    );
    void Promise.all([appPart, imagePart]).then(() => {
      if (!shown) return;
      complete.current = !failed; // else read again when the dialog is opened again
      // The app's own files first, then the image's.
      out.sort((a, b) => (a.group === b.group ? 0 : a.group === "Desktop app" ? -1 : 1));
      setEntries(out);
      if (out.length) setSelected(out[0].key);
    });
    return () => {
      shown = false;
    };
  }, [open]);

  const current = useMemo(() => entries?.find((e) => e.key === selected) ?? null, [entries, selected]);
  useEffect(() => {
    if (!current) return;
    let live = true;
    setText(null);
    current.load().then(
      (t) => live && setText(t),
      (e) => live && setText(`Couldn't load this file: ${(e as Error).message}`),
    );
    return () => {
      live = false;
    };
  }, [current]);

  const groups = [...new Set((entries ?? []).map((e) => e.group))];

  return (
    <Dialog open={open} onClose={onClose} maxWidth="lg" fullWidth PaperProps={{ sx: { height: "85vh" } }}>
      <DialogTitle>Open-source licenses</DialogTitle>
      <DialogContent sx={{ display: "flex", gap: 2, minHeight: 0 }}>
        {!entries ? (
          <Box sx={{ m: "auto" }}>
            <CircularProgress size={28} />
          </Box>
        ) : (
          <>
            <List dense sx={{ width: 280, flexShrink: 0, overflowY: "auto" }}>
              {groups.map((g) => (
                <li key={g}>
                  <ul style={{ padding: 0 }}>
                    <ListSubheader disableSticky sx={{ lineHeight: "32px", px: 1 }}>
                      {g}
                    </ListSubheader>
                    {entries
                      .filter((e) => e.group === g)
                      .map((e) => (
                        <ListItemButton key={e.key} selected={e.key === selected} onClick={() => setSelected(e.key)} sx={{ borderRadius: 1 }}>
                          <ListItemText primary={e.title} />
                        </ListItemButton>
                      ))}
                  </ul>
                </li>
              ))}
            </List>
            <Box sx={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: 1 }}>
              {error && <Alert severity="warning">{error}</Alert>}
              <Box sx={{ position: "relative", flex: 1, minHeight: 0, borderRadius: 1, bgcolor: "action.hover" }}>
                {text === null ? (
                  current && <CircularProgress size={24} sx={{ position: "absolute", top: 16, left: 16 }} />
                ) : (
                  <>
                    <Box component="pre" sx={{ m: 0, p: 1.5, height: "100%", overflow: "auto", fontFamily: MONO, fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                      {text}
                    </Box>
                    <Tooltip title="Copy">
                      <IconButton size="small" onClick={() => void copyText(text).then(() => toast("success", "Copied", { keep: false }))} sx={{ position: "absolute", top: 6, right: 18 }} aria-label="Copy licence text">
                        <ContentCopyIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </>
                )}
              </Box>
            </Box>
          </>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={onClose}>
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}
