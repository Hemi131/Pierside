/**
 * Interactive shell (Exec tab): xterm.js <-> /ws/exec/{id}. The session lives as long as this
 * component is mounted (KeepAliveTabs keeps it across tab switches); unmount closes the socket and
 * the backend cleans up the exec process.
 *
 * A stopped container offers a snapshot shell (shell=snapshot, backend services/snapshot.py): a copy of
 * it to look around in, whose changes can be written back while it stays stopped (SnapshotChangesDialog).
 * With `image` instead of `containerId`: a debug shell in a throwaway from the image (/ws/image-shell).
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Chip, MenuItem, Select, Stack, TextField, Tooltip, Typography, useTheme } from "@mui/material";
import BugReportOutlinedIcon from "@mui/icons-material/BugReportOutlined";
import CameraAltOutlinedIcon from "@mui/icons-material/CameraAltOutlined";
import DifferenceOutlinedIcon from "@mui/icons-material/DifferenceOutlined";
import RefreshIcon from "@mui/icons-material/Refresh";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import TerminalIcon from "@mui/icons-material/Terminal";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import "@xterm/xterm/css/xterm.css";
import { openExternal } from "../../api/ddclient";
import { wsUrl } from "../../api/ws";
import { usePersistentState } from "../../hooks/usePersistentState";
import { MONO } from "../../theme";
import { xtermTheme } from "../logs/xtermTheme";
import { clipboardKeyHandler } from "../logs/clipboardKeys";
import { terminalKeyHandler } from "./terminalKeys";
import { PromptTracker } from "./promptTracker";
import { useFeedback } from "../Feedback";
import { useOscLinks } from "./useOscLinks";
import { CommandPalette } from "./CommandPalette";
import type { ShellTarget } from "../../api/commands";
import { getSnapshot, listSnapshots, pendingChanges, snapshotSize, type SnapshotInfo } from "../../api/snapshots";
import { formatBytes } from "../../utils/format";
import { SnapshotChangesDialog, choosableCount } from "./SnapshotChangesDialog";

type SessionState = "idle" | "connecting" | "open" | "exited" | "error";

interface Opts {
  shell: string;
  user: string;
  workdir: string;
}

export function ShellView({
  containerId = "",
  image,
  target,
  running,
  paused,
  active,
  onStart,
  canSnapshot,
}: {
  containerId?: string;
  /** An image's debug shell instead of a container's (then `containerId` is unused). */
  image?: string;
  /** For the command palette: which of the user's commands are meant for this container. */
  target: ShellTarget;
  running: boolean;
  /** Paused: the session stays; it carries on when the container is resumed. */
  paused?: boolean;
  active: boolean;
  onStart?: () => void;
  /** Stopped (exited / created): a snapshot shell can be opened. */
  canSnapshot?: boolean;
}) {
  const theme = useTheme();
  const { toast, confirm } = useFeedback();
  const host = useRef<HTMLDivElement>(null);
  const term = useRef<Terminal | null>(null);
  const fit = useRef<FitAddon | null>(null);
  const ws = useRef<WebSocket | null>(null);
  const [state, setState] = useState<SessionState>("idle");
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = usePersistentState<Opts>("shell.opts", { shell: "auto", user: "", workdir: "" });
  const [draft, setDraft] = useState<Opts>(saved);
  const [session, setSession] = useState(0); // bump to start a new session
  // Debug shell (a helper with its own tools, for containers without a shell): per session, never
  // saved, since the saved shell choice applies to every container.
  const [debug, setDebug] = useState(false);
  const [draftDebug, setDraftDebug] = useState(false);
  // Snapshot shell of a stopped container, or an image's debug shell: on until the user leaves it, also
  // when the container starts meanwhile (it never touches the container itself).
  const [snap, setSnap] = useState(false);
  const [snapInfo, setSnapInfo] = useState<{ id: string } | null>(null);
  const [snapState, setSnapState] = useState<SnapshotInfo | null>(null);
  const [changesFor, setChangesFor] = useState<string | null>(null);
  const [pending, setPending] = useState<SnapshotInfo[]>([]);
  const [pendingTick, setPendingTick] = useState(0);
  // The kept snapshot the next session takes up again (its changes go on), set by its `ready`.
  const snapId = useRef<string | null>(null);
  // Leaving a snapshot with changes asks first (SnapshotChangesDialog's leaving mode).
  const [leaving, setLeaving] = useState<{ id: string; stayLabel: string } | null>(null);
  const askLeave = useRef<(stayLabel: string, exited: boolean) => void>(() => undefined);
  const stateRef = useRef(state);
  stateRef.current = state;
  const [paletteOpen, setPaletteOpen] = useState(false);
  // Types a palette command into the shell (set up with the terminal below).
  const typeCommand = useRef<(command: string, run: boolean) => void>(() => undefined);

  const oscLinks = useOscLinks();
  // Terminal instance (once).
  useEffect(() => {
    const t = new Terminal({
      fontFamily: MONO,
      fontSize: 13,
      cursorBlink: true,
      allowProposedApi: true,
      linkHandler: oscLinks,
      scrollback: 5000,
      theme: xtermTheme(theme, theme.palette.mode === "dark" ? "#15191e" : "#ffffff"),
    });
    const f = new FitAddon();
    t.loadAddon(f);
    t.loadAddon(new WebLinksAddon((_e, uri) => openExternal(uri)));
    t.open(host.current!);
    // One xterm key handler: editor-like keys first, then clipboard shortcuts.
    const sendInput = (data: string) => {
      const sock = ws.current;
      if (sock && sock.readyState === WebSocket.OPEN) sock.send(JSON.stringify({ type: "input", data }));
    };
    const prompt = new PromptTracker(t);
    if (import.meta.env.DEV) (window as unknown as { __dsPrompt?: PromptTracker }).__dsPrompt = prompt;
    const editKeys = terminalKeyHandler(t, sendInput, prompt);
    const clipKeys = clipboardKeyHandler(t, {
      interactive: true,
      onPasteError: (m) => toast("error", m),
      beforePaste: () => {
        const keys = t.hasSelection() ? prompt.deleteSelectionKeys() : null;
        if (keys) {
          sendInput(keys);
          t.clearSelection();
        }
        prompt.resetExpected(); // the pasted text moves the cursor
      },
    });
    t.attachCustomKeyEventHandler((e) => {
      if (e.ctrlKey && e.shiftKey && !e.altKey && e.code === "KeyP") {
        if (e.type === "keydown") setPaletteOpen(true);
        return false;
      }
      return editKeys(e) && clipKeys(e);
    });
    // Like a paste: xterm turns line breaks into Enter and wraps the text in bracketed-paste
    // markers when the shell asked for them, so a multi-line command isn't run line by line.
    typeCommand.current = (command, run) => {
      const sock = ws.current;
      if (!sock || sock.readyState !== WebSocket.OPEN) {
        toast("error", "The shell isn't connected.");
        return;
      }
      prompt.resetExpected();
      t.paste(command);
      if (run) sendInput("\r");
    };
    term.current = t;
    fit.current = f;
    // Dev-only hook for browser tests (stripped from production builds).
    if (import.meta.env.DEV) (window as unknown as { __dsShell?: Terminal }).__dsShell = t;

    const onData = t.onData((data) => {
      const s = ws.current;
      if (s && s.readyState === WebSocket.OPEN) s.send(JSON.stringify({ type: "input", data }));
      else if (stateRef.current === "exited" && data === "\r") setSession((n) => n + 1);
    });
    const onResize = t.onResize(({ cols, rows }) => {
      const s = ws.current;
      if (s && s.readyState === WebSocket.OPEN) s.send(JSON.stringify({ type: "resize", cols, rows }));
    });
    const el = host.current!;
    const ro = new ResizeObserver(() => {
      if (el.offsetParent !== null) {
        try {
          f.fit();
        } catch {
          /* hidden */
        }
      }
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      onData.dispose();
      onResize.dispose();
      t.dispose();
      term.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (term.current) term.current.options.theme = xtermTheme(theme, theme.palette.mode === "dark" ? "#15191e" : "#ffffff");
  }, [theme]);

  // A session starts only once the container runs (Docker refuses exec into a paused one), and stays
  // through a pause: `armed` turns on when it runs, off when it stops, and a pause doesn't change it.
  const [armed, setArmed] = useState(running && !paused);
  useEffect(() => {
    if (!running) setArmed(false);
    else if (!paused) setArmed(true);
  }, [running, paused]);

  const on = snap || armed;

  // Session lifecycle.
  useEffect(() => {
    if (!on) {
      setState("idle");
      return;
    }
    const t = term.current;
    if (!t) return;
    let disposed = false;
    let sock: WebSocket | null = null;
    setState("connecting");
    setError(null);
    try {
      fit.current?.fit();
    } catch {
      /* hidden */
    }
    t.reset();

    (async () => {
      let url: string;
      try {
        url =
          image !== undefined
            ? await wsUrl("/ws/image-shell", { image, cols: String(t.cols), rows: String(t.rows) })
            : await wsUrl(`/ws/exec/${containerId}`, {
                shell: snap ? "snapshot" : debug ? "debug" : saved.shell,
                user: saved.user,
                workdir: saved.workdir,
                cols: String(t.cols),
                rows: String(t.rows),
                ...(snap && snapId.current ? { snapshot: snapId.current } : {}),
              });
      } catch (e) {
        setError((e as Error).message);
        setState("error");
        return;
      }
      if (disposed) return;
      sock = new WebSocket(url);
      sock.binaryType = "arraybuffer";
      ws.current = sock;
      sock.onmessage = (ev) => {
        if (typeof ev.data !== "string") {
          t.write(new Uint8Array(ev.data as ArrayBuffer));
          return;
        }
        const m = JSON.parse(ev.data);
        if (m.type === "ready") {
          setState("open");
          setSnapInfo(m.snapshot && image === undefined ? { id: m.snapshot.id } : null);
          if (snap && image === undefined && m.snapshot) snapId.current = m.snapshot.id;
          // Re-send the size once the process exists; the initial resize can race the start.
          sock?.send(JSON.stringify({ type: "resize", cols: t.cols, rows: t.rows }));
          if (active) t.focus();
        } else if (m.type === "exit") {
          setState("exited");
          t.write(
            `\r\n\x1b[2m[Process exited${m.code != null ? ` with code ${m.code}` : ""}. Press Enter to ${snap && image === undefined ? "go on in this snapshot" : "start a new session"}.]\x1b[0m\r\n`,
          );
          if (snap && image === undefined) askLeave.current("Back to the shell", true);
        } else if (m.type === "error") {
          setError(m.message);
          setState("error");
        }
      };
      sock.onclose = () => {
        if (ws.current === sock) ws.current = null;
        if (!disposed && stateRef.current !== "exited" && stateRef.current !== "error") {
          setState("exited");
          t.write("\r\n\x1b[2m[Connection closed. Press Enter to reconnect.]\x1b[0m\r\n");
        }
      };
    })();

    return () => {
      disposed = true;
      sock?.close();
      if (ws.current === sock) ws.current = null;
    };
  }, [containerId, image, on, snap, session, saved, debug]);

  // The snapshot's changes, for the Changes button (Docker's diff is cheap; only while the tab shows).
  useEffect(() => {
    if (!snapInfo || !active) return;
    let stop = false;
    const read = () =>
      getSnapshot(containerId, snapInfo.id)
        .then((s) => !stop && setSnapState(s))
        .catch(() => undefined);
    void read();
    const timer = setInterval(read, 5000);
    return () => {
      stop = true;
      clearInterval(timer);
    };
  }, [containerId, snapInfo, active, changesFor]);

  // Snapshots of earlier sessions whose changes weren't written back (kept a while by the backend).
  useEffect(() => {
    if (on || !canSnapshot || image !== undefined) {
      setPending([]);
      return;
    }
    let stop = false;
    listSnapshots(containerId)
      .then((list) => !stop && setPending(list.filter((x) => !x.open && pendingChanges(x).length > 0)))
      .catch(() => undefined);
    return () => {
      stop = true;
    };
  }, [containerId, on, canSnapshot, image, pendingTick]);

  const startSnapshot = async () => {
    // A kept snapshot of this container with changes is taken up again, no new copy.
    snapId.current = image === undefined && pending.length > 0 ? pending[0].id : null;
    if (image === undefined && !snapId.current) {
      try {
        const size = await snapshotSize(containerId);
        if (
          size.large &&
          !(await confirm({
            title: "Copy the container's changes?",
            message: `A snapshot copies everything this container changed (${formatBytes(size.sizeRw)}) into an image Pierside removes when you're done. That takes a while and needs as much disk space.`,
            confirmLabel: "Open snapshot shell",
          }))
        )
          return;
      } catch {
        /* size unknown: go on; the backend refuses what it must */
      }
    }
    setDebug(false);
    setDraftDebug(false);
    setSnapState(null);
    setSnap(true);
    setSession((n) => n + 1);
  };

  const leaveSnapshot = () => {
    snapId.current = null;
    setLeaving(null);
    setSnap(false);
    setSnapInfo(null);
    setSnapState(null);
    setSession((n) => n + 1);
  };

  // Leaving (or the shell exited): a snapshot with changes not written asks what to do with them.
  const requestLeave = async (stayLabel: string, exited = false) => {
    const id = snapInfo?.id;
    if (!id || image !== undefined) {
      if (!exited) leaveSnapshot();
      return;
    }
    let info: SnapshotInfo | null = null;
    try {
      info = await getSnapshot(containerId, id);
    } catch {
      /* gone: nothing to ask about */
    }
    if (info && pendingChanges(info).length > 0) setLeaving({ id, stayLabel });
    else if (!exited) leaveSnapshot();
  };
  askLeave.current = (stayLabel, exited) => void requestLeave(stayLabel, exited);

  // Fit + focus when the tab becomes visible.
  useEffect(() => {
    if (!active) return;
    requestAnimationFrame(() => {
      try {
        fit.current?.fit();
      } catch {
        /* hidden */
      }
      term.current?.focus();
    });
  }, [active]);

  const apply = useCallback(() => {
    setSaved(draft);
    setDebug(draftDebug);
    setSession((n) => n + 1);
  }, [draft, draftDebug, setSaved]);

  const startDebug = () => {
    setDraftDebug(true);
    setDebug(true);
    setSession((n) => n + 1);
  };
  // The container has no shell (distroless / scratch images): offer the debug shell.
  const noShell = !debug && !snap && !!error && /executable file not found|no such file or directory|not found in \$PATH/i.test(error);

  const dirty = draftDebug !== debug || (!draftDebug && (draft.shell !== saved.shell || draft.user !== saved.user || draft.workdir !== saved.workdir));
  const chip = { idle: ["Not running", "default"], connecting: ["Connecting…", "default"], open: ["Connected", "success"], exited: ["Ended", "default"], error: ["Error", "error"] }[state] as [
    string,
    "default" | "success" | "error",
  ];

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1, flexWrap: "wrap", rowGap: 1 }}>
        {snap && (
          <Tooltip title={image !== undefined ? "A throwaway container from this image, without network. Changes are discarded." : "A copy of the stopped container, without network; its volumes are read-only. Changes stay in the copy until you write them back."}>
            <Chip icon={<CameraAltOutlinedIcon />} label={image !== undefined ? "Image shell" : "Snapshot"} color="secondary" variant="outlined" />
          </Tooltip>
        )}
        {snap && snapInfo && (
          <Button variant="outlined" startIcon={<DifferenceOutlinedIcon />} onClick={() => setChangesFor(snapInfo.id)}>
            Changes{snapState ? ` (${choosableCount(snapState)})` : ""}…
          </Button>
        )}
        {snap && image === undefined && (
          <Button variant="text" onClick={() => void requestLeave("Stay in the snapshot")}>
            Leave snapshot
          </Button>
        )}
        <Select
          size="small"
          disabled={snap || image !== undefined}
          value={draftDebug ? "debug" : draft.shell}
          onChange={(e) => {
            const v = e.target.value;
            setDraftDebug(v === "debug");
            if (v !== "debug") setDraft({ ...draft, shell: v });
          }}
          sx={{ minWidth: 150 }}
        >
          <MenuItem value="auto">Auto (bash → sh)</MenuItem>
          <MenuItem value="sh">/bin/sh</MenuItem>
          <MenuItem value="bash">/bin/bash</MenuItem>
          <MenuItem value="debug">Debug shell (no shell needed)</MenuItem>
        </Select>
        <TextField
          placeholder="User (default)"
          disabled={draftDebug || snap || image !== undefined}
          value={draft.user}
          onChange={(e) => setDraft({ ...draft, user: e.target.value })}
          onKeyDown={(e) => e.key === "Enter" && apply()}
          sx={{ width: 150 }}
        />
        <TextField
          placeholder="Working directory"
          disabled={draftDebug || snap || image !== undefined}
          value={draft.workdir}
          onChange={(e) => setDraft({ ...draft, workdir: e.target.value })}
          onKeyDown={(e) => e.key === "Enter" && apply()}
          sx={{ width: 220 }}
        />
        <Tooltip title={dirty ? "Start a new session with these settings" : "Start a new session"}>
          <span>
            <Button variant={dirty && !snap ? "contained" : "outlined"} startIcon={<RefreshIcon />} onClick={snap ? () => setSession((n) => n + 1) : apply} disabled={!on}>
              {dirty && !snap ? "Apply" : "New session"}
            </Button>
          </span>
        </Tooltip>
        <Tooltip title="Your commands (Ctrl+Shift+P)">
          <span>
            <Button variant="outlined" startIcon={<TerminalIcon />} onClick={() => setPaletteOpen(true)} disabled={state !== "open"}>
              Commands
            </Button>
          </span>
        </Tooltip>
        <Box sx={{ flex: 1 }} />
        <Chip size="small" label={chip[0]} color={chip[1]} variant={chip[1] === "default" ? "outlined" : "filled"} />
      </Stack>
      {error && noShell && (
        <Alert severity="info" icon={<BugReportOutlinedIcon />} sx={{ mb: 1, alignItems: "flex-start" }}>
          <Typography sx={{ fontWeight: 600 }}>This container has no shell</Typography>
          <Typography variant="body2" sx={{ mt: 0.25 }}>
            Its image doesn't include /bin/sh (common for distroless and minimal images). A debug shell brings its own tools and runs next to the container, with its
            processes, network and files.
          </Typography>
          <Button variant="contained" size="small" startIcon={<BugReportOutlinedIcon />} onClick={startDebug} sx={{ mt: 1.25 }}>
            Start debug shell
          </Button>
        </Alert>
      )}
      {snap && image === undefined && running && (
        <Alert
          severity="warning"
          sx={{ mb: 1, alignItems: "center" }}
          action={
            <Button color="inherit" size="small" onClick={() => void requestLeave("Stay in the snapshot")}>
              Open live shell
            </Button>
          }
        >
          The container started: this snapshot no longer matches it, and its changes can't be written back. The snapshot shell goes on until you leave it.
        </Alert>
      )}
      {snap && image === undefined && !running && snapState && !snapState.valid && (
        <Alert
          severity="warning"
          sx={{ mb: 1, alignItems: "center" }}
          action={
            <Button color="inherit" size="small" onClick={() => void requestLeave("Stay in the snapshot")}>
              Leave snapshot
            </Button>
          }
        >
          The container has run since this snapshot was taken, so its changes can't be written back. Leave it and open a new snapshot shell to change the container.
        </Alert>
      )}
      {!on && pending.length > 0 && (
        <Alert
          severity="info"
          icon={<DifferenceOutlinedIcon />}
          sx={{ mb: 1, alignItems: "center" }}
          action={
            <Stack direction="row" spacing={1}>
              <Button color="inherit" size="small" onClick={() => setChangesFor(pending[0].id)}>
                Review
              </Button>
              {canSnapshot && !running && (
                <Button color="inherit" size="small" onClick={() => void startSnapshot()}>
                  Continue
                </Button>
              )}
            </Stack>
          }
        >
          Your last snapshot shell has {pendingChanges(pending[0]).length} change{pendingChanges(pending[0]).length === 1 ? "" : "s"} not written into the container. It is
          kept for 10 minutes: continue it, or review the changes.
        </Alert>
      )}
      {paused && armed && (
        <Alert severity="info" sx={{ mb: 1, py: 0 }}>
          The container is paused. This shell carries on when you resume it.
        </Alert>
      )}
      {error && !noShell && (
        <Alert severity="error" sx={{ mb: 1, py: 0 }}>
          {error}
        </Alert>
      )}
      <Box
        sx={{
          position: "relative",
          flex: 1,
          minHeight: 240,
          borderRadius: 1,
          border: 1,
          borderColor: "divider",
          bgcolor: theme.palette.mode === "dark" ? "#15191e" : "#ffffff",
          overflow: "hidden",
          "& .xterm": { height: "100%", p: 1 },
          "& .xterm-viewport": { bgcolor: "transparent !important" },
        }}
      >
        <Box ref={host} sx={{ position: "absolute", inset: 0, visibility: on ? "visible" : "hidden" }} />
        {!on && running && (
          <Stack alignItems="center" justifyContent="center" sx={{ position: "absolute", inset: 0 }}>
            <Typography color="text.secondary">The container is paused. The shell starts when you resume it.</Typography>
          </Stack>
        )}
        {!on && image !== undefined && (
          <Stack alignItems="center" justifyContent="center" spacing={1.5} sx={{ position: "absolute", inset: 0, px: 3, textAlign: "center" }}>
            <Typography color="text.secondary">
              A debug shell runs in a throwaway container from this image, without network, with Pierside's own tools. Nothing you change there is kept.
            </Typography>
            <Button variant="contained" startIcon={<BugReportOutlinedIcon />} onClick={() => void startSnapshot()}>
              Start debug shell
            </Button>
          </Stack>
        )}
        {!on && !running && image === undefined && (
          <Stack alignItems="center" justifyContent="center" spacing={1.5} sx={{ position: "absolute", inset: 0, px: 3, textAlign: "center" }}>
            <Typography color="text.secondary">The container isn't running, so there's no shell to attach to.</Typography>
            <Stack direction="row" spacing={1}>
              {onStart && (
                <Button variant="contained" startIcon={<PlayArrowIcon />} onClick={onStart}>
                  Start container
                </Button>
              )}
              {canSnapshot && (
                <Tooltip title="Look around in a copy of the stopped container, without starting it: no network, volumes read-only. You can write changes back while it stays stopped.">
                  <Button variant="outlined" startIcon={<CameraAltOutlinedIcon />} onClick={() => void startSnapshot()}>
                    {pending.length > 0 ? "Continue snapshot shell" : "Open snapshot shell"}
                  </Button>
                </Tooltip>
              )}
            </Stack>
          </Stack>
        )}
      </Box>
      {leaving && (
        <SnapshotChangesDialog
          open
          container={containerId}
          snapshotId={leaving.id}
          leaving={{ stayLabel: leaving.stayLabel, onLeave: leaveSnapshot }}
          onClose={() => setLeaving(null)}
        />
      )}
      {changesFor && (
        <SnapshotChangesDialog
          open
          container={containerId}
          snapshotId={changesFor}
          onClose={() => {
            setChangesFor(null);
            setPendingTick((n) => n + 1);
          }}
          onDiscarded={() => setPendingTick((n) => n + 1)}
        />
      )}
      <CommandPalette
        open={paletteOpen}
        target={target}
        onClose={() => setPaletteOpen(false)}
        onClosed={() => term.current?.focus()}
        onUse={(command, run) => typeCommand.current(command, run)}
      />
    </Box>
  );
}
