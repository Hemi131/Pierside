import { useEffect, useRef, useState } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, IconButton, InputAdornment, Stack, TextField, Typography } from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import SearchIcon from "@mui/icons-material/Search";
import { searchHub, type HubResult, type HubSearch, type RepoTag } from "../../api/registries";
import { wsUrl } from "../../api/ws";
import { useFeedback } from "../../components/Feedback";
import { PullLayer, PullProgress } from "../../components/PullProgress";
import { useEngine } from "../../hooks/useEngine";
import { MONO } from "../../theme";
import { HubSearchResults } from "./HubSearchResults";
import { registryArch, TagPicker, wrongArch } from "./TagPicker";

type Layer = PullLayer;

/** A full reference (pulled as typed) rather than words to search Docker Hub for. */
export function looksLikeReference(text: string): boolean {
  return /[/:@]/.test(text.trim());
}

/** The repository of a reference, without its tag or digest ("ghcr.io/o/r:1" -> "ghcr.io/o/r"). */
export function repoOf(ref: string): string {
  const noDigest = ref.trim().split("@")[0];
  const slash = noDigest.lastIndexOf("/");
  const colon = noDigest.lastIndexOf(":");
  return colon > slash ? noDigest.slice(0, colon) : noDigest;
}

/**
 * Pull an image: search Docker Hub (Hub's own search, through the backend) and pick a tag, or type a
 * full reference and pull it at once. Per-layer progress over WS /ws/images/pull; a registry that wants a
 * login gets the engine's docker login (services/credentials.py), shown as "Reading your docker login…".
 */
export function PullDialog({ open, onClose, initialRef = "" }: { open: boolean; onClose: () => void; initialRef?: string }) {
  const { toast } = useFeedback();
  const { engine } = useEngine();
  const arch = registryArch(engine?.info?.arch);
  const [text, setText] = useState(initialRef);
  const [repo, setRepo] = useState<string | null>(null); // choosing a tag of this repository
  const [tag, setTag] = useState<RepoTag | null>(null);
  const [pages, setPages] = useState<HubSearch[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [status, setStatus] = useState("");
  const [layers, setLayers] = useState<Record<string, Layer>>({});
  const [error, setError] = useState<string | null>(null);
  const ws = useRef<WebSocket | null>(null);
  const searchSeq = useRef(0);

  useEffect(() => {
    if (open) {
      setText(initialRef);
      setRepo(null);
      setTag(null);
      setPages([]);
      setSearchError(null);
      setStatus("");
      setLayers({});
      setError(null);
    }
  }, [open, initialRef]);

  useEffect(() => () => ws.current?.close(), []);

  const query = text.trim();
  const searchable = !repo && query.length >= 2 && !looksLikeReference(query);

  const runSearch = (q: string, page: number) => {
    const my = ++searchSeq.current;
    setSearching(true);
    setSearchError(null);
    searchHub(q, page).then(
      (r) => {
        if (my !== searchSeq.current) return;
        setPages((p) => (page === 0 ? [r] : [...p, r]));
        setSearching(false);
      },
      (e) => {
        if (my !== searchSeq.current) return;
        setSearchError((e as Error).message);
        setSearching(false);
      },
    );
  };

  // Docker Hub is searched once the user stops typing a plain word.
  useEffect(() => {
    if (!open || !searchable || running) {
      searchSeq.current++;
      setPages([]);
      setSearching(false);
      return;
    }
    const t = window.setTimeout(() => runSearch(query, 0), 400);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, query, searchable]);

  /** What Pull pulls now. */
  const target = repo ? (tag ? `${repo}:${tag.name}` : null) : query || null;

  const start = async () => {
    const r = target;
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

  const pick = (r: HubResult) => {
    setRepo(r.ref);
    setTag(null);
    setError(null);
  };

  const back = () => {
    setRepo(null);
    setTag(null);
    setError(null);
  };

  const entries = Object.entries(layers);
  const showProgress = (running || entries.length > 0) && !error;

  return (
    <Dialog open={open} onClose={running ? undefined : onClose} maxWidth="md" fullWidth>
      <DialogTitle>Pull an image</DialogTitle>
      <DialogContent>
        {repo ? (
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 0.5, mb: 1.5 }}>
            <IconButton size="small" onClick={back} disabled={running} aria-label="Back to the search">
              <ArrowBackIcon fontSize="small" />
            </IconButton>
            <Typography sx={{ fontFamily: MONO, fontWeight: 600 }} noWrap>
              {repo}
              {tag ? `:${tag.name}` : ""}
            </Typography>
          </Stack>
        ) : (
          <TextField
            autoFocus
            fullWidth
            label="Search Docker Hub or type an image"
            placeholder="e.g. nginx, postgres, ghcr.io/org/app:1.2"
            value={text}
            disabled={running}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && !running && void start()}
            sx={{ mt: 1, mb: 1.5 }}
            InputProps={{
              sx: { fontFamily: MONO },
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon fontSize="small" />
                </InputAdornment>
              ),
              endAdornment: looksLikeReference(query) && (
                <InputAdornment position="end">
                  <Button size="small" disabled={running} onClick={() => setRepo(repoOf(query))}>
                    Tags…
                  </Button>
                </InputAdornment>
              ),
            }}
          />
        )}
        {!showProgress && repo && <TagPicker repo={repo} arch={arch} selected={tag?.name ?? null} onSelect={setTag} />}
        {!showProgress && searchable && !searchError && (
          <HubSearchResults pages={pages} loading={searching} onPick={pick} onMore={() => runSearch(query, pages.length)} />
        )}
        {!showProgress && searchable && searchError && (
          <Alert severity="warning">
            {searchError}. Press Enter to pull “{query}” anyway.
          </Alert>
        )}
        {!showProgress && repo && wrongArch(tag, arch) && (
          <Alert severity="warning" sx={{ mt: 1.5 }}>
            {repo}:{tag?.name} has no image for this engine ({arch}). It may not run here, or only under emulation.
          </Alert>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
        {showProgress && <PullProgress status={status} layers={layers} />}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {!running && !repo && searchable && (
          <Typography variant="body2" color="text.secondary" sx={{ mr: "auto", pl: 1 }}>
            Enter pulls {query}:latest
          </Typography>
        )}
        <Button variant="outlined" onClick={() => (running ? ws.current?.close() : onClose())}>
          {running ? "Cancel" : "Close"}
        </Button>
        <Button variant="contained" onClick={() => void start()} disabled={running || !target}>
          {target && repo ? `Pull ${tag?.name}` : "Pull"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
