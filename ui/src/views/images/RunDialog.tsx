/** "Run a new container" with Docker Desktop–style optional settings (components/ContainerSettingsForm). */
import { useEffect, useState } from "react";
import { Accordion, AccordionDetails, AccordionSummary, Button, Dialog, DialogActions, DialogContent, DialogTitle, Typography } from "@mui/material";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import { api } from "../../api/ddclient";
import { useFeedback } from "../../components/Feedback";
import { navigate } from "../../hooks/useRoute";
import { MONO } from "../../theme";
import type { ContainerSettings } from "../../api/containerEdit";
import { ContainerSettingsForm, settingsProblem } from "../../components/ContainerSettingsForm";

const EMPTY: ContainerSettings = {
  name: "",
  image: "",
  ports: [],
  volumes: [],
  env: [],
  restart: { name: "no", maxRetries: 0 },
  memory: 0,
  cpus: 0,
  cmd: null,
  entrypoint: null,
  networks: [],
  labels: [],
};

export function RunDialog({ image, open, onClose }: { image: string | null; open: boolean; onClose: () => void }) {
  const { toast } = useFeedback();
  const [form, setForm] = useState<ContainerSettings>(EMPTY);
  const [seq, setSeq] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open || !image) return;
    setForm({ ...EMPTY, image });
    setSeq((s) => s + 1);
    api
      .get<{ exposedPorts: string[]; volumes: string[] }>(`/images/${encodeURIComponent(image)}/run-defaults`)
      .then((d) => {
        setForm((f) => ({
          ...f,
          ports: d.exposedPorts.map((p) => ({ host: "", container: p, fixed: true })),
          volumes: d.volumes.map((t) => ({ source: "", target: t, readOnly: false, fixed: true })),
        }));
        setSeq((s) => s + 1);
      })
      .catch(() => undefined);
  }, [open, image]);

  const problem = settingsProblem(form, "run");

  const run = async () => {
    if (!image) return;
    setBusy(true);
    try {
      const r = await api.post<{ id: string }>("/images/run", {
        image,
        name: form.name,
        // Only publish ports with a host port or ones the user added explicitly.
        ports: form.ports.filter((p) => p.container && (p.host || !p.fixed)),
        volumes: form.volumes.filter((v) => v.source && v.target),
        env: form.env.filter((e) => e.key),
        restart: form.restart,
        memory: form.memory,
        cpus: form.cpus,
        cmd: form.cmd,
        entrypoint: form.entrypoint,
        networks: form.networks.filter((n) => n.name.trim()),
        labels: form.labels.filter((l) => l.key),
      });
      toast("success", `Container ${form.name || r.id.slice(0, 12)} started`);
      onClose();
      navigate("containers", r.id, "logs");
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>
        Run a new container
        <Typography variant="body2" color="text.secondary" sx={{ fontFamily: MONO, mt: 0.5 }}>
          {image}
        </Typography>
      </DialogTitle>
      <DialogContent>
        <Accordion defaultExpanded disableGutters variant="outlined" sx={{ "&:before": { display: "none" } }}>
          <AccordionSummary expandIcon={<ExpandMoreIcon />}>
            <Typography variant="h5">Optional settings</Typography>
          </AccordionSummary>
          <AccordionDetails>
            <ContainerSettingsForm key={seq} value={form} onChange={setForm} mode="run" disabled={busy} />
          </AccordionDetails>
        </Accordion>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {problem && (
          <Typography variant="body2" color="error" sx={{ flex: 1 }}>
            {problem}
          </Typography>
        )}
        <Button variant="outlined" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void run()} disabled={busy || !image || !!problem}>
          Run
        </Button>
      </DialogActions>
    </Dialog>
  );
}
