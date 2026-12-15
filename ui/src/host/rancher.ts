/**
 * Inside an extension host's ddClient: Rancher Desktop, or Docker Desktop (whose extension API Rancher
 * copies). Requests go through ddClient's vm.service, carrying the session token.
 *   - Rancher Desktop: vm.service is NOT private (Rancher publishes its proxy port on all interfaces),
 *     so the token is read over a local-only channel instead: Rancher's local docker CLI reads it from
 *     the backend container (see backend/app/security.py).
 *   - Docker Desktop: the page is a local file (origin file://). Docker Desktop hides extension
 *     containers from the Docker API unless the user shows them, so the token is read with
 *     extension.vm.cli.exec, which runs `cat` in this extension's own backend container. Its toasts
 *     are in-app, not system notifications, so it offers no `notify`.
 *
 * The only file that may use @docker/extension-api-client or window.ddClient
 * (dev/tests/test_host_imports.mjs checks).
 */
import { createDockerDesktopClient } from "@docker/extension-api-client";
import { ApiError, fromDetail } from "./errors";
import { registryLogins } from "./registryLogins";
import type { CliHandlers, CliRun, Host, Severity } from "./types";

type DD = ReturnType<typeof createDockerDesktopClient>;

/** Rancher injects window.ddClient via its preload; createDockerDesktopClient just returns it. */
export function detectRancher(): boolean {
  return typeof window !== "undefined" && !!(window as unknown as { ddClient?: DD }).ddClient;
}

function errorFromRejection(e: unknown): ApiError {
  // Rancher rejects with {statusCode, name, message} where message may be parsed JSON.
  if (e && typeof e === "object") {
    const r = e as { statusCode?: number; message?: unknown; name?: string };
    let m = r.message;
    // On rejection Rancher passes the raw body string (it only JSON-parses successful responses).
    if (typeof m === "string") {
      try {
        m = JSON.parse(m);
      } catch {
        /* plain text */
      }
    }
    if (m && typeof m === "object" && "detail" in m) return fromDetail((m as { detail: unknown }).detail, r.statusCode);
    return new ApiError((m ? String(m) : r.name) ?? "Request failed", r.statusCode);
  }
  return new ApiError(String(e));
}

/** Docker Desktop loads an extension's UI from files; Rancher from x-rd-extension:// (verified). */
const inDockerDesktop = () => typeof location !== "undefined" && location.protocol === "file:";

const BACKEND_LABEL = "com.pierside.backend=true";
const TOKEN_FILE = "/run/pierside-token";

export function rancherHost(): Host {
  const dd = createDockerDesktopClient();
  const dockerDesktop = inDockerDesktop();
  let tokenPromise: Promise<string> | null = null;

  async function readToken(): Promise<string> {
    if (dockerDesktop) {
      const res = await dd.extension.vm!.cli.exec("cat", [TOKEN_FILE]);
      const token = res.stdout.trim();
      if (!token) throw new ApiError("Couldn't read Pierside's session token");
      return token;
    }
    const ps = await dd.docker.cli.exec("ps", ["--filter", `label=${BACKEND_LABEL}`, "--format", "{{.ID}},{{.Image}}"]);
    const rows = ps.stdout.trim().split("\n").filter(Boolean).map((l) => l.trim().split(","));
    // Another Pierside install (e.g. a local build next to the published image) has its own backend
    // and token: pick the container running this extension's image.
    const own = dd.extension.image;
    const id = (rows.find(([, image]) => image === own) ?? rows[0])?.[0];
    if (!id) throw new ApiError("Pierside's backend container isn't running");
    const res = await dd.docker.cli.exec("exec", [id, "cat", TOKEN_FILE]);
    const token = res.stdout.trim();
    if (!token) throw new ApiError("Couldn't read Pierside's session token");
    return token;
  }

  /** `refresh` re-reads it (the backend generates a new one on restart). */
  function token(refresh = false): Promise<string> {
    if (refresh || !tokenPromise) {
      tokenPromise = readToken().catch((e) => {
        tokenPromise = null;
        throw e instanceof ApiError ? e : new ApiError(String((e as { stderr?: string })?.stderr || (e as Error)?.message || e));
      });
    }
    return tokenPromise;
  }

  async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
    for (const refresh of [false, true]) {
      const t = await token(refresh);
      const headers: Record<string, string> = { "X-Pierside-Token": t };
      let data: string | undefined;
      if (method === "POST" || body !== undefined) {
        headers["Content-Type"] = "application/json";
        data = JSON.stringify(body ?? {});
      }
      try {
        return (await dd.extension.vm!.service!.request({ method, url, headers, data })) as T;
      } catch (e) {
        const err = errorFromRejection(e);
        if (err.status === 403 && !refresh) continue; // token rotated (backend restarted): re-read once
        throw err;
      }
    }
    throw new ApiError("Request failed");
  }

  function dockerCli(args: string[], h: CliHandlers): CliRun {
    const [cmd, ...rest] = args;
    let closed = false;
    const close = (code: number) => {
      if (closed) return;
      closed = true;
      h.onClose(code);
    };
    const proc = dd.docker.cli.exec(cmd, rest, {
      ...(h.cwd ? { cwd: h.cwd } : {}),
      stream: {
        // Whole lines (Rancher splits and strips the line breaks).
        splitOutputLines: true,
        onOutput: (d: { stdout?: string; stderr?: string }) => {
          if (d.stdout !== undefined) h.onLine({ s: "stdout", m: d.stdout });
          if (d.stderr !== undefined) h.onLine({ s: "stderr", m: d.stderr });
        },
        onError: (e: unknown) => {
          const message = String((e as Error)?.message ?? e);
          if (h.onError) h.onError(message);
          else h.onLine({ s: "stderr", m: `Pierside: ${message}` });
          close(-1);
        },
        onClose: (code: number) => close(code ?? -1),
      },
    } as never) as unknown as { close: () => void };
    return { close: () => proc.close() };
  }

  async function runHostBinary(name: string, args: string[]): Promise<{ stdout: string; stderr: string }> {
    const host = dd.extension.host;
    if (!host) throw new Error("Pierside's host binaries aren't available");
    const r = await host.cli.exec(name, args);
    return { stdout: r.stdout, stderr: r.stderr };
  }
  const platform = (dd.host as { platform?: string }).platform ?? null;

  return {
    kind: dockerDesktop ? "docker-desktop" : "rancher",
    platform,
    request,
    token,
    diag(body) {
      // POST /diag needs no token, so this works before the token can be read.
      const req = { method: "POST", url: "/diag", headers: { "Content-Type": "application/json" }, data: JSON.stringify(body) };
      Promise.resolve(dd.extension.vm?.service?.request(req)).catch(() => {});
    },
    openExternal: (url) => dd.host.openExternal(url),
    // Rancher's main program shows these as system notifications (title fixed by Rancher). Docker
    // Desktop shows its toasts inside its window, and the page's own Notification is accepted but never
    // appears (verified): there is no way to the system's notifications, and the user is told so.
    notify: dockerDesktop
      ? async () => {
          throw new Error("Docker Desktop shows no system notifications for its extensions; Pierside's alerts still appear in its window.");
        }
      : async (severity: Severity, title: string, body: string) => dd.desktopUI.toast[severity](`${title}: ${body}`),
    async pickPaths({ folder, filters }) {
      const res = (await dd.desktopUI.dialog.showOpenDialog({
        properties: [folder ? "openDirectory" : "openFile"],
        ...(filters ? { filters } : {}),
      })) as { canceled: boolean; filePaths: string[] };
      return res.canceled ? null : res.filePaths;
    },
    runHostBinary,
    // The user's docker logins on this computer (the extension's engine uses the computer's docker CLI).
    registryCredentials: registryLogins(runHostBinary, platform),
    dockerCli,
    canOpenSeparateWindow: true,
    // Inside Rancher, Ctrl+V goes to the app's Edit menu and never reaches the page as a paste event.
    pasteViaClipboardApi: true,
  };
}
