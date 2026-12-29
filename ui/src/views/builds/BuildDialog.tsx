/**
 * New build / Bake / Rebuild with changes: the options of `docker buildx build|bake`. One dialog host
 * (mounted in Layout) serves every caller through openBuild(). Starting a build closes it and opens the
 * build's page, where its output streams; the build goes on whatever page is shown (api/builds.ts).
 */
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import CloseIcon from "@mui/icons-material/Close";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import FolderOpenOutlinedIcon from "@mui/icons-material/FolderOpenOutlined";
import { host } from "../../host";
import { buildFacts, buildName, buildUnavailable, cliLine, cliOutput, commandArgs, startBuild, whereName, type BuildFacts, type BuildKind, type BuildRecipe } from "../../api/builds";
import { parseBakeList, parseBakePrint, parseTargets } from "../../api/buildParse";
import { cleanRecipe } from "../../api/buildCommands";
import { resolveIn } from "../../api/compose";
import { navigate } from "../../hooks/useRoute";
import { usePersistentState } from "../../hooks/usePersistentState";
import { DialogBoundary } from "../../components/ErrorBoundary";
import { useFeedback } from "../../components/Feedback";
import { copyText, shellFor } from "../../utils/format";
import { MONO } from "../../theme";
import { tagNameProblem } from "../images/TagPushDialogs";
import { useActiveEngine } from "./common";

export interface BuildRequest {
  kind: BuildKind;
  /** Prefilled options (Rebuild with changes); absent: the last ones used on this kind of engine. */
  recipe?: BuildRecipe;
  /** Start at once with `recipe` (Rebuild). */
  direct?: boolean;
}

// ---- tiny store: one dialog for the whole app ----
let current: (BuildRequest & { seq: number }) | null = null;
let seq = 0;
const subs = new Set<() => void>();
export function openBuild(req: BuildRequest) {
  current = { ...req, seq: ++seq };
  subs.forEach((s) => s());
}
function closeBuild() {
  current = null;
  subs.forEach((s) => s());
}
const subscribe = (cb: () => void) => {
  subs.add(cb);
  return () => void subs.delete(cb);
};

export function BuildDialogHost() {
  const req = useSyncExternalStore(subscribe, () => current);
  return req ? (
    <DialogBoundary key={req.seq} onClose={closeBuild}>
      <BuildDialog req={req} />
    </DialogBoundary>
  ) : null;
}

const PLATFORMS = ["linux/amd64", "linux/arm64", "linux/arm/v7", "linux/arm/v6", "linux/386", "linux/ppc64le", "linux/s390x", "linux/riscv64"];

function BuildDialog({ req }: { req: BuildRequest }) {
  const { kind } = req;
  const engine = useActiveEngine();
  const type = engine?.type ?? "local";
  const where = whereName(type, engine?.name);
  const { toast } = useFeedback();
  const [saved, setSaved] = usePersistentState<BuildRecipe>(`builds.last.${kind}.${type}`, { folder: "" });
  const [r, setR] = useState<BuildRecipe>(() => req.recipe ?? cleanRecipe(saved));
  const [facts, setFacts] = useState<BuildFacts | null>(null);
  const [factsError, setFactsError] = useState<string | null>(null);
  const [more, setMore] = useState(!!(r.platforms?.length || r.noCache || r.pull || r.extra || r.set?.length));
  const [stages, setStages] = useState<{ name: string; isDefault: boolean }[] | null>(null);
  const [bakeTargets, setBakeTargets] = useState<{ name: string; group: boolean; description: string }[] | null>(null);
  const [tagInput, setTagInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);
  const unavailable = buildUnavailable(engine?.type);

  const set = (patch: Partial<BuildRecipe>) => setR((x) => ({ ...x, ...patch }));

  useEffect(() => {
    if (!engine || unavailable) return;
    let alive = true;
    buildFacts(engine.type, engine.id, engine.name).then(
      (f) => alive && setFacts(f),
      (e) => alive && setFactsError((e as Error).message),
    );
    return () => {
      alive = false;
    };
  }, [engine, unavailable]);

  // The Dockerfile's stages / the bake file's targets, for the pickers (a quick read; nothing is built).
  const folder = r.folder.trim();
  const dockerfile = r.dockerfile?.trim() ?? "";
  const files = (r.bakeFiles ?? []).join("\n");
  useEffect(() => {
    if (!facts?.buildx || !folder || req.direct) return;
    let alive = true;
    const t = window.setTimeout(async () => {
      try {
        if (kind === "build") {
          const args = ["buildx", "build", "--builder", facts.builder, "--call=targets,format=json", "--progress=quiet"];
          if (dockerfile) args.push("-f", resolveIn(folder, dockerfile));
          const out = await cliOutput(type, [...args, folder]);
          if (alive) setStages(out.code === 0 ? parseTargets(out.stdout.join("\n")) : null);
        } else {
          const fileArgs = (r.bakeFiles ?? []).filter((f) => f.trim()).flatMap((f) => ["-f", f.trim()]);
          let out = await cliOutput(type, ["buildx", "bake", "--builder", facts.builder, ...fileArgs, "--list=type=targets,format=json"], folder);
          if (out.code === 0) {
            if (alive) setBakeTargets(parseBakeList(out.stdout.join("\n")));
          } else {
            out = await cliOutput(type, ["buildx", "bake", "--builder", facts.builder, ...fileArgs, "--print"], folder);
            if (alive) setBakeTargets(out.code === 0 ? parseBakePrint(out.stdout.join("\n")).map((name) => ({ name, group: false, description: "" })) : null);
          }
        }
      } catch {
        if (alive) {
          setStages(null);
          setBakeTargets(null);
        }
      }
    }, 600);
    return () => {
      alive = false;
      window.clearTimeout(t);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [facts, folder, dockerfile, files, kind, type]);

  const tags = r.tags ?? [];
  const tagProblem = tags.map((t) => (tagNameProblem(t) ? `${t}: ${tagNameProblem(t)}` : null)).find(Boolean) ?? null;
  const bakeWithoutBuildx = kind === "bake" && facts !== null && !facts.buildx;
  const problem = !folder ? "Choose the folder" : tagProblem ?? (bakeWithoutBuildx ? "Bake needs Docker Buildx" : null);
  const args = facts ? commandArgs(kind, r, facts) : null;
  const line = args ? cliLine(args, shellFor(type), kind === "bake" ? folder : "") : "";

  const start = async () => {
    if (!engine || !facts) return;
    setBusy(true);
    setError(null);
    try {
      const clean: BuildRecipe = { ...r, folder, buildArgs: (r.buildArgs ?? []).filter((a) => a.name.trim()) };
      const id = await startBuild({ engine: engine.type, engineId: engine.id, kind, recipe: clean, facts });
      if (!req.direct) setSaved(clean);
      closeBuild();
      navigate("builds", id, "logs");
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  // Rebuild: start as soon as the engine's facts are known, exactly once.
  useEffect(() => {
    if (!req.direct || !facts || started.current) return;
    started.current = true;
    void start();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [facts]);

  const pickFolder = async () => {
    const p = await host.pickPaths?.({ folder: true });
    if (p?.[0]) set({ folder: p[0] });
  };
  const pickDockerfile = async () => {
    const p = await host.pickPaths?.({});
    if (p?.[0]) set({ dockerfile: p[0] });
  };
  const pickBakeFile = async () => {
    const p = await host.pickPaths?.({ filters: [{ name: "Bake files", extensions: ["hcl", "json", "yml", "yaml"] }] });
    if (p?.[0]) set({ bakeFiles: [...(r.bakeFiles ?? []), p[0]], ...(folder ? {} : { folder: p[0].replace(/[\\/][^\\/]*$/, "") }) });
  };
  const canPick = type === "local" && !!host.pickPaths;

  const addTag = (text: string) => {
    const t = text.trim();
    if (t && !tags.includes(t)) set({ tags: [...tags, t] });
    setTagInput("");
  };
  const buildArgsRows = r.buildArgs ?? [];
  const setArg = (i: number, patch: Partial<{ name: string; value: string }>) => set({ buildArgs: buildArgsRows.map((a, j) => (j === i ? { ...a, ...patch } : a)) });

  const title = req.direct ? `Rebuild: ${buildName(kind, r)}` : kind === "bake" ? "Bake" : "New build";

  if (req.direct) {
    return (
      <Dialog open onClose={busy && !error ? undefined : closeBuild} maxWidth="xs" fullWidth>
        <DialogTitle>{title}</DialogTitle>
        <DialogContent>
          {error || factsError || unavailable ? (
            <Alert severity="error">{error ?? factsError ?? unavailable}</Alert>
          ) : (
            <Stack direction="row" spacing={1.5} alignItems="center">
              <CircularProgress size={18} />
              <Typography>Starting the build…</Typography>
            </Stack>
          )}
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button variant="outlined" onClick={closeBuild}>
            Close
          </Button>
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog open onClose={busy ? undefined : closeBuild} maxWidth="md" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {kind === "bake"
            ? `Runs docker buildx bake on ${where}, with its bake file (docker-bake.hcl, compose.yaml …) in the folder.`
            : `Runs docker buildx build on ${where}${type === "ssh" ? ", with a folder on the server" : ""}. The image goes into this engine.`}
        </Typography>
        {unavailable && <Alert severity="info" sx={{ mb: 2 }}>{unavailable}</Alert>}
        {factsError && (
          <Alert severity="error" sx={{ mb: 2 }}>
            Couldn't ask docker buildx on {where}: {factsError}
          </Alert>
        )}
        {facts && !facts.buildx && (
          <Alert severity={kind === "bake" ? "error" : "warning"} sx={{ mb: 2 }}>
            {facts.problem ??
              (kind === "bake"
                ? `Docker Buildx isn't installed on ${where}, and bake needs it. Install the buildx plugin (docker-buildx-plugin or docker-buildx).`
                : `Docker Buildx isn't installed on ${where}: the build uses the legacy builder (docker build), without steps or build history. Install the buildx plugin for those.`)}
          </Alert>
        )}

        <Stack spacing={2}>
          <Stack direction="row" spacing={1} alignItems="flex-start">
            <TextField
              autoFocus
              fullWidth
              label={kind === "bake" ? (type === "ssh" ? "Folder on the server" : "Folder") : type === "ssh" ? "Folder on the server (build context)" : "Folder (build context)"}
              placeholder={type === "ssh" ? "/home/deploy/app" : host.platform === "win32" ? "C:\\work\\app" : "/home/me/app"}
              value={r.folder}
              onChange={(e) => set({ folder: e.target.value })}
              InputProps={{ sx: { fontFamily: MONO } }}
              helperText={kind === "bake" ? "Bake runs here; paths in the bake file are relative to it" : " "}
            />
            {canPick && (
              <Button variant="outlined" startIcon={<FolderOpenOutlinedIcon />} onClick={() => void pickFolder()} sx={{ mt: 0.5, flexShrink: 0 }}>
                Browse
              </Button>
            )}
          </Stack>

          {kind === "build" ? (
            <>
              <Stack direction="row" spacing={1} alignItems="flex-start">
                <TextField
                  fullWidth
                  label="Dockerfile"
                  placeholder="Dockerfile"
                  value={r.dockerfile ?? ""}
                  onChange={(e) => set({ dockerfile: e.target.value })}
                  InputProps={{ sx: { fontFamily: MONO } }}
                  helperText="Relative to the folder; empty: the Dockerfile in the folder"
                />
                {canPick && (
                  <Button variant="outlined" onClick={() => void pickDockerfile()} sx={{ mt: 0.5, flexShrink: 0 }}>
                    Browse
                  </Button>
                )}
              </Stack>
              <Autocomplete
                freeSolo
                options={(stages ?? []).map((s) => s.name)}
                value={r.target ?? ""}
                inputValue={r.target ?? ""}
                onInputChange={(_, v) => set({ target: v })}
                renderOption={(props, name) => (
                  <li {...props} key={name}>
                    <span style={{ fontFamily: MONO }}>{name}</span>
                    {stages?.find((s) => s.name === name)?.isDefault && (
                      <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 1 }}>
                        default
                      </Typography>
                    )}
                  </li>
                )}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="Target stage"
                    placeholder="the last stage"
                    helperText={stages?.length ? `${stages.length} stage${stages.length === 1 ? "" : "s"} in the Dockerfile` : "--target; empty: the last stage"}
                  />
                )}
              />
              <Autocomplete
                multiple
                freeSolo
                options={[]}
                value={tags}
                inputValue={tagInput}
                onInputChange={(_, v) => setTagInput(v)}
                onChange={(_, v) => set({ tags: (v as string[]).map((t) => t.trim()).filter(Boolean) })}
                renderTags={(v, getProps) => v.map((t, i) => <Chip size="small" label={t} color={tagNameProblem(t) ? "error" : "default"} {...getProps({ index: i })} key={t} />)}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="Image names"
                    placeholder={tags.length ? "" : "myapp:latest (Enter after each)"}
                    onBlur={() => tagInput.trim() && addTag(tagInput)}
                    error={!!tagProblem}
                    helperText={tagProblem ?? "-t; without one the image has no name (only its ID)"}
                  />
                )}
              />
              <Box>
                <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                  Build arguments (--build-arg)
                </Typography>
                <Stack spacing={1}>
                  {buildArgsRows.map((a, i) => (
                    <Stack key={i} direction="row" spacing={1} alignItems="center">
                      <TextField size="small" label="Name" value={a.name} onChange={(e) => setArg(i, { name: e.target.value })} sx={{ width: 220 }} InputProps={{ sx: { fontFamily: MONO } }} />
                      <TextField size="small" label="Value" value={a.value} onChange={(e) => setArg(i, { value: e.target.value })} sx={{ flex: 1 }} InputProps={{ sx: { fontFamily: MONO } }} />
                      <IconButton onClick={() => set({ buildArgs: buildArgsRows.filter((_, j) => j !== i) })} aria-label="Remove build argument">
                        <CloseIcon fontSize="small" />
                      </IconButton>
                    </Stack>
                  ))}
                  <Button size="small" startIcon={<AddIcon />} onClick={() => set({ buildArgs: [...buildArgsRows, { name: "", value: "" }] })} sx={{ alignSelf: "flex-start" }}>
                    Add build argument
                  </Button>
                  {buildArgsRows.length > 0 && (
                    <Typography variant="body2" color="text.secondary">
                      Not for passwords or tokens: Docker keeps build arguments in the image&apos;s history, where anyone who gets the image can read them, and Pierside remembers them for the next build. Use a build
                      secret instead, for example <code>--secret id=npm,src=.npmrc</code> under Extra arguments.
                    </Typography>
                  )}
                </Stack>
              </Box>
            </>
          ) : (
            <>
              <Stack direction="row" spacing={1} alignItems="flex-start">
                <Autocomplete
                  multiple
                  freeSolo
                  fullWidth
                  options={[]}
                  value={r.bakeFiles ?? []}
                  onChange={(_, v) => set({ bakeFiles: (v as string[]).map((f) => f.trim()).filter(Boolean) })}
                  renderTags={(v, getProps) => v.map((f, i) => <Chip size="small" label={f} {...getProps({ index: i })} key={f} sx={{ fontFamily: MONO }} />)}
                  renderInput={(params) => <TextField {...params} label="Bake files" placeholder={(r.bakeFiles ?? []).length ? "" : "docker-bake.hcl (default: found in the folder)"} helperText="-f; relative to the folder" />}
                />
                {canPick && (
                  <Button variant="outlined" onClick={() => void pickBakeFile()} sx={{ mt: 0.5, flexShrink: 0 }}>
                    Browse
                  </Button>
                )}
              </Stack>
              <Autocomplete
                multiple
                freeSolo
                options={(bakeTargets ?? []).map((t) => t.name)}
                value={r.bakeTargets ?? []}
                onChange={(_, v) => set({ bakeTargets: (v as string[]).map((t) => t.trim()).filter(Boolean) })}
                renderOption={(props, name) => {
                  const t = bakeTargets?.find((x) => x.name === name);
                  return (
                    <li {...props} key={name}>
                      <span style={{ fontFamily: MONO }}>{name}</span>
                      {(t?.group || t?.description) && (
                        <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 1 }}>
                          {t.group ? `group: ${t.description}` : t.description}
                        </Typography>
                      )}
                    </li>
                  );
                }}
                renderTags={(v, getProps) => v.map((t, i) => <Chip size="small" label={t} {...getProps({ index: i })} key={t} />)}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="Targets"
                    placeholder={(r.bakeTargets ?? []).length ? "" : "default"}
                    helperText={bakeTargets?.length ? `${bakeTargets.length} targets and groups in the bake file` : "Targets or groups; empty: the default group"}
                  />
                )}
              />
            </>
          )}

          <Box>
            <Button size="small" onClick={() => setMore((m) => !m)}>
              {more ? "Hide" : "Show"} more options
            </Button>
            <Collapse in={more}>
              <Stack spacing={2} sx={{ mt: 1.5 }}>
                {kind === "build" ? (
                  <Autocomplete
                    multiple
                    freeSolo
                    options={PLATFORMS}
                    value={r.platforms ?? []}
                    onChange={(_, v) => set({ platforms: v as string[] })}
                    renderTags={(v, getProps) => v.map((p, i) => <Chip size="small" label={p} {...getProps({ index: i })} key={p} />)}
                    renderInput={(params) => <TextField {...params} label="Platforms" placeholder={(r.platforms ?? []).length ? "" : "the engine's own"} helperText="--platform; another CPU's needs emulation (QEMU) in the engine" />}
                  />
                ) : (
                  <TextField
                    label="Overrides"
                    multiline
                    minRows={2}
                    placeholder={"*.platform=linux/amd64\napp.tags=myapp:dev"}
                    value={(r.set ?? []).join("\n")}
                    onChange={(e) => set({ set: e.target.value.split("\n") })}
                    helperText="--set, one per line: target.key=value"
                    InputProps={{ sx: { fontFamily: MONO } }}
                  />
                )}
                <Stack>
                  <FormControlLabel control={<Checkbox size="small" checked={!!r.noCache} onChange={(e) => set({ noCache: e.target.checked })} />} label="Don't use the build cache (--no-cache)" />
                  <FormControlLabel control={<Checkbox size="small" checked={!!r.pull} onChange={(e) => set({ pull: e.target.checked })} />} label="Pull newer base images (--pull)" />
                </Stack>
                <TextField label="Extra arguments" placeholder={kind === "bake" ? "--provenance=false" : "--network host --secret id=npm,src=.npmrc"} value={r.extra ?? ""} onChange={(e) => set({ extra: e.target.value })} InputProps={{ sx: { fontFamily: MONO } }} />
              </Stack>
            </Collapse>
          </Box>
        </Stack>

        {args && (
          <Stack direction="row" alignItems="flex-start" spacing={1} sx={{ mt: 2, p: 1, borderRadius: 1, bgcolor: "action.hover" }}>
            <Typography sx={{ fontFamily: MONO, fontSize: 12, flex: 1, wordBreak: "break-all" }}>
              {line}
            </Typography>
            <Tooltip title="Copy command">
              <IconButton size="small" onClick={() => void copyText(line).then(() => toast("success", "Command copied", { keep: false }))} aria-label="Copy command">
                <ContentCopyIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          </Stack>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={closeBuild} disabled={busy}>
          Cancel
        </Button>
        <Tooltip title={problem ?? ""}>
          <span>
            <Button variant="contained" onClick={() => void start()} disabled={!!problem || !facts || busy || !!unavailable} startIcon={busy ? <CircularProgress size={14} color="inherit" /> : undefined}>
              {kind === "bake" ? "Bake" : "Build"}
            </Button>
          </span>
        </Tooltip>
      </DialogActions>
    </Dialog>
  );
}
