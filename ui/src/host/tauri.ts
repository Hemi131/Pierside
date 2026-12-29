/**
 * Inside Pierside's desktop app (app/src-tauri). The page is the backend's own /app/ (opened with a
 * one-time ticket, like the separate window), so requests, the token and diagnostics are the
 * browser host's; the app adds what the page can't do itself, through Tauri's IPC, as granted by
 * app/src-tauri/capabilities/remote-ui.json:
 *   - links in the default browser (opener), file dialogs, desktop notifications;
 *   - the user's docker CLI (commands docker_cli / docker_cli_kill in bridge.rs);
 *   - a new session after the backend restarted (reconnect);
 *   - choosing the engine: a docker context or Docker Engine in a WSL distro (choose_context, app_engine);
 *   - the window frame's light / dark (core window set_theme).
 *
 * The only file that may use window.__TAURI__ (dev/tests/test_host_imports.mjs checks).
 */
import { browserHost } from "./browser";
import { registryLogins } from "./registryLogins";
import type { AppNotice, CliContextStatus, CliHandlers, CliRun, Host, OwnEngineOutcome, OwnEngineSettings, OwnEngineStatus, Severity } from "./types";

interface TauriChannel<T> {
  onmessage: (message: T) => void;
}
interface TauriGlobal {
  core: {
    invoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T>;
    Channel: new <T>() => TauriChannel<T>;
  };
  event: {
    listen<T>(event: string, handler: (e: { payload: T }) => void): Promise<() => void>;
  };
}

type CliEvent = { type: "line"; s: "stdout" | "stderr"; m: string } | { type: "error"; message: string } | { type: "close"; code: number };

const tauri = (): TauriGlobal | undefined => (typeof window !== "undefined" ? (window as unknown as { __TAURI__?: TauriGlobal }).__TAURI__ : undefined);

export function detectTauri(): boolean {
  return !!tauri()?.core?.invoke;
}

function platform(): string | null {
  const p = (typeof navigator !== "undefined" && navigator.platform) || "";
  if (p.startsWith("Win")) return "win32";
  if (p.startsWith("Mac")) return "darwin";
  return p ? "linux" : null;
}

export function tauriHost(): Host {
  const { invoke, Channel } = tauri()!.core;
  const { listen } = tauri()!.event;
  // Once per page: the app leaves this page for its start screen, and many requests fail at once.
  let reconnecting = false;
  const reconnect = () => {
    if (reconnecting) return;
    reconnecting = true;
    void invoke("reconnect").catch(() => (reconnecting = false));
  };
  const base = browserHost(reconnect);
  // How the app's docker commands start; asked once per page (a new engine choice goes through the
  // start screen, which loads the page again).
  const prefix = invoke<string[]>("app_engine").catch(() => ["docker"]);
  let inWsl = false;
  void prefix.then((p) => (inWsl = p[0] === "wsl.exe"));

  function dockerCli(args: string[], h: CliHandlers): CliRun {
    const ch = new Channel<CliEvent>();
    let closed = false;
    let killed = false;
    let id: number | null = null;
    ch.onmessage = (e) => {
      if (closed) return;
      if (e.type === "line") h.onLine({ s: e.s, m: e.m });
      else if (e.type === "error") {
        if (h.onError) h.onError(e.message);
        else h.onLine({ s: "stderr", m: `Pierside: ${e.message}` });
      } else {
        closed = true;
        h.onClose(e.code ?? -1);
      }
    };
    invoke<number>("docker_cli", { args, cwd: h.cwd ?? null, onEvent: ch }).then(
      (runId) => {
        id = runId;
        if (killed) void invoke("docker_cli_kill", { id });
      },
      (e) => {
        if (closed) return;
        closed = true;
        const message = String((e as Error)?.message ?? e);
        if (h.onError) h.onError(message);
        else h.onLine({ s: "stderr", m: `Pierside: ${message}` });
        h.onClose(-1);
      },
    );
    return {
      close: () => {
        killed = true;
        if (id !== null) void invoke("docker_cli_kill", { id });
      },
    };
  }

  // Pierside's host helper (app/src-tauri/src/hostbin.rs): the Claude Code / Devin CLI setup and the
  // docker logins. Rejects like Rancher's host.cli.exec, with {stderr, message}, which api/assistants.ts shows.
  async function runHostBinary(name: string, args: string[]): Promise<{ stdout: string; stderr: string }> {
    try {
      return await invoke<{ stdout: string; stderr: string }>("run_host_binary", { name, args });
    } catch (e) {
      const message = String((e as Error)?.message ?? e);
      throw { stderr: message, message };
    }
  }

  // One at a time, so the app ends up with the newest.
  let work: Promise<unknown> = Promise.resolve();

  return {
    ...base,
    kind: "app",
    asksBeforeClosing: false,
    unsavedWork: (edits, uploads) => void (work = work.then(() => invoke("unsaved_work", { edits, uploads })).catch(() => undefined)),
    platform: platform(),
    openExternal: (url) => void invoke("plugin:opener|open_url", { url }).catch(() => undefined),
    // Fails when the system has nowhere to show it (Linux without a notification service, e.g. WSLg):
    // the plugin itself reports success either way, so the app asks first.
    async notify(_severity: Severity, title, body) {
      try {
        await invoke<void>("notifications_available");
      } catch {
        throw new Error("The system didn't show the notification. On Linux, the desktop needs a notification service (GNOME, KDE and others have one; WSLg doesn't).");
      }
      await invoke<void>("plugin:notification|notify", { options: { title, body } });
    },
    async pickPaths({ folder, filters }) {
      const r = await invoke<string | string[] | null>("plugin:dialog|open", { options: { directory: !!folder, multiple: false, filters: filters ?? [] } });
      if (r === null || r === undefined) return null;
      return Array.isArray(r) ? r : [r];
    },
    dockerCli,
    runHostBinary,
    // The user's docker logins, where the app's docker CLI keeps them (inside the WSL distro when it runs there).
    registryCredentials: registryLogins(runHostBinary, platform(), async () => {
      const p = await prefix;
      return p[0] === "wsl.exe" && p[1] === "-d" ? p[2] : null;
    }),
    appUpdate: {
      check: () => invoke<{ version: string } | null>("update_check"),
      async install(onProgress) {
        const stop = await listen<{ downloaded: number; total: number | null }>("update-progress", (e) => onProgress(e.payload.downloaded, e.payload.total));
        try {
          await invoke("update_install");
        } finally {
          stop();
        }
      },
      // An app older than this UI has no such command.
      takeError: () => invoke<string | null>("update_take_error").catch(() => null),
    },
    appNotices(show) {
      let over = false;
      // An app older than this UI has no such command.
      const take = () => void invoke<AppNotice[]>("app_notices").then((all) => all.forEach(show), () => undefined);
      let stop = () => {};
      void listen<null>("app-notice", take).then(
        (s) => {
          stop = s;
          if (over) s();
          else take(); // what came before; listening first, so nothing falls between
        },
        () => undefined,
      );
      return () => {
        over = true;
        stop();
      };
    },
    appLicenses: () => invoke<{ name: string; text: string }[]>("app_licenses"),
    autostart: {
      get: () => invoke<{ enabled: boolean; minimized: boolean }>("autostart_get"),
      set: (s) => invoke<void>("autostart_set", { enabled: s.enabled, minimized: s.minimized }),
    },
    closeBehavior: {
      get: () => invoke<{ choice: "quit" | "tray" | null } | null>("close_behavior_get"),
      set: (choice) => invoke<void>("close_behavior_set", { choice }),
    },
    // The title bar (and, on Windows, the webview's prefers-color-scheme) of the one window "main".
    // The app also keeps the choice, so its start screen opens in it next time; an app without that
    // command (older than this UI) still gets the frame's colours.
    setWindowTheme: (mode) =>
      void invoke("window_theme", { mode }).catch(() => invoke("plugin:window|set_theme", { label: "main", value: mode }).catch(() => undefined)),
    reconnect,
    chooseContext: () => void invoke("choose_context").catch(() => undefined),
    ownEngine: {
      status: () => invoke<OwnEngineStatus>("own_engine_status"),
      remove: () => invoke<void>("own_engine_remove"),
      settings: () => invoke<OwnEngineSettings>("own_engine_settings"),
      apply: (daemon, pool) => invoke<"saved" | "restarting">("own_engine_settings_apply", { daemon, pool }),
      compact: (shutdownWsl) => invoke<OwnEngineOutcome | null>("own_engine_compact", { shutdownWsl }),
      takeResult: () => invoke<OwnEngineOutcome | null>("own_engine_take_result"),
      openWslConfig: () => invoke<void>("own_engine_open_wslconfig"),
    },
    cliContext: {
      status: () => invoke<CliContextStatus>("cli_context_status"),
      set: (enabled) => invoke<void>("cli_context_set", { enabled }),
      use: () => invoke<void>("cli_context_use"),
      answered: () => invoke<void>("cli_context_answered"),
      download: () => invoke<void>("cli_download"),
    },
    dockerPrefix: () => prefix,
    dockerInWsl: () => inWsl,
    canOpenSeparateWindow: false,
    pasteViaClipboardApi: false,
  };
}
