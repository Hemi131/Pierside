import { useEffect, useState } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Divider, FormControlLabel, Stack, Switch, TextField, Typography } from "@mui/material";
import { getScannerSettings, javaDatabase, JAVA_DB_SIZE, saveScannerSettings, type ScannerSettings } from "../../api/scans";
import { useFeedback } from "../../components/Feedback";
import { MONO } from "../../theme";

/**
 * The scanner settings of one engine: whether Java archives are checked (Trivy's Java DB, a large download
 * on the engine), and where it gets the scanner (Trivy) and its databases from: empty = the defaults; a
 * company mirror (e.g. Nexus) otherwise. Per engine (engines reach different registries and have their
 * own disks), kept in the backend's /data/scanner.json. Named by id, so a switch while it's open doesn't
 * change another engine.
 */
export function ScannerSourceDialog({ open, engineId, onClose }: { open: boolean; engineId: string | undefined; onClose: () => void }) {
  const { toast, confirm } = useFeedback();
  const [current, setCurrent] = useState<ScannerSettings | null>(null);
  const [db, setDb] = useState("");
  const [image, setImage] = useState("");
  const [insecure, setInsecure] = useState(false);
  const [java, setJava] = useState(false);
  const [javaDb, setJavaDb] = useState("");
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
        setJava(s.java);
        setJavaDb(s.javaDbRepository ?? "");
      })
      .catch((e) => live && setError((e as Error).message));
    return () => void (live = false);
  }, [open, engineId]);

  const save = async () => {
    if (!current) return;
    const name = current.engineName;
    const switchedOn = java && !current.java;
    const switchedOff = !java && current.java;
    if (
      switchedOn &&
      !(await confirm({
        title: "Check Java archives?",
        message: `${name} downloads Trivy's Java database (an index of Maven Central) into the volume pierside-scan-cache: ${JAVA_DB_SIZE}. On a small server, mind its disk and traffic.`,
        confirmLabel: "Save and download",
      }))
    )
      return;
    setSaving(true);
    setError(null);
    let closed = false;
    try {
      await saveScannerSettings({
        engine: current.engine,
        dbRepository: db.trim() || null,
        scannerRepository: image.trim() || null,
        insecure,
        java,
        javaDbRepository: javaDb.trim() || null,
      });
      toast("success", `Scanner settings of ${name} saved`);
      onClose();
      closed = true;
      if (switchedOn) await javaDatabase(current.engine, true);
      if (
        switchedOff &&
        (await confirm({
          title: "Remove the Java database?",
          message: `Java archives are no longer checked on ${name}. Remove its Java database from the volume pierside-scan-cache too? That frees about 1.6 GB; switching Java on again downloads it again (about 1 GB).`,
          confirmLabel: "Remove",
          destructive: true,
        }))
      )
        await javaDatabase(current.engine, false);
    } catch (e) {
      if (closed) toast("error", `Java database of ${name}: ${(e as Error).message}`);
      else setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const d = current?.defaults;
  return (
    <Dialog open={open} onClose={saving ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Scanner settings{current ? ` of ${current.engineName}` : ""}</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Only for this engine: each engine has its own.
        </Typography>
        <FormControlLabel
          sx={{ mb: 1.5 }}
          control={<Switch checked={java} disabled={saving || !current} onChange={(e) => setJava(e.target.checked)} />}
          label={
            <span>
              Also check Java archives (JAR, WAR, …)
              <Typography variant="body2" color="text.secondary" component="span" display="block">
                With Trivy's Java database, an index of Maven Central: {JAVA_DB_SIZE}, on this engine. Off, Java archives are only counted.
              </Typography>
            </span>
          }
        />
        <Divider sx={{ mb: 2 }} />
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Where the engine downloads Trivy and its databases from, for example a company mirror. Leave a field empty for the default.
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
          {(java || javaDb) && (
            <TextField
              fullWidth
              label="Java database repository"
              placeholder="nexus.example.com:8443/aquasec/trivy-java-db"
              value={javaDb}
              disabled={saving || !current}
              onChange={(e) => setJavaDb(e.target.value)}
              helperText={`Default: ${d?.javaDbRepository ?? "…"}. Without a tag, :1 is used.`}
              InputProps={{ sx: { fontFamily: MONO } }}
            />
          )}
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
                  For a registry with a company certificate: the downloads (Trivy's --insecure) and the check for a newer database.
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
            setJavaDb("");
          }}
          disabled={saving || !current}
          sx={{ mr: "auto" }}
        >
          Default sources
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
