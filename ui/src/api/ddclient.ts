/**
 * Requests to the backend, wherever the UI runs. The work is done by the host (ui/src/host/): Rancher's
 * ddClient inside Rancher Desktop, plain fetch in the separate window and on the dev server. Kept under
 * this name so the views' imports stay as they are.
 */
import { host } from "../host";
import { standalone as inBrowserStandalone } from "../host/browser";

export { ApiError, fromDetail } from "../host/errors";
export { DEV_BACKEND, initStandaloneSession, sessionToken } from "../host/browser";

/** The page is the backend's own /app/ (the separate window, or Pierside's app), not an extension's tab. */
export const standalone = (host.kind === "browser" || host.kind === "app") && inBrowserStandalone;

export const api = {
  get<T>(url: string): Promise<T> {
    return host.request<T>("GET", url);
  },
  post<T>(url: string, body?: unknown): Promise<T> {
    return host.request<T>("POST", url, body);
  },
  put<T>(url: string, body: unknown): Promise<T> {
    return host.request<T>("PUT", url, body);
  },
  patch<T>(url: string, body: unknown): Promise<T> {
    return host.request<T>("PATCH", url, body);
  },
  del<T>(url: string): Promise<T> {
    return host.request<T>("DELETE", url);
  },
};

export function openExternal(url: string) {
  host.openExternal(url);
}
