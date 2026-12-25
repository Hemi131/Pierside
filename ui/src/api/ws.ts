import { api, sessionToken, standalone } from "./ddclient";
import { host } from "../host";
import { pageEngineParam } from "./pageEngine";

interface WsInfo {
  port: number;
  token: string;
}

// Docker gives the backend a new host port when its container restarts, so the answer is only
// reused briefly: a socket that reconnects after a backend restart asks again and finds the new port.
const INFO_TTL_MS = 10_000;
let info: { at: number; promise: Promise<WsInfo> } | null = null;

export function getWsInfo(): Promise<WsInfo> {
  // Standalone window: same backend it was served from; token redeemed at start-up.
  if (standalone) {
    const token = sessionToken();
    if (token) return Promise.resolve({ port: Number(window.location.port) || 80, token });
  }
  if (!info || Date.now() - info.at > INFO_TTL_MS) {
    const promise = api.get<WsInfo>("/ws-info").catch((e) => {
      if (info?.promise === promise) info = null; // retry next time
      throw e;
    });
    info = { at: Date.now(), promise };
  }
  return info.promise;
}

/** Where the backend's TCP port is: 127.0.0.1, never localhost, which a browser tries at [::1] first, where
 *  the port isn't published and another program could take the token. */
export const tcpHost = () => (standalone ? window.location.hostname : "127.0.0.1");

/** Sockets that change something or open a shell: refused when another engine is active (pageEngine.ts). */
const BOUND = /^\/ws\/(exec\/|image-shell|host-shell|images\/pull|containers\/(update|edit))/;

/** Build an authenticated ws:// URL for a backend WebSocket path. */
export async function wsUrl(path: string, params: Record<string, string> = {}): Promise<string> {
  const ws = await getWsInfo();
  const port = ws.port;
  // The host's live token (inside Rancher it's re-read when the backend restarts); else /ws-info's.
  const token = (await host.token()) || ws.token;
  const qs = new URLSearchParams({ ...params, ...(BOUND.test(path) ? pageEngineParam() : {}), token });
  return `ws://${tcpHost()}:${port}${path}?${qs}`;
}
