/**
 * Is the backend at this page's address still ours? After it stopped, another program on the computer can
 * take its port, and the page's next request would bring it the session token. So once the connection
 * broke, the backend first has to show that it knows the token (GET /standalone/proof,
 * backend/app/routers/standalone.py). No imports: dev/tests/test_proof.mjs runs this file.
 */
const hex = (b: ArrayBuffer | Uint8Array) => Array.from(b instanceof Uint8Array ? b : new Uint8Array(b), (x) => x.toString(16).padStart(2, "0")).join("");

/** HMAC-SHA256 of the nonce under the session token, as the backend answers it. */
export async function proofOf(token: string, nonce: string): Promise<string> {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(token), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return hex(await crypto.subtle.sign("HMAC", key, enc.encode(`pierside-proof:${nonce}`)));
}

/** false: something else answers there, nothing does, or this webview can't check (no crypto.subtle). */
export async function backendProves(token: string, get: (url: string) => Promise<Response> = (u) => fetch(u, { redirect: "error", signal: AbortSignal.timeout(5000) })): Promise<boolean> {
  try {
    const nonce = hex(crypto.getRandomValues(new Uint8Array(24)));
    const res = await get(`/standalone/proof?nonce=${nonce}`);
    if (!res.ok) return false;
    const { proof } = (await res.json()) as { proof?: unknown };
    return proof === (await proofOf(token, nonce));
  } catch {
    return false;
  }
}
