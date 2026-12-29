/**
 * Signing in to an SSH engine: one imported without its secrets, one whose password / passphrase wasn't
 * remembered across a restart of Pierside's backend, one whose server refused what Pierside had. From
 * the Engines page's Sign in…, the signed-out views (EngineGate, Engines at a glance), and a switch
 * (`activateEngine` asks through `requestSignIn` in engineApi.ts; `EngineSignInHost` in Layout answers,
 * then the switch goes on).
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
  FormControlLabel,
  Link,
  Stack,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import UploadFileIcon from "@mui/icons-material/UploadFile";
import { api } from "../api/ddclient";
import { dropEdits, mayLeave } from "../api/unsaved";
import { MONO } from "../theme";
import { DialogBoundary } from "./ErrorBoundary";
import { useFeedback } from "./Feedback";
import { EngineEntry, EngineList, onSignInRequest } from "../views/engines/engineApi";

/** Why the engine asks: from its sign-in state. */
function reasonText(e: EngineEntry): string | null {
  if (e.signIn === "refused") return "The server refused the password or key Pierside had. Pierside doesn't try again by itself (servers block an address after a few failed logins).";
  if (e.signIn !== "needed") return null;
  if (e.hasKey && e.keyEncrypted) return "Pierside doesn't have the passphrase of this engine's key: one that isn't remembered is kept only until Pierside restarts.";
  if (e.authKind === "password") return "Pierside doesn't have this engine's password: one that isn't remembered is kept only until Pierside restarts.";
  return "This engine was imported without its key or password.";
}

/** Sign in: the backend tests the key / password against the host key pinned when the engine was added
 *  before it keeps them. A key stays saved until it is removed; a password or passphrase is saved only
 *  with Remember, else kept in memory until Pierside's backend restarts. */
export function SignInDialog({ engine, onClose }: { engine: EngineEntry | null; onClose: (changed: boolean) => void }) {
  const { toast } = useFeedback();
  // "stored": the key Pierside has (its passphrase, if any); "key": a new key; "password".
  const [auth, setAuth] = useState<"stored" | "key" | "password">("key");
  const [privateKey, setPrivateKey] = useState("");
  const [passphrase, setPassphrase] = useState("");
  const [password, setPassword] = useState("");
  const [remember, setRemember] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!engine) return;
    setAuth(engine.hasKey ? "stored" : engine.authKind === "password" ? "password" : "key");
    setPrivateKey("");
    setPassphrase("");
    setPassword("");
    setRemember(engine.secret === "saved");
    setError(null);
  }, [engine]);

  const save = async () => {
    if (!engine) return;
    setBusy(true);
    setError(null);
    try {
      const body = auth === "stored" ? { passphrase, remember } : auth === "key" ? { privateKey, passphrase, remember } : { password, remember };
      await api.put(`/engines/${encodeURIComponent(engine.id)}/credentials`, body);
      toast("success", `Signed in to ${engine.name}`);
      onClose(true);
      if (engine.active && (await mayLeave())) {
        dropEdits();
        window.location.reload(); // its views start over, connected
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const ready = auth === "stored" ? !engine?.keyEncrypted || passphrase : auth === "key" ? privateKey.trim() : password;
  // Remember applies to a password or a passphrase (a key is always saved, until it is removed).
  const secret = auth === "password" ? password : passphrase;
  const offersRemember = auth === "password" || (auth === "stored" ? !!engine?.keyEncrypted : true);
  const reason = engine && reasonText(engine);
  return (
    <Dialog open={!!engine} onClose={busy ? undefined : () => onClose(false)} maxWidth="sm" fullWidth>
      <DialogTitle>Sign in to {engine?.name}</DialogTitle>
      <DialogContent>
        {reason && (
          <Alert severity={engine?.signIn === "refused" ? "warning" : "info"} sx={{ mb: 1.5 }}>
            {reason}
          </Alert>
        )}
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
          {engine?.user}@{engine?.host}:{engine?.port}. Pierside tests the connection with the server's host key it already knows before it keeps anything.
        </Typography>
        {auth === "stored" ? (
          <Stack spacing={1}>
            {engine?.keyEncrypted ? (
              <TextField fullWidth type="password" label="Key passphrase" value={passphrase} onChange={(e) => setPassphrase(e.target.value)} autoFocus />
            ) : (
              <Typography variant="body2">Pierside tries the key it has again.</Typography>
            )}
            <Box>
              <Link component="button" variant="body2" onClick={() => setAuth("key")}>
                Use another key or a password…
              </Link>
            </Box>
          </Stack>
        ) : (
          <>
            <Tabs value={auth} onChange={(_, v) => setAuth(v)} sx={{ minHeight: 32, mb: 1 }}>
              <Tab value="key" label="Private key" sx={{ minHeight: 32, py: 0 }} />
              <Tab value="password" label="Password" sx={{ minHeight: 32, py: 0 }} />
            </Tabs>
            {auth === "key" ? (
              <Stack spacing={1}>
                <TextField
                  multiline
                  minRows={3}
                  maxRows={6}
                  placeholder={"-----BEGIN OPENSSH PRIVATE KEY-----\n…"}
                  value={privateKey}
                  onChange={(e) => setPrivateKey(e.target.value)}
                  InputProps={{ sx: { fontFamily: MONO, fontSize: 11 } }}
                  autoFocus
                />
                <Stack direction="row" spacing={1} alignItems="center">
                  <Button size="small" startIcon={<UploadFileIcon />} onClick={() => fileInput.current?.click()}>
                    Load key file…
                  </Button>
                  <input ref={fileInput} type="file" hidden onChange={(e) => void e.target.files?.[0]?.text().then(setPrivateKey)} />
                  <TextField size="small" type="password" label="Key passphrase (if any)" value={passphrase} onChange={(e) => setPassphrase(e.target.value)} sx={{ flex: 1 }} />
                </Stack>
                {engine?.hasKey && (
                  <Box>
                    <Link component="button" variant="body2" onClick={() => setAuth("stored")}>
                      Use the key Pierside has
                    </Link>
                  </Box>
                )}
              </Stack>
            ) : (
              <TextField fullWidth type="password" label="Password" value={password} onChange={(e) => setPassword(e.target.value)} autoFocus />
            )}
          </>
        )}
        {offersRemember && <RememberChoice value={remember} onChange={setRemember} what={auth === "password" ? "password" : "passphrase"} disabled={!secret && auth !== "password"} />}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={() => onClose(false)} disabled={busy}>
          Cancel
        </Button>
        <Box sx={{ flex: 1 }} />
        {busy && <CircularProgress size={18} />}
        <Button variant="contained" onClick={() => void save()} disabled={busy || !ready}>
          Test and sign in
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** The Remember choice for a password or a key's passphrase (also in the Add engine dialog). */
export function RememberChoice({ value, onChange, what, disabled }: { value: boolean; onChange: (v: boolean) => void; what: "password" | "passphrase"; disabled?: boolean }) {
  return (
    <Box sx={{ mt: 1.5 }}>
      <FormControlLabel control={<Checkbox size="small" checked={value} onChange={(e) => onChange(e.target.checked)} disabled={disabled} />} label={`Remember the ${what}`} />
      <Typography variant="caption" color="text.secondary" component="div" sx={{ ml: 4, mt: -0.5 }}>
        {value ? "Saved in Pierside's data volume." : "Unticked, Pierside keeps it only until it restarts, then asks again."}
      </Typography>
    </Box>
  );
}

/** Answers the sign-in a switch or a signed-out view asks for (mounted once, in Layout). One dialog at
 *  a time: a second request for the same engine gets the open dialog's answer, one for another engine
 *  is answered "not signed in". */
export function EngineSignInHost() {
  const [engine, setEngine] = useState<EngineEntry | null>(null);
  const answers = useRef<((signedIn: boolean) => void)[]>([]);
  const openFor = useRef<string | null>(null);
  const close = (changed: boolean) => {
    setEngine(null);
    const waiting = answers.current;
    answers.current = [];
    openFor.current = null;
    waiting.forEach((answer) => answer(changed));
  };
  useEffect(
    () =>
      onSignInRequest(async (id, done) => {
        if (openFor.current !== null) {
          if (openFor.current === id) answers.current.push(done);
          else done(false);
          return;
        }
        openFor.current = id;
        answers.current = [done]; // others for this engine join while the list is read
        const found = await api.get<EngineList>("/engines").then(
          (l) => l.engines.find((e) => e.id === id) ?? null,
          () => null,
        );
        if (!found) {
          return close(false);
        }
        setEngine(found);
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );
  return (
    <DialogBoundary key={engine?.id ?? ""} onClose={() => close(false)}>
      <SignInDialog engine={engine} onClose={close} />
    </DialogBoundary>
  );
}
