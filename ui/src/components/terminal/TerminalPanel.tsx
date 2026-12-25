/**
 * Bottom terminal panel (toggled from the footer).
 *   - SSH engine: an interactive shell on the server (WS /ws/host-shell), any command.
 *   - Local engine: a Docker console. An extension may only run the docker CLI on the host, so
 *     commands are `docker …`, run through Rancher's own CLI like in a terminal. Output streams, but
 *     there's no keyboard input: interactive commands (-it, login prompts) belong in the Exec tab.
 */
import { KeyboardEvent, useCallback, useEffect, useRef, useState } from "react";
import { Box, Button, Chip, FormControlLabel, IconButton, InputAdornment, Stack, Switch, TextField, Tooltip, Typography, useTheme } from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import BlockIcon from "@mui/icons-material/Block";
import StopIcon from "@mui/icons-material/Stop";
import RefreshIcon from "@mui/icons-material/Refresh";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { api } from "../../api/ddclient";
import { host as uiHost } from "../../host";
import { wsUrl } from "../../api/ws";
import { splitArgs } from "../../api/compose";
import { holdsSecret } from "../../api/secrets";
import { useFeedback } from "../Feedback";
import { useEngine } from "../../hooks/useEngine";
import { useHoldPage } from "../../hooks/useHoldPage";
import { usePersistentState } from "../../hooks/usePersistentState";
import { MONO } from "../../theme";
import { xtermTheme } from "../logs/xtermTheme";
import { clipboardKeyHandler } from "../logs/clipboardKeys";
import { terminalKeyHandler } from "../shell/terminalKeys";
import { PromptTracker } from "../shell/promptTracker";
import { hostInfo, localEngineLabel } from "../../hooks/useHostInfo";

/** An xterm filling its box, refitted on resize. */
function useXterm(interactive: boolean) {
  const theme = useTheme();
  const host = useRef<HTMLDivElement>(null);
  const [term, setTerm] = useState<Terminal | null>(null);
  const fit = useRef<FitAddon | null>(null);
  // The clipboard keys, made once (they also listen for paste and right click): a session adds its own
  // keys in front of them.
  const clip = useRef<((e: globalThis.KeyboardEvent) => boolean) | null>(null);
  const beforePaste = useRef<(() => void) | null>(null); // set by a session: e.g. delete a selected part first
  useEffect(() => {
    if (!host.current) return;
    const t = new Terminal({
      fontFamily: MONO,
      fontSize: 12.5,
      convertEol: !interactive,
      cursorBlink: interactive,
      disableStdin: !interactive,
      scrollback: 5000,
      theme: xtermTheme(theme, theme.palette.mode === "dark" ? "#15191e" : "#ffffff"),
    });
    const f = new FitAddon();
    t.loadAddon(f);
    t.open(host.current);
    const keys = clipboardKeyHandler(t, { interactive, beforePaste: () => beforePaste.current?.() });
    clip.current = keys;
    t.attachCustomKeyEventHandler(keys);
    if (!interactive) t.write("\x1b[?25l"); // no cursor in the output area
    fit.current = f;
    const ro = new ResizeObserver(() => {
      try {
        f.fit();
      } catch {
        /* hidden */
      }
    });
    ro.observe(host.current);
    setTerm(t);
    return () => {
      ro.disconnect();
      t.dispose();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return { host, term, clip, beforePaste };
}

const box = { flex: 1, minHeight: 0, position: "relative", "& .xterm": { height: "100%", p: 1 }, "& .xterm-viewport": { bgcolor: "transparent !important" } } as const;

// ---- local engine: Docker console -----------------------------------------------------------

const INTERACTIVE_FLAG = /^-(-interactive|-tty|[a-zA-Z]*[it][a-zA-Z]*)$/;

/** Why a command can't run here (it needs keyboard input), or null. */
function needsInput(args: string[]): string | null {
  const [cmd, sub] = args;
  if (["run", "exec", "start", "attach", "create"].includes(cmd) || (cmd === "container" && ["run", "exec", "start", "attach"].includes(sub))) {
    const flags = args.filter((a) => a.startsWith("-") && !a.includes("="));
    if (cmd === "attach" || flags.some((f) => INTERACTIVE_FLAG.test(f) && !/^--(?!interactive|tty)/.test(f))) {
      return "This command needs keyboard input, which the console can't provide. Leave out -i/-t, or use the container's Exec tab for a shell.";
    }
  }
  if (cmd === "login" && !args.includes("--password-stdin") && !args.some((a) => a === "-p" || a.startsWith("--password"))) {
    return "docker login asks for a password interactively, which the console can't do. Run it in a terminal.";
  }
  return null;
}

/** Local engine outside Rancher (the separate window): no way to run host commands. */
function ConsoleUnavailable() {
  return (
    <Typography color="text.secondary" sx={{ p: 2 }}>
      The Docker console runs docker commands through {hostInfo().host === "rancher-extension" ? "Rancher" : hostInfo().hostName}, so it works inside {hostInfo().hostName} only (not in the separate window). On an SSH engine, the terminal is a shell on the server and works everywhere.
    </Typography>
  );
}

function DockerConsole() {
  const { host, term } = useXterm(false);
  const [line, setLine] = useState("");
  // Commands with a password or a variable's value are remembered only while the panel is open.
  const [kept, setKept] = usePersistentState<string[]>("terminal.history", []);
  const [history, setHistory] = useState(kept);
  useEffect(() => {
    if (kept.some(holdsSecret)) setKept(kept.filter((x) => !holdsSecret(x))); // written by earlier versions
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [pos, setPos] = useState<number | null>(null); // position while browsing history
  const [running, setRunning] = useState(false);
  useHoldPage(running);
  const proc = useRef<{ close: () => void } | null>(null);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const via = hostInfo().host === "rancher-extension" ? "Rancher" : hostInfo().hostName;
    term?.write(`\x1b[2mDocker console: runs docker commands on the local engine through ${via}, like a terminal would.\r\n` + "Type a command without the leading `docker`, e.g. `ps -a` or `compose ls`.\x1b[0m\r\n");
  }, [term]);

  // Closing the panel stops what still runs (`logs -f`, `stats`), as closing a terminal would.
  useEffect(
    () => () => {
      proc.current?.close();
      proc.current = null;
    },
    [],
  );

  const run = () => {
    const text = line.trim().replace(/^docker\s+/, "");
    if (!text || running || !term) return;
    const add = (h: string[]) => [...h.filter((x) => x !== text), text].slice(-50);
    setHistory(add);
    if (!holdsSecret(text)) setKept(add);
    setPos(null);
    setLine("");
    term.write(`\r\n\x1b[36m$ docker ${text}\x1b[0m\r\n`);
    const args = splitArgs(text);
    const why = needsInput(args);
    if (why) {
      term.write(`\x1b[33m${why}\x1b[0m\r\n`);
      return;
    }
    setRunning(true);
    let failed = false;
    proc.current = uiHost.dockerCli!(args, {
      // Whole lines, written back with a break each.
      onLine: (l) => term.write(l.m + "\n"),
      onError: (message) => {
        failed = true;
        term.write(`\x1b[31m${message}\x1b[0m\r\n`);
      },
      onClose: (code) => {
        if (code && !failed) term.write(`\x1b[2m(exit code ${code})\x1b[0m\r\n`);
        setRunning(false);
        proc.current = null;
        requestAnimationFrame(() => input.current?.focus());
      },
    });
  };

  const stop = () => {
    proc.current?.close();
    term?.write("\x1b[2m(stopped)\x1b[0m\r\n");
  };

  const onKey = (e: KeyboardEvent) => {
    if (e.key === "Enter") run();
    else if (e.key === "ArrowUp" && history.length) {
      e.preventDefault();
      const p = pos === null ? history.length - 1 : Math.max(0, pos - 1);
      setPos(p);
      setLine(history[p]);
    } else if (e.key === "ArrowDown" && pos !== null) {
      e.preventDefault();
      const p = pos + 1;
      if (p >= history.length) {
        setPos(null);
        setLine("");
      } else {
        setPos(p);
        setLine(history[p]);
      }
    } else if (e.key === "c" && e.ctrlKey && running && !window.getSelection()?.toString()) {
      e.preventDefault();
      stop();
    }
  };

  return (
    <>
      <Box sx={box}>
        <Box ref={host} sx={{ position: "absolute", inset: 0 }} />
      </Box>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ px: 1, py: 0.75, borderTop: 1, borderColor: "divider" }}>
        <TextField
          inputRef={input}
          fullWidth
          size="small"
          autoFocus
          value={line}
          onChange={(e) => setLine(e.target.value)}
          onKeyDown={onKey}
          placeholder={running ? "Running… (Ctrl+C stops it)" : "ps -a"}
          disabled={running}
          InputProps={{
            sx: { fontFamily: MONO, fontSize: 12.5 },
            startAdornment: (
              <InputAdornment position="start">
                <Typography sx={{ fontFamily: MONO, fontSize: 12.5, color: "text.secondary" }}>$ docker</Typography>
              </InputAdornment>
            ),
          }}
          inputProps={{ "aria-label": "Docker command", spellCheck: false }}
        />
        {running ? (
          <Button size="small" color="error" variant="outlined" startIcon={<StopIcon />} onClick={stop}>
            Stop
          </Button>
        ) : (
          <Button size="small" variant="contained" onClick={run} disabled={!line.trim()}>
            Run
          </Button>
        )}
        <Tooltip title="Clear output">
          <IconButton onClick={() => term?.clear()} aria-label="Clear output">
            <BlockIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      </Stack>
    </>
  );
}

// ---- SSH engine: shell on the server ---------------------------------------------------------

// One per terminal, kept across its sessions: it hooks into the terminal when made. A server's shell
// sends no prompt markers, so the prompt is recognised by its usual ending (see PromptTracker).
const prompts = new WeakMap<Terminal, PromptTracker>();
function promptOf(t: Terminal): PromptTracker {
  let p = prompts.get(t);
  if (!p) prompts.set(t, (p = new PromptTracker(t, true)));
  return p;
}

function ServerShell({ onRoot }: { onRoot: (root: boolean) => void }) {
  const { host, term, clip, beforePaste } = useXterm(true);
  const [state, setState] = useState<"connecting" | "open" | "ended" | "error">("connecting");
  const [session, setSession] = useState(0);

  useEffect(() => {
    if (!term) return;
    let sock: WebSocket | null = null;
    let disposed = false;
    term.reset();
    setState("connecting");
    onRoot(false);
    const subs: { dispose: () => void }[] = [];
    (async () => {
      const url = await wsUrl("/ws/host-shell", { cols: String(term.cols), rows: String(term.rows) });
      if (disposed) return;
      sock = new WebSocket(url);
      sock.binaryType = "arraybuffer";
      sock.onmessage = (ev) => {
        if (typeof ev.data !== "string") return term.write(new Uint8Array(ev.data));
        const m = JSON.parse(ev.data) as { type: string; message?: string; code?: number; root?: boolean };
        if (m.type === "ready") {
          setState("open");
          onRoot(!!m.root);
          term.focus();
        } else if (m.type === "exit") {
          setState("ended");
          onRoot(false);
          term.write(`\r\n\x1b[2m(shell ended${m.code ? `, exit code ${m.code}` : ""})\x1b[0m\r\n`);
        } else if (m.type === "error") {
          setState("error");
          term.write(`\r\n\x1b[31m${m.message}\x1b[0m\r\n`);
        }
      };
      sock.onclose = () => {
        setState((s) => (s === "open" || s === "connecting" ? "ended" : s));
        onRoot(false);
      };
      const send = (msg: object) => sock?.readyState === WebSocket.OPEN && sock.send(JSON.stringify(msg));
      subs.push(term.onData((data) => send({ type: "input", data })));
      subs.push(term.onResize(({ cols, rows }) => send({ type: "resize", cols, rows })));
      // The keys of a container's shell: editing by word (Ctrl+Backspace / Delete / Left / Right) and
      // selecting with Shift (by word with Ctrl+Shift, to the line's ends with Shift+Home / End).
      const prompt = promptOf(term);
      // Dev-only hook for browser tests (stripped from production builds).
      if (import.meta.env.DEV) (window as unknown as { __dsServerShell?: Terminal }).__dsServerShell = term;
      const edit = terminalKeyHandler(term, (data) => send({ type: "input", data }), prompt);
      term.attachCustomKeyEventHandler((e) => edit(e) && (clip.current?.(e) ?? true));
      // Pasting over a selection in the command line replaces it, as typing does.
      beforePaste.current = () => {
        const keys = term.hasSelection() ? prompt.deleteSelectionKeys() : null;
        if (keys) {
          send({ type: "input", data: keys });
          term.clearSelection();
        }
        prompt.resetExpected();
      };
      subs.push({ dispose: () => (beforePaste.current = null) });
      subs.push({ dispose: () => clip.current && term.attachCustomKeyEventHandler(clip.current) });
    })().catch((e) => {
      setState("error");
      term.write(`\x1b[31m${(e as Error).message}\x1b[0m\r\n`);
    });
    return () => {
      disposed = true;
      subs.forEach((s) => s.dispose());
      sock?.close();
    };
  }, [term, session, onRoot]);

  return (
    <>
      <Box sx={box}>
        <Box ref={host} sx={{ position: "absolute", inset: 0 }} />
      </Box>
      {(state === "ended" || state === "error") && (
        <Stack direction="row" justifyContent="center" sx={{ py: 0.75, borderTop: 1, borderColor: "divider" }}>
          <Button size="small" startIcon={<RefreshIcon />} onClick={() => setSession((n) => n + 1)}>
            New session
          </Button>
        </Stack>
      )}
    </>
  );
}

/** The server's Root terminal switch (per server, off by default). Changing it starts a new session. */
function useRootTerminal(engineId: string | undefined, remote: boolean) {
  const { confirm, toast } = useFeedback();
  const [setting, setSetting] = useState<{ on: boolean; problem: string | null } | null>(null);
  const [restart, setRestart] = useState(0);
  useEffect(() => {
    setSetting(null);
    if (!remote) return;
    let current = true;
    api
      .get<{ on: boolean; problem: string | null }>("/hostfs/root-terminal")
      .then((s) => current && setSetting(s))
      .catch(() => undefined);
    return () => {
      current = false;
    };
  }, [engineId, remote]);
  const change = async (on: boolean) => {
    if (on) {
      const ok = await confirm({
        title: "Open this server's terminal as root?",
        message:
          "The terminal will start a privileged helper container on this server and open a root shell on the server itself, not in a container. Whatever you type runs as root, with no password and without the server's sudo rules or sudo log. Use it only if you may be root on this server. Everything started in this terminal ends when it closes or loses its connection, tmux and nohup too, so a long job like a system upgrade can be left half done: start those with systemd-run. The shell you have open now ends.",
        confirmLabel: "Use root terminal",
        destructive: true,
      });
      if (!ok) return;
    }
    try {
      await api.put("/hostfs/root-terminal", { allow: on, engine: engineId });
      setSetting((s) => s && { ...s, on });
      setRestart((n) => n + 1);
    } catch (e) {
      toast("error", (e as Error).message);
    }
  };
  return { setting, restart, change };
}

// ---- panel -------------------------------------------------------------------------------------

export function TerminalPanel({ onClose }: { onClose: () => void }) {
  const { engine } = useEngine();
  const meta = engine?.engine;
  const remote = meta?.type === "ssh";
  const [height, setHeight] = usePersistentState("terminal.height", 280);
  const { setting, restart, change } = useRootTerminal(meta?.id, remote);
  const [isRoot, setIsRoot] = useState(false);
  const drag = useRef<{ y: number; h: number } | null>(null);

  const onMove = useCallback(
    (e: MouseEvent) => {
      if (!drag.current) return;
      setHeight(Math.max(140, Math.min(window.innerHeight - 200, drag.current.h + drag.current.y - e.clientY)));
    },
    [setHeight],
  );
  useEffect(() => {
    const up = () => (drag.current = null);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", up);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", up);
    };
  }, [onMove]);

  return (
    <Box sx={{ height, flexShrink: 0, display: "flex", flexDirection: "column", borderTop: 1, borderColor: "divider", bgcolor: "background.paper", position: "relative" }}>
      <Box
        onMouseDown={(e) => (drag.current = { y: e.clientY, h: height })}
        sx={{ position: "absolute", top: -3, left: 0, right: 0, height: 6, cursor: "ns-resize", zIndex: 2 }}
        aria-label="Resize terminal"
      />
      <Stack direction="row" alignItems="center" spacing={1} sx={{ px: 1.5, py: 0.5, borderBottom: 1, borderColor: "divider" }}>
        <Typography variant="body2" sx={{ fontWeight: 600 }}>
          {remote ? "Shell" : "Docker console"}
        </Typography>
        <Typography variant="body2" color="text.secondary" noWrap>
          {remote ? meta?.target : localEngineLabel(hostInfo())}
        </Typography>
        {isRoot && <Chip size="small" color="error" label="root" />}
        <Box sx={{ flex: 1 }} />
        {remote && setting && (
          <Tooltip
            title={
              setting.problem ??
              "Open this server's terminal as root, through a privileged helper container. Remembered for this server. Your account can do this because it may use Docker there. When the terminal closes or loses its connection, everything started in it ends, tmux and nohup too; for long jobs use systemd-run."
            }
          >
            <span>
              <FormControlLabel
                control={<Switch size="small" checked={setting.on} disabled={!!setting.problem && !setting.on} onChange={(e) => void change(e.target.checked)} />}
                label="Root terminal"
                sx={{ mr: 0.5 }}
              />
            </span>
          </Tooltip>
        )}
        <Tooltip title="Close terminal">
          <IconButton onClick={onClose} aria-label="Close terminal">
            <CloseIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      </Stack>
      {/* A different engine is a different session. */}
      {remote ? <ServerShell key={`${meta?.id}-${restart}`} onRoot={setIsRoot} /> : uiHost.dockerCli ? <DockerConsole key={meta?.id ?? "local"} /> : <ConsoleUnavailable />}
    </Box>
  );
}
