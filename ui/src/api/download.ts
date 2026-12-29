import { api, ApiError, fromDetail } from "./ddclient";
import { host } from "../host";
import { onPageEngine } from "./pageEngine";
import { getWsInfo, tcpHost } from "./ws";

/** Fetch a binary endpoint straight from the backend's TCP port (vm.service can't carry binary) and save it. */
export async function downloadFromBackend(url: string, filename: string): Promise<void> {
  const path = onPageEngine("GET", url, true); // the file of the engine the page shows; a backup can stop containers
  const info = await getWsInfo();
  const port = info.port;
  const token = (await host.token()) || info.token;
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(`http://${tcpHost()}:${port}${path}${sep}token=${encodeURIComponent(token)}`);
  if (!res.ok) {
    // The same error as any other request (with the backend's structured detail, e.g. needsConsent),
    // so the file browser can react to it (ask, then retry).
    let detail: unknown = undefined;
    try {
      detail = (await res.json()).detail;
    } catch {
      /* not json */
    }
    const err = detail !== undefined ? fromDetail(detail, res.status) : new ApiError(res.statusText || `HTTP ${res.status}`, res.status);
    err.message = `Download failed: ${err.message}`;
    throw err;
  }
  saveBlob(await res.blob(), filename);
}

/**
 * Start a download the host saves to disk while it streams (a volume backup of many GB, which a blob
 * would hold in memory): the address is loaded in a hidden frame and the backend answers with
 * `Content-Disposition: attachment`. `path` is a one-time link (`/downloads/<ticket>`), never one with
 * the session token, since the host keeps the address in its download list. A frame, not a link: an
 * error page then stays in the hidden frame instead of replacing Pierside's page.
 */
export async function streamDownload({ path, id }: { path: string; id: string }, onState: (s: DownloadState) => void): Promise<void> {
  const info = await getWsInfo();
  // One frame each: taking the frame away, or loading another address in it, ends a download that is still being prepared.
  const frame = document.createElement("iframe");
  frame.style.display = "none";
  frame.src = `http://${tcpHost()}:${info.port}${path}`;
  document.body.appendChild(frame);
  void follow(id, onState).finally(() => frame.remove());
}

export interface DownloadState {
  state: "waiting" | "preparing" | "started" | "done" | "failed";
  error: string | null;
}

/** Tells what the backend says about the download until it has ended (a frame can't tell the page). */
async function follow(id: string, onState: (s: DownloadState) => void): Promise<void> {
  for (;;) {
    let now: DownloadState | null = null;
    try {
      now = await api.get<DownloadState>(`/download-state/${id}`);
      onState(now);
    } catch (e) {
      if ((e as ApiError).status === 404) return; // the backend was started anew: the download has ended with it
    }
    if (now?.state === "done" || now?.state === "failed") return;
    await new Promise((r) => window.setTimeout(r, now?.state === "started" ? 3000 : 700));
  }
}

export function saveBlob(blob: Blob, filename: string) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
}

/**
 * Upload a file's raw bytes to a backend endpoint on the TCP port (vm.service can't carry binary).
 * XHR rather than fetch for upload progress. Sent as text/plain so the browser treats it as a simple
 * request (no CORS preflight); the backend reads the body as bytes regardless.
 */
export async function uploadToBackend(url: string, file: Blob, onProgress?: (sent: number, total: number) => void, signal?: AbortSignal): Promise<unknown> {
  const path = onPageEngine("POST", url);
  const info = await getWsInfo();
  const token = (await host.token()) || info.token;
  const sep = path.includes("?") ? "&" : "?";
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `http://${tcpHost()}:${info.port}${path}${sep}token=${encodeURIComponent(token)}`);
    xhr.setRequestHeader("Content-Type", "text/plain");
    xhr.upload.onprogress = (e) => onProgress?.(e.loaded, e.total);
    xhr.onload = () => {
      let body: unknown = xhr.responseText;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        /* not json */
      }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(body);
      if (body && typeof body === "object" && "detail" in body) return reject(fromDetail((body as { detail: unknown }).detail, xhr.status));
      reject(new ApiError(xhr.statusText || `Upload failed (${xhr.status})`, xhr.status));
    };
    xhr.onerror = () => reject(new Error("Upload failed: the backend isn't reachable"));
    xhr.onabort = () => reject(new DOMException("Upload cancelled", "AbortError"));
    if (signal?.aborted) return reject(new DOMException("Upload cancelled", "AbortError"));
    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(file);
  });
}
