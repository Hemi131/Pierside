/**
 * A plain browser:
 *   - the standalone window (served by the backend at http://127.0.0.1:<port>/app/): same-origin
 *     requests to the backend, carrying the session token redeemed from a one-time ticket;
 *   - the Vite dev server (`npm run dev`): requests to the backend's TCP port, with the session token.
 *     Docker picks that port; `make.ps1 dev` passes it in as VITE_PIERSIDE_BACKEND, and the token
 *     (read from the backend container) as VITE_PIERSIDE_TOKEN.
 * Neither can run anything on the user's computer.
 */
import { ApiError, fromDetail } from "./errors";
import { backendProves, stillThere } from "./proof";
import type { Host } from "./types";

export const DEV_BACKEND: string = import.meta.env.VITE_PIERSIDE_BACKEND || "http://127.0.0.1:47811";
// Dev server only: a production build never carries a token, even if the variable is set while building.
const DEV_TOKEN: string = (import.meta.env.DEV && import.meta.env.VITE_PIERSIDE_TOKEN) || "";

/** Running as the standalone window served by the backend. */
export const standalone = typeof window !== "undefined" && window.location.pathname.startsWith("/app");

// ---- standalone session token (per browser tab; never in the URL) ----
const TOKEN_KEY = "pierside:standaloneToken";
let memoryToken: string | null = null;

function storedToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}
export const sessionToken = () => memoryToken ?? storedToken();

/**
 * Standalone window start-up: exchange the one-time `?ticket=` from the URL for the session token,
 * keep it for this tab, and remove the ticket from the address bar. Returns whether a token exists.
 */
export async function initStandaloneSession(): Promise<boolean> {
  const url = new URL(window.location.href);
  const ticket = url.searchParams.get("ticket");
  if (ticket) {
    url.searchParams.delete("ticket");
    window.history.replaceState(null, "", url.pathname + url.search + (url.hash || "#/containers"));
    const res = await fetch("/standalone/redeem", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ticket }),
    });
    if (res.ok) {
      const { token } = (await res.json()) as { token: string };
      try {
        sessionStorage.setItem(TOKEN_KEY, token);
      } catch {
        /* storage unavailable: token lives only in memory */
      }
      memoryToken = token;
    }
  }
  return !!sessionToken();
}

const base = () => (standalone ? "" : DEV_BACKEND);
const currentToken = () => (standalone ? sessionToken() : DEV_TOKEN) ?? "";

/** The token guard's refusal (backend/app/security.py), not an endpoint's own 403 such as needsConsent. */
const sessionRefused = (status: number, data: unknown) =>
  status === 403 && !!data && typeof data === "object" && (data as { detail?: unknown }).detail === "Forbidden";

let onSessionLost: (() => void) | null = null;

// The connection broke: nothing is sent with the token until the backend at this address has shown that
// it is still ours (proof.ts). In the app a failed check finds the backend again (a new session).
let doubted = false;
let checking: Promise<boolean> | null = null;
async function trusted(): Promise<void> {
  if (!standalone || !doubted) return;
  // The app leaves the page when this fails, so there it is asked for a few seconds.
  const ask = () => backendProves(currentToken(), window.location.port || "80");
  checking ??= (onSessionLost ? stillThere(ask) : ask()).finally(() => (checking = null));
  // A plain browser that can't check (no crypto.subtle) goes on as it is; the app looks for itself.
  if ((await checking) || (!onSessionLost && !globalThis.crypto?.subtle)) {
    doubted = false;
    return;
  }
  onSessionLost?.();
  throw new ApiError(onSessionLost ? "Pierside's backend isn't answering. Reconnecting…" : "Pierside's backend isn't answering.");
}

async function request<T>(method: string, url: string, body?: unknown, again = false): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const token = currentToken();
  if (token) headers["X-Pierside-Token"] = token;
  await trusted();
  let res: Response;
  try {
    res = await fetch(base() + url, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    doubted = true;
    if (!standalone || !onSessionLost) throw e;
    // In Pierside's app: when the backend restarted (Docker gives it a new host port) or stopped, trusted()
    // tells the app, which finds it again. When it still answers, only this one connection broke.
    await trusted();
    if (method === "GET" && !again) return request<T>(method, url, body, true);
    throw new ApiError(method === "GET" ? "The connection to Pierside's backend broke off. Try again." : "The connection to Pierside's backend broke off, so this may or may not have been done. Look before you try again.");
  }
  const text = await res.text();
  let data: unknown = text;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    /* plain text */
  }
  if (!res.ok) {
    if (standalone && sessionRefused(res.status, data)) {
      if (onSessionLost) {
        onSessionLost();
        throw new ApiError("Pierside was restarted. Reconnecting…", 403);
      }
      throw new ApiError("This window's session has expired (Pierside was restarted). Open it again from Pierside in Rancher Desktop.", 403);
    }
    if (data && typeof data === "object" && "detail" in data) throw fromDetail((data as { detail: unknown }).detail, res.status);
    throw new ApiError(text || res.statusText, res.status);
  }
  return data as T;
}

/** `sessionLost`: what to do when the backend no longer knows the session (it restarted). */
export function browserHost(sessionLost?: () => void): Host {
  onSessionLost = sessionLost ?? null;
  return {
    kind: "browser",
    platform: null,
    request,
    async token() {
      await trusted();
      return currentToken();
    },
    connectionLost: () => void (doubted = true),
    diag(body) {
      fetch(base() + "/diag", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }).catch(() => {});
    },
    openExternal: (url) => void window.open(url, "_blank", "noopener"),
    canOpenSeparateWindow: false,
    asksBeforeClosing: true,
    pasteViaClipboardApi: false,
  };
}
