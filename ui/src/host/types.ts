/**
 * What the program around the UI provides. The UI runs inside Rancher Desktop (ddClient), in a plain
 * browser (the separate window served by the backend, or the Vite dev server), and later in Pierside's
 * own desktop app. Views never talk to ddClient directly: they use `host` (host/index.ts).
 *
 * An optional member means "this host can't do that": callers test for the member and show their
 * "not available here" state, never ask which host it is.
 */

export type HostKind = "rancher" | "docker-desktop" | "browser" | "app";
export type Severity = "success" | "warning" | "error";

export interface CliLine {
  s: "stdout" | "stderr";
  m: string;
}

export interface CliRun {
  /** Stops the process; onClose still follows. */
  close(): void;
}

export interface CliHandlers {
  cwd?: string;
  /** Whole lines, without their line break. */
  onLine(line: CliLine): void;
  /** The process couldn't run (onClose(-1) follows). Without a handler it arrives as a stderr line. */
  onError?(message: string): void;
  /** Exit code; -1 when the process couldn't be started or reported none. Called once. */
  onClose(code: number): void;
}

export interface RegistryLogins {
  items: { server: string; username: string; secret: string; kind: "password" | "identitytoken" }[];
  missing: { server: string; reason: "noLogin" | "noHost" }[];
}

export interface AutostartState {
  enabled: boolean;
  minimized: boolean;
}

/** What closing the app's window does: end Pierside, or keep it running behind its tray icon. */
export type OnClose = "quit" | "tray";

/** Pierside's own engine (the app on Windows: a WSL2 distro of its own, app/src-tauri/src/own_engine.rs). */
export interface OwnEngineStatus {
  installed: boolean;
  running: boolean;
  version: string | null;
  /** Its disk (ext4.vhdx): grows with images and volumes, never shrinks by itself. */
  diskBytes: number | null;
  pool: string | null;
  /** Its network rules are in place (null: not running, unknown). */
  rulesOk: boolean | null;
  /** When something else last removed its network rules and they were set again (UTC, ISO). */
  rulesRestored: string | null;
  /** Its daemon.json has settings of the user's (null: not running, unknown). */
  configCustom: boolean | null;
  /** The app brings a newer engine, whose download failed: why (absent: older app). */
  updateWaits?: string | null;
}

/** WSL 2's limits as %USERPROFILE%\.wslconfig sets them (null: WSL's default). */
export interface WslConfigLimits {
  memory: string | null;
  memoryBytes: number | null;
  processors: number | null;
  swap: string | null;
  swapBytes: number | null;
}

/** About → Pierside's engine → Settings (own_engine.rs `Settings`). */
export interface OwnEngineSettings {
  /** The engine's daemon.json as it is (/etc/pierside/daemon.json in the distro). */
  daemonText: string;
  pool: string | null;
  /** dockerd runs. */
  running: boolean;
  /** The engine's networks besides bridge, host and none (null: not running, unknown). */
  networks: string[] | null;
  /** ext4.vhdx on Windows, and what the distro uses of it. */
  vhdxBytes: number | null;
  usedBytes: number | null;
  /** What WSL gives the distros now. */
  memoryBytes: number | null;
  swapBytes: number | null;
  cpus: number | null;
  /** null: there is no .wslconfig. */
  wslconfig: WslConfigLimits | null;
  wslconfigPath: string | null;
}

/** The docker CLI Pierside downloads for terminals (cli_download.rs). */
export type CliDownload =
  | { state: "absent"; available: boolean; bytes: number | null }
  | { state: "installed"; version: string }
  | { state: "downloading"; detail: string | null; fraction: number | null }
  | { state: "failed"; reason: string };

/** The docker context `pierside`, the named pipe behind it and the CLI terminals get (cli_context.rs). */
export interface CliContextStatus {
  /** The switch (on by default). */
  enabled: boolean;
  /** "ready": ours; "taken": someone else's context has the name; "noCli": no docker CLI to make it with yet. */
  context: "ready" | "missing" | "taken" | "error" | "noCli";
  detail: string | null;
  /** It is the CLI's current context (`docker context use`). */
  current: boolean;
  /** The pipe is served only while the app runs on its own engine. */
  pipe: { state: "serving" } | { state: "notServing" } | { state: "failed"; reason: string };
  /** The docker CLI terminals get (null: none yet). */
  cli: string | null;
  /** The user has a docker CLI of their own. */
  ownCli: boolean;
  download: CliDownload;
  /** DOCKER_HOST is set: it wins over every context. */
  dockerHost: boolean;
  /** The one-time prompt to switch was answered. */
  offered: boolean;
}

/** How a settings change or a compaction that went through the start screen ended. */
export type OwnEngineOutcome =
  | { kind: "applied"; pool: string | null }
  | { kind: "undone" }
  | { kind: "reverted"; error: string }
  | { kind: "failed"; error: string }
  | { kind: "compacted"; before: number; after: number }
  | { kind: "compactRefused" }
  | { kind: "compactInUse" }
  | { kind: "compactFailed"; error: string };

/** Something the desktop app itself has to say (notices.rs). */
export interface AppNotice {
  severity: Severity;
  text: string;
}

export interface Host {
  kind: HostKind;
  /** The user's computer: "win32" | "darwin" | "linux", or null when the host can't tell. */
  platform: string | null;

  /** A JSON request to the backend, with the session token. Rejects with ApiError. */
  request<T>(method: string, url: string, body?: unknown): Promise<T>;
  /** The session token for ws:// URLs and binary transfers on the backend's TCP port; "" if unknown. */
  token(refresh?: boolean): Promise<string>;
  /** The events socket closed: before the token is sent again, check that the backend is still ours. */
  connectionLost?(): void;
  /** Error report to POST /diag (needs no token); never throws. */
  diag(body: unknown): void;
  openExternal(url: string): void;
  /** What the app itself has to say: what waits, and what comes. Returns the end of listening. */
  appNotices?(show: (n: AppNotice) => void): () => void;

  /** A system notification shown by the host itself, whether or not the page reports itself focused. */
  /** Rejects, with the reason for the user, when the system didn't show it (Linux without a notification service, Docker Desktop). */
  notify?(severity: Severity, title: string, body: string): Promise<void>;
  /** The host's own file dialog; null when cancelled. */
  pickPaths?(opts: { folder?: boolean; filters?: { name: string; extensions: string[] }[] }): Promise<string[] | null>;
  /** One of Pierside's host binaries (metadata.json `host.binaries`). Throws {stderr, message} if it can't start. */
  runHostBinary?(name: string, args: string[]): Promise<{ stdout: string; stderr: string }>;
  /** The user's own docker CLI, streaming its output (args without the leading "docker"). */
  dockerCli?(args: string[], handlers: CliHandlers): CliRun;
  /** The user's docker logins for these registries (host[:port], docker.io for Docker Hub), read where
   *  the engine's docker CLI keeps them: ~/.docker/config.json and its credential helpers (in the WSL
   *  distro when the app's CLI runs there). Only when the backend asks for one (services/credentials.py);
   *  the answer goes straight to the backend and is never kept in the page. */
  registryCredentials?(servers: string[]): Promise<RegistryLogins>;

  /** Pierside's app updates itself: `check` = the version it would install (null: none for this build). */
  appUpdate?: {
    check(): Promise<{ version: string } | null>;
    /** Downloads, installs and restarts the app; resolves only if that failed to happen. */
    install(onProgress: (downloaded: number, total: number | null) => void): Promise<void>;
    /** Why the update Pierside was closed for wasn't installed, once (null: nothing to say). */
    takeError?(): Promise<string | null>;
  };

  /** The licence files bundled with Pierside's app itself (its crates, WebView2, the AppImage's libraries). */
  appLicenses?(): Promise<{ name: string; text: string }[]>;

  /** Pierside's app starts when the user signs in (`enabled`), then with its window minimized (`minimized`).
   *  `enabled` is also off when the system's own startup settings switched it off. */
  autostart?: {
    get(): Promise<AutostartState>;
    set(s: AutostartState): Promise<void>;
  };

  /** What closing the app's window does. `get` resolves null where closing always quits (Linux); a null
   *  `choice` = not chosen yet, the app asks at the first close. */
  closeBehavior?: {
    get(): Promise<{ choice: OnClose | null } | null>;
    set(choice: OnClose): Promise<void>;
  };

  /** Colours of the host's own window frame (title bar): fixed light / dark, or null = the system's. */
  setWindowTheme?(mode: "light" | "dark" | null): void;

  /** Find the backend again and open a new session (Pierside's app); absent: the user has to. */
  reconnect?(): void;

  /** Pierside's app: back to its start screen to choose the docker context it runs the backend on. */
  chooseContext?(): void;
  /** Pierside's own engine: its state, and removing it with all its containers, images and volumes
   *  (when the app runs on it, the window goes to the start screen first). */
  ownEngine?: {
    status(): Promise<OwnEngineStatus>;
    remove(): Promise<void>;
    /** Reads the engine (starts its distro, not dockerd, when it isn't running). */
    settings(): Promise<OwnEngineSettings>;
    /** Saves daemon.json (checked by dockerd) and, with `pool`, another address pool. "saved": used at
     *  the engine's next start; "restarting": the app runs on it, so the window goes to the start
     *  screen while dockerd restarts (the outcome: `takeResult`). */
    apply(daemon: string, pool: string | null): Promise<"saved" | "restarting">;
    /** Compacts its disk (Windows asks for permission). null: the app runs on it and the window goes to
     *  the start screen (the outcome: `takeResult`). `shutdownWsl` stops every WSL distro first. */
    compact(shutdownWsl: boolean): Promise<OwnEngineOutcome | null>;
    /** The outcome of the last change that went through the start screen, once. */
    takeResult(): Promise<OwnEngineOutcome | null>;
    /** .wslconfig in Notepad (fails when there is none). */
    openWslConfig(): Promise<void>;
  };
  /** Pierside's own engine from the user's terminal: the docker context `pierside` (a named pipe the app
   *  serves while it runs on the engine) and the docker CLI downloaded when the user has none. */
  cliContext?: {
    status(): Promise<CliContextStatus>;
    /** On: make the context (and the CLI when needed); off: remove the context (only ours). */
    set(enabled: boolean): Promise<void>;
    /** `docker context use pierside`, only when the user asks. */
    use(): Promise<void>;
    /** The one-time prompt was answered ("Not now"). */
    answered(): Promise<void>;
    /** Download (or try again) the docker CLI. */
    download(): Promise<void>;
  };
  /** How a command meant for the app's engine starts (the AI access bridge): `["docker"]`,
   *  `["docker", "--context", <chosen>]`, or `["wsl.exe", "-d", <distro>, "--exec", "docker"]` for
   *  Docker Engine in a WSL distro. */
  dockerPrefix?(): Promise<string[]>;
  /** The app's docker CLI runs inside a WSL distro: Linux paths (Compose projects started there) are
   *  its own, and Windows paths are translated for it (app/src-tauri/src/wsl.rs). */
  dockerInWsl?(): boolean;

  /** Can open the backend's separate window (a host that already is a separate window can't). */
  canOpenSeparateWindow: boolean;
  /** Ctrl+V never reaches the page as a paste event, so editors read the clipboard themselves. */
  pasteViaClipboardApi: boolean;
  /** Closing or reloading the page can ask the user first (`beforeunload`). Electron refuses silently instead,
   *  and the app loads its own pages in the window, which mustn't wait for an answer. */
  asksBeforeClosing?: boolean;
  /** Told what isn't saved or sent yet, so that the program around the UI asks before it quits. */
  unsavedWork?(edits: string[], uploads: string[]): void;
}
