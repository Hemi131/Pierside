/**
 * About → Export settings… / Import settings… (api/settingsTransfer.ts, backend services/settingsxfer.py).
 * Export: the sections to take, and optionally the SSH keys and passwords, sealed with a password.
 * Import: a preview of what the file holds and what it would change here, a choice per section and per
 * conflict (Skip by default: nothing here is replaced or deleted unless chosen), then the result; closing
 * reloads the page so every view shows the imported settings.
 */
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControlLabel,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import UploadFileIcon from "@mui/icons-material/UploadFile";
import { ApiError } from "../api/ddclient";
import { saveBlob } from "../api/download";
import { allPrefs, applyPrefs } from "../api/prefs";
import {
  exportSettings,
  fileName,
  getSections,
  importSettings,
  ImportResult,
  Preview,
  previewSettings,
  readSettingsFile,
  SECTION_HELP,
  SectionCount,
  SectionId,
  SettingsFile,
  sourceText,
} from "../api/settingsTransfer";
import { useFeedback } from "./Feedback";

const MIN_PASSWORD = 8;
const errorText = (e: unknown) => String((e as Error)?.message ?? e);

function SectionLabel({ label, count, help }: { label: string; count: number | null; help: string }) {
  return (
    <Box sx={{ py: 0.25 }}>
      <Typography>
        {label}
        {count !== null && (
          <Typography component="span" color="text.secondary">
            {" "}
            · {count}
          </Typography>
        )}
      </Typography>
      <Typography variant="body2" color="text.secondary">
        {help}
      </Typography>
    </Box>
  );
}

export function SettingsExportDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { toast } = useFeedback();
  const [sections, setSections] = useState<SectionCount[] | null>(null);
  const [chosen, setChosen] = useState<Set<SectionId>>(new Set());
  const [withSecrets, setWithSecrets] = useState(false);
  const [password, setPassword] = useState("");
  const [repeat, setRepeat] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const viewCount = Object.keys(allPrefs()).length;

  useEffect(() => {
    if (!open) return;
    setSections(null);
    setError(null);
    setWithSecrets(false);
    setPassword("");
    setRepeat("");
    getSections().then(
      (r) => {
        setSections(r.sections);
        setChosen(new Set(r.sections.filter((s) => s.default && (s.count ?? viewCount) > 0).map((s) => s.id)));
      },
      (e) => setError(errorText(e)),
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const count = (s: SectionCount) => (s.id === "viewPrefs" ? viewCount : s.count);
  const engines = sections?.find((s) => s.id === "sshEngines")?.count ?? 0;
  const secretsShown = chosen.has("sshEngines") && engines > 0;
  const sealing = secretsShown && withSecrets;
  const passwordProblem = !sealing ? null : password.length < MIN_PASSWORD ? `At least ${MIN_PASSWORD} characters` : password !== repeat ? "The passwords differ" : null;

  const toggle = (id: SectionId, on: boolean) =>
    setChosen((cur) => {
      const next = new Set(cur);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const ids = [...chosen];
      const file = await exportSettings(ids, sealing ? password : null, chosen.has("viewPrefs") ? allPrefs() : null);
      saveBlob(new Blob([JSON.stringify(file, null, 1)], { type: "application/json" }), fileName());
      toast("success", sealing ? "Settings exported, with SSH keys and passwords (sealed with your password)" : "Settings exported");
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Export settings</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          One file to import in Pierside elsewhere: the app, an extension, another local engine or another computer. Scan results, build history and notifications stay here.
        </Typography>
        {!sections && !error && <CircularProgress size={20} sx={{ my: 2 }} />}
        {sections && (
          <Stack>
            {sections.map((s) => {
              const n = count(s);
              return (
                <FormControlLabel
                  key={s.id}
                  sx={{ alignItems: "flex-start", mt: 0.5 }}
                  disabled={busy || n === 0}
                  control={<Checkbox size="small" checked={chosen.has(s.id)} onChange={(e) => toggle(s.id, e.target.checked)} sx={{ mt: -0.25 }} />}
                  label={<SectionLabel label={s.label} count={s.id === "general" ? null : n} help={SECTION_HELP[s.id]} />}
                />
              );
            })}
          </Stack>
        )}
        {secretsShown && (
          <>
            <Divider sx={{ my: 2 }} />
            <FormControlLabel
              sx={{ alignItems: "flex-start" }}
              disabled={busy}
              control={<Checkbox size="small" checked={withSecrets} onChange={(e) => setWithSecrets(e.target.checked)} sx={{ mt: -0.25 }} />}
              label={
                <Box sx={{ py: 0.25 }}>
                  <Typography>Include SSH keys and passwords</Typography>
                  <Typography variant="body2" color="text.secondary">
                    Encrypted with a password you choose, which the import asks for. Without them, each SSH engine needs its key or password again after the import (Engines →
                    Sign in).
                  </Typography>
                </Box>
              }
            />
            {withSecrets && (
              <Stack spacing={1.5} sx={{ mt: 1.5, ml: 4 }}>
                <TextField size="small" type="password" label="Password" value={password} onChange={(e) => setPassword(e.target.value)} disabled={busy} autoComplete="new-password" />
                <TextField
                  size="small"
                  type="password"
                  label="Repeat the password"
                  value={repeat}
                  onChange={(e) => setRepeat(e.target.value)}
                  disabled={busy}
                  autoComplete="new-password"
                  error={!!repeat && !!passwordProblem}
                  helperText={repeat ? passwordProblem ?? " " : " "}
                />
                <Alert severity="warning">
                  Anyone with this file and the password can log in to your servers. Pierside can't recover a forgotten password; use a strong one and keep the file safe.
                </Alert>
              </Stack>
            )}
          </>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Box sx={{ flex: 1 }} />
        {busy && <CircularProgress size={18} />}
        <Button variant="contained" onClick={() => void run()} disabled={busy || !sections || chosen.size === 0 || !!passwordProblem}>
          Export…
        </Button>
      </DialogActions>
    </Dialog>
  );
}

function EnginesMap({ preview, importingEngines }: { preview: Preview; importingEngines: boolean }) {
  const rows = preview.engines.filter((e) => e.how !== "local");
  if (!rows.length) return null;
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="subtitle2">Engines in the file</Typography>
      {rows.map((e) => (
        <Typography key={e.id} variant="body2" color={e.how === "skipped" ? "text.secondary" : "text.primary"}>
          {e.name}:{" "}
          {e.how === "existing"
            ? `already here${e.toName !== e.name ? ` as ${e.toName}` : ""}`
            : e.how === "new"
              ? `added${e.toName !== e.name ? ` as ${e.toName}` : ""}`
              : importingEngines
                ? "not in the file's SSH engines; its settings are skipped"
                : "not imported (tick SSH engines); its settings are skipped"}
        </Typography>
      ))}
    </Box>
  );
}

export function SettingsImportDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const fileInput = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<SettingsFile | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [chosen, setChosen] = useState<Set<SectionId>>(new Set());
  const [replace, setReplace] = useState<Set<string>>(new Set());
  const [password, setPassword] = useState("");
  const [unlocked, setUnlocked] = useState<string | null>(null);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ImportResult | null>(null);

  useEffect(() => {
    if (!open) return;
    setFile(null);
    setPreview(null);
    setReplace(new Set());
    setPassword("");
    setUnlocked(null);
    setPasswordError(null);
    setError(null);
    setResult(null);
  }, [open]);

  const load = async (f: File | undefined) => {
    if (!f) return;
    setBusy(true);
    setError(null);
    setPreview(null);
    setUnlocked(null);
    setPassword("");
    try {
      const parsed = await readSettingsFile(f);
      const p = await previewSettings(parsed, null, null);
      setFile(parsed);
      setPreview(p);
      setChosen(new Set(p.sections.filter((s) => s.default && s.count > 0).map((s) => s.id)));
      setReplace(new Set());
    } catch (e) {
      setFile(null);
      setError(errorText(e));
    } finally {
      setBusy(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  };

  // Which sections are ticked decides whether the file's SSH engines exist for the others: preview again.
  const refresh = async (nextChosen: Set<SectionId>, pw: string | null) => {
    if (!file) return;
    setBusy(true);
    try {
      setPreview(await previewSettings(file, pw, [...nextChosen]));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const toggle = (id: SectionId, on: boolean) => {
    const next = new Set(chosen);
    if (on) next.add(id);
    else next.delete(id);
    setChosen(next);
    if (id === "sshEngines") void refresh(next, unlocked);
  };

  const unlock = async () => {
    if (!file) return;
    setBusy(true);
    setPasswordError(null);
    try {
      setPreview(await previewSettings(file, password, [...chosen]));
      setUnlocked(password);
    } catch (e) {
      if (e instanceof ApiError && (e.detail as { badPassword?: boolean } | undefined)?.badPassword) setPasswordError("Wrong password");
      else setPasswordError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const setChoice = (key: string, value: "skip" | "replace") =>
    setReplace((cur) => {
      const next = new Set(cur);
      if (value === "replace") next.add(key);
      else next.delete(key);
      return next;
    });

  const run = async () => {
    if (!file || !preview) return;
    setBusy(true);
    setError(null);
    try {
      const sections = [...chosen];
      const keys = preview.sections.filter((s) => chosen.has(s.id)).flatMap((s) => s.conflicts.map((c) => c.key)).filter((k) => replace.has(k));
      const r = await importSettings(file, unlocked, sections, keys);
      if (r.viewPrefs) await applyPrefs(r.viewPrefs);
      setResult(r);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const finish = () => {
    if (result) window.location.reload(); // every view reads the imported settings afresh
    else onClose();
  };

  const sshInFile = preview?.sections.some((s) => s.id === "sshEngines" && s.count > 0);

  return (
    <Dialog open={open} onClose={busy ? undefined : finish} maxWidth="sm" fullWidth>
      <DialogTitle>Import settings</DialogTitle>
      <DialogContent>
        {result ? (
          <>
            <Alert severity={result.sections.some((s) => s.failed.length) ? "warning" : "success"} sx={{ mb: 2 }}>
              {result.sections.some((s) => s.failed.length) ? "Imported, with problems." : "Imported."} Pierside reloads when you close this.
            </Alert>
            {result.sections.map((s) => (
              <Box key={s.id} sx={{ mb: 1 }}>
                <Typography>{s.label}</Typography>
                <Typography variant="body2" color="text.secondary">
                  {[s.added && `${s.added} added`, s.replaced && `${s.replaced} replaced`, s.skipped && `${s.skipped} kept as they were`].filter(Boolean).join(", ") || "Nothing to change"}
                </Typography>
                {s.failed.map((f) => (
                  <Typography key={f} variant="body2" color="error">
                    {f}
                  </Typography>
                ))}
              </Box>
            ))}
            {chosen.has("sshEngines") && sshInFile && !unlocked && (
              <Alert severity="info" sx={{ mt: 1 }}>
                The SSH engines came without keys or passwords: sign in to each on the Engines page.
              </Alert>
            )}
          </>
        ) : (
          <>
            <Typography variant="body2" color="text.secondary">
              Settings from a file exported in Pierside. Nothing here is deleted; where the file and this Pierside differ, you choose.
            </Typography>
            <Button sx={{ mt: 1.5 }} variant="outlined" startIcon={<UploadFileIcon />} disabled={busy} onClick={() => fileInput.current?.click()}>
              {file ? "Choose another file…" : "Choose file…"}
            </Button>
            <input ref={fileInput} type="file" accept=".json,application/json" hidden onChange={(e) => void load(e.target.files?.[0])} />
            {busy && !preview && <CircularProgress size={18} sx={{ ml: 2, verticalAlign: "middle" }} />}
            {preview && (
              <>
                <Typography variant="body2" sx={{ mt: 1.5 }}>
                  {sourceText(preview)}
                </Typography>
                {preview.notes.map((n) => (
                  <Typography key={n} variant="body2" color="text.secondary">
                    {n}
                  </Typography>
                ))}
                {preview.secrets !== "none" && (
                  <Box sx={{ mt: 2 }}>
                    {preview.secrets === "unlocked" ? (
                      <Alert severity="success">The SSH keys and passwords in the file are unlocked and will be imported.</Alert>
                    ) : (
                      <>
                        <Typography variant="body2">The file holds SSH keys and passwords. Enter the password it was exported with, or import without them.</Typography>
                        <Stack direction="row" spacing={1} alignItems="flex-start" sx={{ mt: 1 }}>
                          <TextField
                            size="small"
                            type="password"
                            label="Password"
                            value={password}
                            onChange={(e) => (setPassword(e.target.value), setPasswordError(null))}
                            onKeyDown={(e) => e.key === "Enter" && password && void unlock()}
                            error={!!passwordError}
                            helperText={passwordError ?? " "}
                            sx={{ flex: 1 }}
                            disabled={busy}
                            autoComplete="off"
                          />
                          <Button variant="outlined" onClick={() => void unlock()} disabled={busy || !password} sx={{ mt: 0.25 }}>
                            Unlock
                          </Button>
                        </Stack>
                      </>
                    )}
                  </Box>
                )}
                <Divider sx={{ my: 2 }} />
                <Stack>
                  {preview.sections.map((s) => (
                    <Box key={s.id} sx={{ mb: 1 }}>
                      <FormControlLabel
                        sx={{ alignItems: "flex-start" }}
                        disabled={busy || s.count === 0}
                        control={<Checkbox size="small" checked={chosen.has(s.id)} onChange={(e) => toggle(s.id, e.target.checked)} sx={{ mt: -0.25 }} />}
                        label={<SectionLabel label={s.label} count={s.id === "general" ? null : s.count} help={SECTION_HELP[s.id]} />}
                      />
                      {chosen.has(s.id) && (s.notes.length > 0 || s.conflicts.length > 0) && (
                        <Box sx={{ ml: 4 }}>
                          {s.notes.map((n) => (
                            <Typography key={n} variant="body2" color="text.secondary">
                              {n}
                            </Typography>
                          ))}
                          {s.conflicts.map((c) => (
                            <Stack key={c.key} direction="row" spacing={1} alignItems="center" sx={{ mt: 0.75 }}>
                              <Box sx={{ flex: 1, minWidth: 0 }}>
                                <Typography variant="body2">{c.label}</Typography>
                                <Typography variant="body2" color="text.secondary">
                                  {c.detail}
                                </Typography>
                              </Box>
                              <ToggleButtonGroup size="small" exclusive value={replace.has(c.key) ? "replace" : "skip"} onChange={(_, v) => v && setChoice(c.key, v)} disabled={busy}>
                                <ToggleButton value="skip" sx={{ px: 1.25, py: 0.125, textTransform: "none" }}>
                                  Keep this one
                                </ToggleButton>
                                <ToggleButton value="replace" sx={{ px: 1.25, py: 0.125, textTransform: "none" }}>
                                  Take the file's
                                </ToggleButton>
                              </ToggleButtonGroup>
                            </Stack>
                          ))}
                        </Box>
                      )}
                    </Box>
                  ))}
                </Stack>
                <EnginesMap preview={preview} importingEngines={chosen.has("sshEngines")} />
              </>
            )}
          </>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {result ? (
          <Button variant="contained" onClick={finish}>
            Close and reload
          </Button>
        ) : (
          <>
            <Button variant="outlined" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Box sx={{ flex: 1 }} />
            {busy && preview && <CircularProgress size={18} />}
            <Button variant="contained" onClick={() => void run()} disabled={busy || !preview || chosen.size === 0}>
              {preview?.secrets === "locked" && chosen.has("sshEngines") && sshInFile ? "Import without keys" : "Import"}
            </Button>
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
