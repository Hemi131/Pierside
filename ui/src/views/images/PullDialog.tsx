import { useEffect, useRef, useState } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, TextField } from "@mui/material";
import { wsUrl } from "../../api/ws";
import { useFeedback } from "../../components/Feedback";
import { PullLayer, PullProgress } from "../../components/PullProgress";
import { MONO } from "../../theme";

type Layer = PullLayer;

/** Pull an image by reference with per-layer progress (WS /ws/images/pull). */
export function PullDialog({ open, onClose, initialRef = "" }: { open: boolean; onClose: () => void; initialRef?: string }) {
  const { toast } = useFeedback();
  const [ref, setRef] = useState(initialRef);
  const [running, setRunning] = useState(false);
  const [status, setStatus] = useState("");
  const [layers, setLayers] = useState<Record<string, Layer>>({});
  const [error, setError] = useState<string | null>(null);
  const ws = useRef<WebSocket | null>(null);

  useEffect(() => {
    if (open) {
      setRef(initialRef);
      setStatus("");
      setLayers({});
      setError(null);
    }
  }, [open, initialRef]);

  useEffect(() => () => ws.current?.close(), []);

  const start = async () => {
    const r = ref.trim();
    if (!r) return;
    setRunning(true);
    setError(null);
    setLayers({});
    setStatus("Starting…");
    try {
      const sock = new WebSocket(await wsUrl("/ws/images/pull", { ref: r }));
      ws.current = sock;
      let finished = false;
      sock.onmessage = (ev) => {
        const m = JSON.parse(ev.data);
        if (m.type === "progress") {
          setStatus(m.status);
          setLayers(m.layers);
        } else if (m.type === "done") {
          finished = true;
          setRunning(false);
          toast("success", `Pulled ${r}`, { keep: false });
          onClose();
        } else if (m.type === "error") {
          finished = true;
          setRunning(false);
          setError(m.message);
        }
      };
      sock.onclose = () => {
        if (!finished) {
          setRunning(false);
          setError((e) => e ?? "Connection closed before the pull finished");
        }
      };
    } catch (e) {
      setRunning(false);
      setError((e as Error).message);
    }
  };

  const entries = Object.entries(layers);

  return (
    <Dialog open={open} onClose={running ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Pull an image</DialogTitle>
      <DialogContent>
        <TextField
          autoFocus
          fullWidth
          label="Image"
          placeholder="e.g. nginx:latest, ghcr.io/org/app:1.2"
          value={ref}
          disabled={running}
          onChange={(e) => setRef(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && !running && void start()}
          sx={{ mt: 1 }}
          InputProps={{ sx: { fontFamily: MONO } }}
        />
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
        {(running || entries.length > 0) && !error && <PullProgress status={status} layers={layers} />}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={() => (running ? ws.current?.close() : onClose())}>
          {running ? "Cancel" : "Close"}
        </Button>
        <Button variant="contained" onClick={() => void start()} disabled={running || !ref.trim()}>
          Pull
        </Button>
      </DialogActions>
    </Dialog>
  );
}
