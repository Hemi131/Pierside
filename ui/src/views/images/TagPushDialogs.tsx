/**
 * Add a tag to an image, and push a tag to its registry (feature: image tag and push).
 * The push runs the user's own docker CLI on this computer, or on an SSH engine's server (api/push.ts),
 * so the registry logins of that machine apply; Pierside never sees or keeps credentials.
 */
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  LinearProgress,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { useFeedback } from "../../components/Feedback";
import { useEngine } from "../../hooks/useEngine";
import { useHostInfo } from "../../hooks/useHostInfo";
import { CANCELLED, LOST, canPush, pushImage, tagImage } from "../../api/push";
import { explainPushError, hubName, PushProgress, refRegistry, type PushProblem } from "../../api/pushParse";
import type { Run } from "../../api/cli";
import { copyText } from "../../utils/format";
import { MONO } from "../../theme";

const PATH_PART = /^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$/;
const TAG = /^[\w][\w.-]{0,127}$/;

/** Why `text` isn't a name Docker accepts for a tag (null: it is); the backend has the last word. */
export function tagNameProblem(text: string): string | null {
  const t = text.trim();
  if (!t) return "Enter a name";
  if (/\s/.test(t)) return "No spaces in an image name";
  if (t.startsWith("-")) return "A name can't start with -";
  if (t.includes("@")) return "A tag, not a digest (name:tag)";
  const { registry } = refRegistry(t);
  const afterHost = registry !== "docker.io" || t.startsWith("docker.io/") ? t.slice(t.indexOf("/") + 1) : t;
  const colon = afterHost.lastIndexOf(":");
  const path = colon >= 0 ? afterHost.slice(0, colon) : afterHost;
  const tag = colon >= 0 ? afterHost.slice(colon + 1) : "latest";
  if (!path || !path.split("/").every((p) => PATH_PART.test(p))) return "Use lowercase letters, digits and . _ - in the name, / between its parts";
  if (!TAG.test(tag)) return "A tag has letters, digits, . _ - (up to 128), and doesn't start with . or -";
  return null;
}

/** Who pushes: "this computer" or the SSH engine's name (whose logins are used). */
function useWhere(): { type: "local" | "ssh" | undefined; where: string } {
  const { engine } = useEngine();
  const meta = engine?.engine;
  return { type: meta?.type, where: meta?.type === "ssh" ? `the server ${meta.name}` : "this computer" };
}

/** Why Push is off in this window (null: it works). */
export function usePushUnavailable(): string | null {
  const { type } = useWhere();
  const { hostName } = useHostInfo();
  return canPush(type) ? null : `Pushing uses your docker CLI's registry logins, so it works in Pierside's app or the ${hostName} tab, not in this window.`;
}

// ---- Tag ---------------------------------------------------------------------------------------

export function TagDialog({
  open,
  image,
  initial,
  onClose,
  onPush,
}: {
  open: boolean;
  /** The image to tag: a tag of it or its id. */
  image: string;
  initial: string;
  onClose: () => void;
  /** "Tag and push": the new tag, to push next. Absent: no such button. */
  onPush?: (ref: string) => void;
}) {
  const { toast } = useFeedback();
  const [name, setName] = useState(initial);
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setName(initial);
      setTouched(false);
      setError(null);
    }
  }, [open, initial]);

  const problem = tagNameProblem(name);
  const run = async (push: boolean) => {
    if (problem) return setTouched(true);
    setBusy(true);
    setError(null);
    try {
      const r = await tagImage(image, name.trim());
      toast("success", `Tagged as ${r.ref}`, { keep: false });
      onClose();
      if (push) onPush?.(r.ref);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Add a tag</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Another name for <Box component="span" sx={{ fontFamily: MONO }}>{image.startsWith("sha256:") ? image.slice(7, 19) : image}</Box>. To push it to a
          registry, start the name with the registry (and, for Docker Hub, your account).
        </Typography>
        <TextField
          autoFocus
          fullWidth
          label="New name"
          placeholder="registry.example.com/team/app:1.2 or account/app:latest"
          value={name}
          disabled={busy}
          onChange={(e) => (setName(e.target.value), setTouched(true))}
          onKeyDown={(e) => e.key === "Enter" && !busy && void run(false)}
          error={touched && !!problem}
          helperText={touched && problem ? problem : "name:tag; without a tag it is :latest"}
          InputProps={{ sx: { fontFamily: MONO } }}
        />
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
        {onPush && (
          <Button variant="outlined" onClick={() => void run(true)} disabled={busy || (touched && !!problem)}>
            Tag and push…
          </Button>
        )}
        <Button variant="contained" onClick={() => void run(false)} disabled={busy || (touched && !!problem)}>
          Tag
        </Button>
      </DialogActions>
    </Dialog>
  );
}

// ---- Push --------------------------------------------------------------------------------------

const MAX_OUTPUT = 300;

export function PushDialog({ open, refs, initial, onClose }: { open: boolean; refs: string[]; initial: string; onClose: () => void }) {
  const { toast } = useFeedback();
  const { type, where } = useWhere();
  const unavailable = usePushUnavailable();
  const [ref, setRef] = useState(initial);
  const [extra, setExtra] = useState<string[]>([]); // tags made here (Docker Hub account)
  const [running, setRunning] = useState(false);
  const [summary, setSummary] = useState<{ text: string | null; done: number; total: number }>({ text: null, done: 0, total: 0 });
  const [output, setOutput] = useState<string[]>([]);
  const [showOutput, setShowOutput] = useState(false);
  const [problem, setProblem] = useState<PushProblem | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [account, setAccount] = useState("");
  const run = useRef<Run | null>(null);

  useEffect(() => {
    if (open) {
      setRef(initial);
      setExtra([]);
      setSummary({ text: null, done: 0, total: 0 });
      setOutput([]);
      setShowOutput(false);
      setProblem(null);
      setFailed(null);
    }
  }, [open, initial]);
  useEffect(() => () => run.current?.cancel(), []);

  const start = async (target = ref) => {
    if (!type || unavailable) return;
    setRunning(true);
    setProblem(null);
    setFailed(null);
    setOutput([]);
    const progress = new PushProgress();
    setSummary({ text: "Starting…", done: 0, total: 0 });
    const lines: string[] = [];
    const r = pushImage(type, target, (l) => {
      lines.push(l.m);
      progress.feed(l.m);
      setOutput((o) => (o.length >= MAX_OUTPUT ? [...o.slice(-MAX_OUTPUT + 1), l.m] : [...o, l.m]));
      setSummary({ text: progress.summary(), done: progress.pushed, total: progress.total });
    });
    run.current = r;
    // SSH: the backend keeps the result in the notification center; locally the toast does.
    const keep = type !== "ssh";
    try {
      const code = await r.done;
      if (code === CANCELLED) return;
      if (code === LOST) return setFailed((lines[lines.length - 1] ?? "The connection to the server was lost").replace(/^Pierside: /, ""));
      if (code === 0) {
        toast("success", `Pushed ${target}${progress.digest ? ` (${progress.digest.slice(0, 19)}…)` : ""}`, { keep });
        onClose();
        return;
      }
      const p = explainPushError(lines, target, where);
      setProblem(p);
      setFailed(`docker push exited with code ${code}`);
      setShowOutput(!p);
      toast("error", `Push of ${target} failed${p ? `: ${p.text}` : ""}`, { keep });
    } catch (e) {
      setFailed((e as Error).message);
    } finally {
      run.current = null;
      setRunning(false);
    }
  };

  const tagForHub = async () => {
    const target = hubName(ref, account);
    if (tagNameProblem(target)) return setFailed(`${target}: ${tagNameProblem(target)}`);
    try {
      const r = await tagImage(ref, target);
      setExtra((x) => [...x, r.ref]);
      setRef(r.ref);
      void start(r.ref);
    } catch (e) {
      setFailed((e as Error).message);
    }
  };

  const all = [...new Set([...refs, ...extra])];
  const dest = refRegistry(ref);
  const pct = summary.total ? (summary.done / summary.total) * 100 : 0;

  return (
    <Dialog open={open} onClose={running ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Push to a registry</DialogTitle>
      <DialogContent>
        {all.length > 1 ? (
          <TextField select fullWidth label="Tag" value={ref} disabled={running} onChange={(e) => setRef(e.target.value)} sx={{ mt: 1 }} InputProps={{ sx: { fontFamily: MONO } }}>
            {all.map((t) => (
              <MenuItem key={t} value={t} sx={{ fontFamily: MONO }}>
                {t}
              </MenuItem>
            ))}
          </TextField>
        ) : (
          <Typography sx={{ fontFamily: MONO, mt: 1 }}>{ref}</Typography>
        )}
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
          Pushes to <b>{dest.hub ? "Docker Hub" : dest.registry}</b> ({dest.repo}) with the registry logins of {where}.
        </Typography>
        {unavailable && (
          <Alert severity="info" sx={{ mt: 2 }}>
            {unavailable}
          </Alert>
        )}
        {(running || summary.total > 0) && !problem && !failed && (
          <Box sx={{ mt: 2 }}>
            <Typography variant="body2" sx={{ mb: 0.5 }}>
              {summary.text ?? "Pushing…"}
            </Typography>
            <LinearProgress variant={summary.total ? "determinate" : "indeterminate"} value={pct} />
          </Box>
        )}
        {(problem || failed) && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {problem?.text ?? failed}
            {problem?.command && (
              <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 1 }}>
                <Box component="code" sx={{ fontFamily: MONO, px: 1, py: 0.25, borderRadius: 1, bgcolor: "action.hover" }}>
                  {problem.command}
                </Box>
                <Tooltip title="Copy">
                  <IconButton size="small" onClick={() => void copyText(problem.command!).then(() => toast("success", "Copied", { keep: false }))}>
                    <ContentCopyIcon fontSize="inherit" />
                  </IconButton>
                </Tooltip>
              </Stack>
            )}
            {problem?.needsAccount && (
              <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 1.5 }}>
                <TextField size="small" label="Docker Hub account" value={account} onChange={(e) => setAccount(e.target.value)} InputProps={{ sx: { fontFamily: MONO } }} />
                <Button variant="outlined" size="small" disabled={!account.trim() || running} onClick={() => void tagForHub()}>
                  Tag as {account.trim() ? hubName(ref, account) : "account/…"} and push
                </Button>
              </Stack>
            )}
          </Alert>
        )}
        {output.length > 0 && (
          <Box sx={{ mt: 1.5 }}>
            <Button size="small" onClick={() => setShowOutput((s) => !s)}>
              {showOutput ? "Hide output" : "Show output"}
            </Button>
            <Collapse in={showOutput}>
              <Box
                sx={{ fontFamily: MONO, fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-all", maxHeight: 220, overflow: "auto", p: 1, borderRadius: 1, bgcolor: "action.hover" }}
              >
                {output.join("\n")}
              </Box>
            </Collapse>
          </Box>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={() => (running ? run.current?.cancel() : onClose())}>
          {running ? "Cancel" : "Close"}
        </Button>
        <Button variant="contained" onClick={() => void start()} disabled={running || !!unavailable || !ref}>
          {problem || failed ? "Push again" : "Push"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

// ---- both, for a view ------------------------------------------------------------------------------

/** The Tag and Push dialogs of a view: `tag(image, tags)` / `push(ref, tags)` open them. */
export function useTagPush() {
  const [tagFor, setTagFor] = useState<{ image: string; initial: string; tags: string[] } | null>(null);
  const [pushFor, setPushFor] = useState<{ ref: string; tags: string[] } | null>(null);
  const unavailable = usePushUnavailable();
  const tag = (image: string, tags: string[]) => {
    const base = tags[0] ?? "";
    const colon = base.lastIndexOf(":");
    setTagFor({ image, initial: colon > base.lastIndexOf("/") ? base.slice(0, colon + 1) : base, tags });
  };
  const push = (ref: string, tags: string[]) => setPushFor({ ref, tags });
  const dialogs = (
    <>
      <TagDialog
        open={!!tagFor}
        image={tagFor?.image ?? ""}
        initial={tagFor?.initial ?? ""}
        onClose={() => setTagFor(null)}
        onPush={unavailable ? undefined : (ref) => setPushFor({ ref, tags: [...(tagFor?.tags ?? []), ref] })}
      />
      <PushDialog open={!!pushFor} refs={pushFor?.tags ?? []} initial={pushFor?.ref ?? ""} onClose={() => setPushFor(null)} />
    </>
  );
  return { tag, push, unavailable, dialogs };
}
