/**
 * Pull & recreate one container. A Compose container goes through Compose (`up -d --pull always
 * --no-deps <service>`, the user's own CLI locally, SSH on a server; with services in its network, or linked to it,
 * more than one command: Compose doesn't move them along by itself, api/composeArgs.ts `pullSteps`), so the Compose file's settings
 * stay in charge; any other container through WS /ws/containers/update (pull, then recreate with the
 * same settings: backend services/recreate.py).
 */
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Typography } from "@mui/material";
import { wsUrl } from "../api/ws";
import type { Container } from "../api/types";
import { type ComposeProject, pullText } from "../api/compose";
import { composeFollowers, loadSharers, type Sharer, sharersText } from "../api/containerEdit";
import { ImageUpdateStatus, reloadImageUpdates } from "../api/imageUpdates";
import { openCompose } from "./compose/ComposeDialog";
import { composeUnavailable, EngineType } from "../views/containers/ComposeRows";
import { PullLayer, PullProgress } from "./PullProgress";
import { DialogBoundary } from "./ErrorBoundary";
import { useFeedback } from "./Feedback";

interface Target {
  id: string;
  name: string;
  image: string;
}

// ---- one dialog for the whole app ----
let current: (Target & { seq: number }) | null = null;
let seq = 0;
const subs = new Set<() => void>();
function openContainerUpdate(t: Target) {
  current = { ...t, seq: ++seq };
  subs.forEach((s) => s());
}
function closeContainerUpdate() {
  current = null;
  subs.forEach((s) => s());
}
const subscribe = (cb: () => void) => {
  subs.add(cb);
  return () => void subs.delete(cb);
};

export function ContainerUpdateHost() {
  const t = useSyncExternalStore(subscribe, () => current);
  return t ? (
    <DialogBoundary key={t.seq} onClose={closeContainerUpdate}>
      <UpdateDialog t={t} />
    </DialogBoundary>
  ) : null;
}

function UpdateDialog({ t }: { t: Target }) {
  const { toast } = useFeedback();
  const [phase, setPhase] = useState<"pull" | "recreate" | "error">("pull");
  const [status, setStatus] = useState("Starting…");
  const [layers, setLayers] = useState<Record<string, PullLayer>>({});
  const [error, setError] = useState<string | null>(null);
  const ws = useRef<WebSocket | null>(null);
  const started = useRef(false);
  const cancelled = useRef(false);

  useEffect(() => {
    if (started.current) return; // effects run twice in React's development mode
    started.current = true;
    let finished = false;
    void (async () => {
      try {
        const url = await wsUrl("/ws/containers/update", { id: t.id });
        if (cancelled.current) return; // before there was anything to stop: the update never starts
        const sock = new WebSocket(url);
        ws.current = sock;
        sock.onmessage = (ev) => {
          const m = JSON.parse(ev.data);
          if (m.type === "progress") {
            setStatus(m.status);
            setLayers(m.layers);
          } else if (m.type === "recreating") {
            setPhase("recreate");
          } else if (m.type === "done") {
            finished = true;
            reloadImageUpdates();
            toast(m.id ? "success" : "info", m.message, { keep: false });
            closeContainerUpdate();
          } else if (m.type === "error") {
            finished = true;
            setPhase("error");
            setError(m.message);
          }
        };
        sock.onclose = () => {
          if (!finished) {
            setPhase("error");
            setError((e) => e ?? "Connection closed before the update finished");
          }
        };
      } catch (e) {
        setPhase("error");
        setError((e as Error).message);
      }
    })();
  }, [t.id, toast]);

  const stop = () => {
    cancelled.current = true;
    ws.current?.close();
  };
  // Leaving ends it too (not React's extra unmount in development mode, which comes before the socket).
  useEffect(() => () => ws.current?.close(), []);

  return (
    <Dialog open maxWidth="sm" fullWidth onClose={phase === "error" ? closeContainerUpdate : undefined}>
      <DialogTitle>Pull & recreate {t.name}</DialogTitle>
      <DialogContent>
        <Typography variant="body2" color="text.secondary">
          {t.image}
        </Typography>
        {error ? (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        ) : phase === "recreate" ? (
          <PullProgress status="Replacing the container with one from the new image…" layers={{}} />
        ) : (
          <PullProgress status={status} layers={layers} />
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {phase === "error" ? (
          <Button variant="outlined" onClick={closeContainerUpdate}>
            Close
          </Button>
        ) : (
          // Cancel stops the pull; once the container is being replaced that goes on to the end.
          <Button variant="outlined" disabled={phase === "recreate"} onClick={() => (stop(), closeContainerUpdate())}>
            Cancel
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

/** Why this container can't be updated here, or null. */
export function updateUnavailable(c: Container, status: ImageUpdateStatus | undefined, compose: ComposeProject | undefined, engine: EngineType): string | null {
  if (c.swarmServiceId) return "A Swarm task: Swarm updates it with its service";
  if (c.isSystem || c.isExtension) return "Not for system or extension containers";
  if (status?.state === "pinned") return "The image is pinned by its digest";
  if (status?.state === "local") return "The image was built or loaded on this engine; there's no registry to pull it from";
  if (c.project) {
    if (!compose) return "Pierside doesn't know where this project's compose file is";
    return composeUnavailable(engine, compose);
  }
  return null;
}

/** Pull & recreate, after asking. */
export function useUpdateContainer() {
  const { confirm, toast } = useFeedback();
  return async (c: Container, compose: ComposeProject | undefined, engine: EngineType, status?: ImageUpdateStatus) => {
    const why = updateUnavailable(c, status, compose, engine);
    if (why) {
      toast("error", why, { keep: false });
      return;
    }
    const viaCompose = !!(c.project && compose && c.service);
    // Containers in its network, or with a link to it, must follow it, or they are left without one.
    let sharers: Sharer[] = [];
    let unknown = "";
    try {
      sharers = await loadSharers(c.id);
    } catch (e) {
      const why = (e as Error).message;
      if (viaCompose) {
        toast("error", `Pierside couldn't check which services share the network of ${c.name} or link to it (${why}). Nothing was changed; try again.`, { keep: false });
        return;
      }
      unknown = ` Pierside couldn't check which containers share its network or link to it (${why}); any that do are recreated too.`;
    }
    const plan = viaCompose ? composeFollowers(sharers, c.project!, c.service!) : null;
    const also = plan ? plan.text : sharers.length ? ` ${sharersText(sharers)}` : unknown;
    const ok = await confirm({
      title: `Pull & recreate ${c.name}?`,
      message: viaCompose
        ? `Pulls the newest ${status?.ref ?? c.image} and recreates the service "${c.service}" with Compose (${pullText(compose!, compose!.options.up ?? {}, { service: c.service!, followers: plan!.services, linked: plan!.linked })}). It is down for a moment.${also}`
        : `Pulls the newest ${status?.ref ?? c.image} and replaces the container with a new one that has the same settings. It is down for a moment; its volumes are kept, files changed inside the container itself are not.${also}`,
      confirmLabel: "Pull & recreate",
    });
    if (!ok) return;
    if (viaCompose) openCompose({ project: compose!, engine, mode: "pull", direct: true, services: [c.service!], followers: plan!.services, linked: plan!.linked, onDone: reloadImageUpdates });
    else openContainerUpdate({ id: c.id, name: c.name, image: status?.ref ?? c.image });
  };
}
