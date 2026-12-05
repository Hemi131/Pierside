import { useEffect, useState } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, Stack, Switch, TextField, Typography } from "@mui/material";
import { getScannerSettings, saveScannerSettings, type ScannerSettings } from "../../api/scans";
import { useFeedback } from "../../components/Feedback";
import { MONO } from "../../theme";

/**
 * Where one engine gets the scanner (Trivy) and its vulnerability database from: empty = the defaults; a
 * company mirror (e.g. Nexus) otherwise. Per engine (engines reach different registries), kept in the
 * backend's /data/scanner.json. Named by id, so a switch while it's open doesn't change another engine.
 */
export function ScannerSourceDialog({ open, engineId, onClose }: { open: boolean; engineId: string | undefined; onClose: () => void }) {
  const { toast } = useFeedback();
  const [current, setCurrent] = useState<ScannerSettings | null>(null);
  const [db, setDb] = useState("");
  const [image, setImage] = useState("");
  const [insecure, setInsecure] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open || !engineId) return;
    let live = true;
    setError(null);
    setCurrent(null);
    getScannerSettings(engineId)
      .then((s) => {
        if (!live) return;
        setCurrent(s);
        setDb(s.dbRepository ?? "");
        setImage(s.scannerRepository ?? "");
        setInsecure(s.insecure);
      })
      .catch((e) => live && setError((e as Error).message));
    return () => void (live = false);
  }, [open, engineId]);

  const save = async () => {
    if (!current) return;
    setSaving(true);
    setError(null);
    try {
      await saveScannerSettings({ engine: current.engine, dbRepository: db.trim() || null, scannerRepository: image.trim() || null, insecure });
      toast("success", `Scanner source of ${current.engineName} saved`);
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const d = current?.defaults;
  return (
    <Dialog open={open} onClose={saving ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Scanner source{current ? ` of ${current.engineName}` : ""}</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Where engines download Trivy and its vulnerability database from, for example a company mirror. Leave a field empty for the default. Only for this engine: each engine has its own.
        </Typography>
        <Stack spacing={2.5}>
          <TextField
            fullWidth
            label="Database repository"
            placeholder="nexus.example.com:8443/aquasec/trivy-db"
            value={db}
            disabled={saving || !current}
            onChange={(e) => setDb(e.target.value)}
            helperText={`Default: ${d?.dbRepository ?? "…"}. Without a tag, :2 is used.`}
            InputProps={{ sx: { fontFamily: MONO } }}
          />
          <TextField
            fullWidth
            label="Scanner image repository"
            placeholder="nexus.example.com:8443/aquasecurity/trivy"
            value={image}
            disabled={saving || !current}
            onChange={(e) => setImage(e.target.value)}
            helperText={
              d
                ? `Default: ${d.scannerRepository}. No tag: the engine pulls Trivy ${d.scannerTag} by its digest (${d.scannerDigest.slice(0, 19)}…), which the mirror must serve. The engine itself must trust this registry's certificate.`
                : " "
            }
            InputProps={{ sx: { fontFamily: MONO } }}
          />
          <FormControlLabel
            control={<Switch checked={insecure} disabled={saving || !current} onChange={(e) => setInsecure(e.target.checked)} />}
            label={
              <span>
                Skip TLS verification for the database
                <Typography variant="body2" color="text.secondary" component="span" display="block">
                  For a registry with a company certificate: the download (Trivy's --insecure) and the check for a newer database.
                </Typography>
              </span>
            }
          />
        </Stack>
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          onClick={() => {
            setDb("");
            setImage("");
            setInsecure(false);
          }}
          disabled={saving || !current}
          sx={{ mr: "auto" }}
        >
          Use defaults
        </Button>
        <Button variant="outlined" onClick={onClose} disabled={saving}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void save()} disabled={saving || !current}>
          Save
        </Button>
      </DialogActions>
    </Dialog>
  );
}
