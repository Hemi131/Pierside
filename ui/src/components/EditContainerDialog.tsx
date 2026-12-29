/**
 * Edit a container: its settings, prefilled from inspect (backend services/containeredit.py). Says before
 * saving whether the change applies live or recreates the container, lists files changed inside the
 * container that a recreate would lose (with "keep the old container"), warns for Compose containers,
 * and applies through WS /ws/containers/edit (ws/edit.py). On a failure the form stays as it was.
 * One dialog for the whole app: openEditContainer(), EditContainerHost in Layout.
 */
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { wsUrl } from "../api/ws";
import {
  ContainerSettings,
  EditForm,
  EditPlan,
  fieldList,
  KEEP_SUFFIX,
  LayerChanges,
  loadEditForm,
  loadLayerChanges,
  loadSharers,
  planEdit,
  Sharer,
  sharersText,
} from "../api/containerEdit";
import type { ComposeProjects } from "../api/compose";
import type { ImageRow } from "../views/images/types";
import type { RepoTag } from "../api/registries";
import { useResource } from "../hooks/useResource";
import { useEngine } from "../hooks/useEngine";
import { navigate, parseHash } from "../hooks/useRoute";
import { MONO } from "../theme";
import { ContainerSettingsForm } from "./ContainerSettingsForm";
import { DialogBoundary } from "./ErrorBoundary";
import { settingsProblem } from "../api/settingsRules";
import { openCompose } from "./compose/ComposeDialog";
import { composeUnavailable } from "../views/containers/ComposeRows";
import { PullLayer, PullProgress } from "./PullProgress";
import { useFeedback } from "./Feedback";
import { registryArch, TagPicker } from "../views/images/TagPicker";

interface Target {
  id: string;
  name: string;
}

// ---- one dialog for the whole app ----
let current: (Target & { seq: number }) | null = null;
let seq = 0;
const subs = new Set<() => void>();
export function openEditContainer(t: Target) {
  current = { ...t, seq: ++seq };
  subs.forEach((s) => s());
}
function closeEdit() {
  current = null;
  subs.forEach((s) => s());
}
const subscribe = (cb: () => void) => {
  subs.add(cb);
  return () => void subs.delete(cb);
};

export function EditContainerHost() {
  const t = useSyncExternalStore(subscribe, () => current);
  return t ? (
    <DialogBoundary key={t.seq} onClose={closeEdit}>
      <EditDialog t={t} />
    </DialogBoundary>
  ) : null;
}

const PHASES: Record<string, string> = {
  applying: "Applying the changes…",
  pulling: "Pulling the image…",
  stopping: "Stopping the container…",
  creating: "Creating the new container…",
  starting: "Starting the new container…",
  finishing: "Finishing…",
};

/** The repository of a reference (no tag, no digest), for the tag list. */
function repoOf(ref: string): string {
  const noDigest = ref.split("@")[0];
  const slash = noDigest.lastIndexOf("/");
  const colon = noDigest.lastIndexOf(":");
  return colon > slash ? noDigest.slice(0, colon) : noDigest;
}

/** After a recreate, a page showing the old container follows to the new one. */
function followTo(old: Target, newId: string) {
  const r = parseHash();
  if (r[0] === "containers" && r[1] && (r[1] === old.id || r[1] === old.name || old.id.startsWith(r[1]))) navigate("containers", newId, ...r.slice(2));
}

function EditDialog({ t }: { t: Target }) {
  const { toast, confirm } = useFeedback();
  const { engine } = useEngine();
  const [form, setForm] = useState<EditForm | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [wanted, setWanted] = useState<ContainerSettings | null>(null);
  const [changes, setChanges] = useState<LayerChanges | null>(null);
  const [changesError, setChangesError] = useState<string | null>(null);
  const [sharers, setSharers] = useState<Sharer[] | null>(null);
  const [sharersError, setSharersError] = useState<string | null>(null);
  const [showChanges, setShowChanges] = useState(false);
  const [keepOld, setKeepOld] = useState(false);
  const [tagsOpen, setTagsOpen] = useState(false);
  const [phase, setPhase] = useState<string | null>(null);
  const [pull, setPull] = useState<{ status: string; layers: Record<string, PullLayer> } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const ws = useRef<WebSocket | null>(null);
  const [stopping, setStopping] = useState<"asked" | "late" | null>(null); // Stop pull: not answered yet, or the pull had already ended
  const images = useResource<ImageRow[]>("/images", ["image"]);
  const composeProjects = useResource<ComposeProjects>(form?.settings.facts.compose ? "/compose/projects" : null, ["container"]);

  useEffect(() => {
    loadEditForm(t.id).then(
      (f) => {
        setForm(f);
        const { facts: _facts, ...settings } = f.settings;
        setWanted(settings);
      },
      (e) => setLoadError((e as Error).message),
    );
  }, [t.id]);
  useEffect(() => () => ws.current?.close(), []);

  const facts = form?.settings.facts;
  const plan: EditPlan | null = useMemo(() => (form && wanted ? planEdit(form.settings, form.settings.facts, wanted) : null), [form, wanted]);
  const recreate = plan?.mode === "recreate";

  // What a recreate would lose: asked once a change needs one.
  useEffect(() => {
    if (!recreate || changes || changesError) return;
    loadLayerChanges(t.id).then(
      (c) => {
        setChanges(c);
        setKeepOld(c.count > 0);
      },
      (e) => setChangesError((e as Error).message),
    );
  }, [recreate, changes, changesError, t.id]);
  useEffect(() => {
    if (!recreate || sharers || sharersError) return;
    loadSharers(t.id).then(setSharers, (e) => setSharersError((e as Error).message));
  }, [recreate, sharers, sharersError, t.id]);

  const imageOptions = useMemo(
    () => [...new Set((images.data ?? []).filter((i) => !i.dangling && i.repo && i.tag && i.tag !== "<none>").map((i) => `${i.repo}:${i.tag}`))].sort(),
    [images.data],
  );
  const imageRef = wanted?.image.trim() ?? "";
  const sameName = !!form && imageRef === form.settings.image;
  const tagChanged = recreate && sameName && facts!.imageTag !== "same";
  const needsPull = !!form && !!wanted && (sameName ? facts!.imageTag === "gone" : imageRef !== facts!.keepImage) && images.data != null && !imageOptions.includes(imageRef) && !imageOptions.includes(`${imageRef}:latest`);
  const busy = phase != null;
  const problem = wanted ? settingsProblem(wanted, "edit") ?? (!imageRef ? "The image can't be empty" : null) : null;
  const pausedRecreate = recreate && facts?.paused;
  // --rm: Docker deletes it (and its unnamed volumes) as soon as it stops, so there is nothing to recreate from.
  const rmRecreate = recreate && facts?.autoRemove && facts.running;
  const compose = facts?.compose ?? null;
  const composeProject = compose ? composeProjects.data?.projects.find((p) => p.name === compose.project) : undefined;
  const composeEngine = composeProjects.data?.engine.type ?? "local";
  const canOpenCompose = !!composeProject && !composeUnavailable(composeEngine, composeProject);

  /** A click beside the dialog, Esc, a link that leaves it: what was typed isn't thrown away without a question. */
  const dismiss = async (then?: () => void) => {
    if (plan && plan.mode !== "none" && !(await confirm({ title: "Discard changes?", message: "Your changes to this container haven't been applied.", confirmLabel: "Discard", destructive: true }))) return;
    closeEdit();
    then?.();
  };

  /** Asked, not just cut off: only the backend knows whether the pull was still running. */
  const stopPull = () => {
    setStopping("asked");
    ws.current?.send(JSON.stringify({ type: "stop" }));
  };

  const save = async () => {
    if (!form || !wanted) return;
    setError(null);
    setPull(null);
    setPhase("applying");
    setStopping(null);
    let finished = false;
    try {
      const sock = new WebSocket(await wsUrl("/ws/containers/edit", { id: t.id }));
      ws.current = sock;
      sock.onopen = () => sock.send(JSON.stringify({ type: "apply", wanted, generation: form.generation, imageTag: form.settings.facts.imageTag, keepOld: recreate && keepOld }));
      sock.onmessage = (ev) => {
        const m = JSON.parse(ev.data);
        if (m.type === "phase") {
          setPhase(m.phase);
          if (m.phase !== "pulling") setStopping((s) => s && "late");
        } else if (m.type === "stopped") {
          finished = true;
          setPhase(null);
          setStopping(null);
          setError("The pull was stopped. Nothing was changed.");
        }
        else if (m.type === "progress") setPull({ status: m.status, layers: m.layers });
        else if (m.type === "done") {
          finished = true;
          toast(m.mode === "none" ? "info" : "success", m.message, { keep: false });
          if (m.id && m.id !== t.id) followTo(t, m.id);
          closeEdit();
        } else if (m.type === "error") {
          finished = true;
          setPhase(null);
          setError(m.message);
          if (m.form) {
            // Part of it was done: what is typed stays, and is compared with the container as it is now.
            setForm(m.form as EditForm);
            setChanges(null);
            setChangesError(null);
          }
        }
      };
      sock.onclose = () => {
        if (!finished) {
          setPhase(null);
          setStopping(null);
          setError((e) => e ?? ("The connection closed before the edit finished. Check the container's state before trying again."));
        }
      };
    } catch (e) {
      setPhase(null);
      setError((e as Error).message);
    }
  };

  const imageField = wanted && (
    <Box sx={{ mt: 2 }}>
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <Autocomplete
          freeSolo
          options={imageOptions}
          value={wanted.image}
          onInputChange={(_e, v) => setWanted({ ...wanted, image: v })}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Image"
              helperText={needsPull ? "Not on this engine: Pierside pulls it when you save." : undefined}
              InputProps={{ ...params.InputProps, sx: { fontFamily: MONO, fontSize: 13 } }}
            />
          )}
          sx={{ flex: 1 }}
        />
        <Button variant="outlined" onClick={() => setTagsOpen((o) => !o)} sx={{ mt: 1 }} disabled={busy || !imageRef}>
          {tagsOpen ? "Hide tags" : "Tags…"}
        </Button>
      </Stack>
      {tagsOpen && imageRef && (
        <Box sx={{ mt: 1, maxHeight: 260, overflow: "auto", border: 1, borderColor: "divider", borderRadius: 1 }}>
          <TagPicker
            repo={repoOf(imageRef)}
            arch={registryArch(engine?.info?.arch)}
            selected={null}
            onSelect={(tag: RepoTag) => {
              setWanted({ ...wanted, image: `${repoOf(imageRef)}:${tag.name}` });
              setTagsOpen(false);
            }}
          />
        </Box>
      )}
    </Box>
  );

  return (
    <Dialog open maxWidth="sm" fullWidth onClose={busy ? undefined : () => void dismiss()}>
      <DialogTitle>
        Edit {form?.settings.name ?? t.name}
        {form && (
          <Typography variant="body2" color="text.secondary" sx={{ fontFamily: MONO, mt: 0.5 }}>
            {form.settings.image}
          </Typography>
        )}
      </DialogTitle>
      {/* MUI drops the content's top padding after a title (a rule with two classes, hence &&); the
          first field's floating label sits above its border and would be cut off by the scroll area. */}
      <DialogContent sx={{ "&&": { pt: 1 } }}>
        {loadError ? (
          <Alert severity="error">{loadError}</Alert>
        ) : !form || !wanted ? (
          <CircularProgress size={24} />
        ) : facts?.refusal ? (
          <Alert severity="info">{facts.refusal}</Alert>
        ) : (
          <>
            {compose && (
              <Alert severity="warning" sx={{ mb: 2 }}>
                This container belongs to Compose project <b>{compose.project}</b>
                {compose.service ? <> (service {compose.service})</> : null}. The next <code>docker compose up</code> puts the Compose file's settings back.{" "}
                {canOpenCompose ? (
                  <Link component="button" disabled={busy} onClick={() => void dismiss(() => openCompose({ project: composeProject!, engine: composeEngine, mode: "config" }))}>
                    Open Compose file
                  </Link>
                ) : (
                  <Link component="button" disabled={busy} onClick={() => void dismiss(() => navigate("projects", compose.project))}>
                    Open the project
                  </Link>
                )}
              </Alert>
            )}
            <ContainerSettingsForm value={wanted} onChange={setWanted} mode="edit" facts={facts} imageField={imageField} disabled={busy} />
          </>
        )}

        {form && wanted && !facts?.refusal && plan && (
          <Box sx={{ mt: 2 }}>
            {plan.mode === "none" ? (
              <Typography variant="body2" color="text.secondary">
                No changes yet.
              </Typography>
            ) : plan.mode === "live" ? (
              <Alert severity="info" icon={false}>
                Applies now without restarting: {fieldList(plan.live)}.
              </Alert>
            ) : rmRecreate ? (
              <Alert severity="warning">
                The new {fieldList(plan.recreate)} can't be applied: that needs a new container, and this one was started with <code>--rm</code>, so Docker deletes it and its unnamed volumes
                as soon as it stops.
              </Alert>
            ) : (
              <Alert severity="info" icon={false}>
                <b>Recreates the container</b> for the new {fieldList(plan.recreate)}
                {plan.live.length ? ` (and ${fieldList(plan.live)})` : ""}.{" "}
                {facts?.running ? "It is stopped and started again; " : "It stays stopped; "}
                volumes are kept.
              </Alert>
            )}
            {pausedRecreate && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                The container is paused. Resume it first: this change recreates it.
              </Alert>
            )}
            {tagChanged && !rmRecreate && (
              <Alert
                severity="warning"
                sx={{ mt: 1 }}
                action={
                  facts!.keepImage ? (
                    <Button size="small" color="inherit" disabled={busy} sx={{ whiteSpace: "nowrap" }} onClick={() => setWanted({ ...wanted, image: facts!.keepImage! })}>
                      Keep its image
                    </Button>
                  ) : undefined
                }
              >
                {facts!.imageTag === "moved"
                  ? `${imageRef} means another image now than the one this container runs (a newer one was pulled or built). The new container gets that one.`
                  : `${imageRef} isn't on this engine any more. It is pulled again, and can be a newer image than the one this container runs.`}
              </Alert>
            )}
            {recreate && !rmRecreate && !!sharers?.length && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                {sharersText(sharers)}
              </Alert>
            )}
            {recreate && !rmRecreate && sharersError && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                Couldn't check which containers share this one's network or link to it ({sharersError}). Any that do are recreated too.
              </Alert>
            )}
            {recreate && !rmRecreate && changes && changes.count > 0 && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                {changes.count === 1 ? "1 file was" : `${changes.count} files were`} changed inside the container and {changes.count === 1 ? "is" : "are"} not in a volume: a new
                container starts without {changes.count === 1 ? "it" : "them"}.{" "}
                <Link component="button" onClick={() => setShowChanges((s) => !s)}>
                  {showChanges ? "Hide" : "Show"}
                </Link>
                <Collapse in={showChanges}>
                  <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5, maxHeight: 160, overflow: "auto", fontFamily: MONO, fontSize: 12 }}>
                    {changes.paths.map((p) => (
                      <li key={p.path}>
                        {p.path} <span style={{ opacity: 0.7 }}>({p.kind})</span>
                      </li>
                    ))}
                    {changes.count > changes.paths.length && <li>… and {changes.count - changes.paths.length} more</li>}
                  </Box>
                </Collapse>
              </Alert>
            )}
            {changesError && recreate && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                Couldn't check the container's own files ({changesError}). Keep the old container if it holds anything you need.
              </Alert>
            )}
            {recreate && !rmRecreate && (changesError || (changes && changes.count > 0)) && (
              <FormControlLabel
                sx={{ mt: 0.5 }}
                control={<Checkbox checked={keepOld} onChange={(e) => setKeepOld(e.target.checked)} />}
                label={
                  <Typography variant="body2">
                    Keep the old container, stopped, as <code>{(form.settings.name || t.name) + KEEP_SUFFIX}</code>
                  </Typography>
                }
              />
            )}
            {recreate && keepOld && compose && (
              <Typography variant="body2" color="text.secondary">
                Compose sees the kept container as a second container of service {compose.service ?? compose.project}: delete it before the next compose up.
              </Typography>
            )}
            {needsPull && recreate && (
              <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
                {imageRef} is pulled first; if the pull fails, nothing is changed.
              </Typography>
            )}
          </Box>
        )}

        {phase && (
          <Box sx={{ mt: 2 }}>
            {phase === "pulling" && pull ? (
              <PullProgress status={pull.status} layers={pull.layers} />
            ) : (
              <Stack direction="row" spacing={1} alignItems="center">
                <CircularProgress size={16} />
                <Typography variant="body2">{PHASES[phase] ?? "Working…"}</Typography>
              </Stack>
            )}
          </Box>
        )}
        {phase && stopping === "late" && (
          <Alert severity="info" sx={{ mt: 2 }}>
            The pull had already ended, so the edit goes on. You can change it back when it is done.
          </Alert>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {problem && !busy && (
          <Typography variant="body2" color="error" sx={{ flex: 1 }}>
            {problem}
          </Typography>
        )}
        <Button
          variant="outlined"
          onClick={() => (phase === "pulling" ? stopPull() : closeEdit())}
          disabled={busy && (phase !== "pulling" || !!stopping)}
        >
          {phase !== "pulling" ? "Cancel" : stopping ? "Stopping…" : "Stop pull"}
        </Button>
        <Button
          variant="contained"
          onClick={() => void save()}
          disabled={busy || !plan || plan.mode === "none" || !!problem || !!pausedRecreate || !!rmRecreate || !!facts?.refusal || (recreate && ((!changes && !changesError) || (!sharers && !sharersError)))}
        >
          {recreate ? "Recreate" : "Save"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
