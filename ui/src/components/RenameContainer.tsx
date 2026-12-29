/**
 * Rename a container: inline in the detail header (click the name) or from a ⋮ menu (dialog).
 * POST /containers/{id}/rename (backend services/containeredit.rename); no restart, port forwards follow.
 */
import { useState, useSyncExternalStore } from "react";
import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, IconButton, InputBase, Stack, TextField, Tooltip, Typography } from "@mui/material";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import type { Container } from "../api/types";
import { editUnavailable, NAME_RE, NAME_RULE, renameContainer } from "../api/containerEdit";
import { useEngine } from "../hooks/useEngine";
import { DialogBoundary } from "./ErrorBoundary";
import { useFeedback } from "./Feedback";

const COMPOSE_HINT = "Compose finds its containers by their labels, so the project keeps working; Compose gives it its own name back when it recreates it.";

/** Why `name` can't be used, or null (the container's own name is fine). */
function nameProblem(name: string, c: Container, all: Container[] | null): string | null {
  const n = name.trim();
  if (!n) return "A container needs a name";
  if (!NAME_RE.test(n)) return NAME_RULE;
  if (n !== c.name && all?.some((o) => o.name === n)) return `A container named "${n}" already exists`;
  return null;
}

function useRename() {
  const { toast } = useFeedback();
  return async (c: Container, name: string): Promise<boolean> => {
    const n = name.trim();
    if (n === c.name) return true;
    try {
      await renameContainer(c.id, n);
      toast("success", `${c.name} renamed to ${n}`);
      return true;
    } catch (e) {
      toast("error", (e as Error).message);
      return false;
    }
  };
}

/** The detail header's name: click (or the pencil) to rename, Enter saves, Esc cancels. */
export function RenameableName({ c }: { c: Container }) {
  const { containers } = useEngine();
  const rename = useRename();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(c.name);
  const [busy, setBusy] = useState(false);
  const blocked = editUnavailable(c);
  const problem = editing ? nameProblem(text, c, containers) : null;

  const start = () => {
    if (blocked) return;
    setText(c.name);
    setEditing(true);
  };
  const commit = async () => {
    if (problem) return;
    setBusy(true);
    const ok = await rename(c, text);
    setBusy(false);
    if (ok) setEditing(false);
  };

  if (!editing) {
    return (
      <Stack direction="row" alignItems="center" spacing={0.5} sx={{ minWidth: 0, "&:hover .rename-pencil": { opacity: 1 } }}>
        <Typography variant="h2" noWrap onClick={start} sx={{ cursor: blocked ? undefined : "text" }} title={blocked ? undefined : "Click to rename"}>
          {c.name}
        </Typography>
        {!blocked && (
          <Tooltip title="Rename">
            <IconButton className="rename-pencil" size="small" onClick={start} aria-label="Rename container" sx={{ opacity: 0, "&:focus-visible": { opacity: 1 } }}>
              <EditOutlinedIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
    );
  }
  return (
    <Box sx={{ minWidth: 0, flex: "0 1 420px" }}>
      <InputBase
        autoFocus
        fullWidth
        value={text}
        disabled={busy}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") void commit();
          if (e.key === "Escape") setEditing(false);
        }}
        // Looking something up in another window isn't a yes: what was typed stays until Enter or Esc.
        onBlur={() => !busy && text.trim() === c.name && setEditing(false)}
        inputProps={{ "aria-label": "New container name", "aria-invalid": !!problem }}
        sx={{ typography: "h2", px: 0.5, borderBottom: 2, borderColor: problem ? "error.main" : "primary.main" }}
      />
      <Typography variant="body2" color={problem ? "error" : "text.secondary"} sx={{ fontSize: 12 }}>
        {problem ?? (c.project ? `Enter to rename, Esc to cancel. ${COMPOSE_HINT}` : "Enter to rename, Esc to cancel")}
      </Typography>
    </Box>
  );
}

// ---- the dialog, for menus ----
let current: (Container & { seq: number }) | null = null;
let seq = 0;
const subs = new Set<() => void>();
export function openRenameContainer(c: Container) {
  current = { ...c, seq: ++seq };
  subs.forEach((s) => s());
}
function close() {
  current = null;
  subs.forEach((s) => s());
}
const subscribe = (cb: () => void) => {
  subs.add(cb);
  return () => void subs.delete(cb);
};

export function RenameContainerHost() {
  const c = useSyncExternalStore(subscribe, () => current);
  return c ? (
    <DialogBoundary key={c.seq} onClose={close}>
      <RenameDialog c={c} />
    </DialogBoundary>
  ) : null;
}

function RenameDialog({ c }: { c: Container }) {
  const { containers } = useEngine();
  const rename = useRename();
  const [text, setText] = useState(c.name);
  const [busy, setBusy] = useState(false);
  const problem = nameProblem(text, c, containers);
  const submit = async () => {
    if (problem) return;
    setBusy(true);
    if (await rename(c, text)) close();
    setBusy(false);
  };
  return (
    <Dialog open maxWidth="xs" fullWidth onClose={busy ? undefined : close}>
      <DialogTitle>Rename {c.name}</DialogTitle>
      <DialogContent>
        <TextField
          autoFocus
          fullWidth
          label="New name"
          value={text}
          disabled={busy}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && void submit()}
          onFocus={(e) => e.target.select()}
          error={!!problem && text.trim() !== c.name}
          helperText={problem && text.trim() !== c.name ? problem : "The container keeps running; port forwards follow it."}
          sx={{ mt: 1 }}
        />
        {c.project && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
            {COMPOSE_HINT}
          </Typography>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={close} disabled={busy}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void submit()} disabled={busy || !!problem || text.trim() === c.name}>
          Rename
        </Button>
      </DialogActions>
    </Dialog>
  );
}
