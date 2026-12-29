// Is what answers on Pierside's port really Pierside? After its backend stopped, another program can take the
// port, and the next request would bring it the session token. So the backend first shows that it knows the
// token and is published on this port (GET /standalone/proof, as ui/src/host/proof.ts). Pure: no `$`, so it is unit-tested.

/** Ask again when the last request is longer ago: the backend can have stopped in between. */
export const PROOF_AGE_MS = 5000

const hex = (b: Uint8Array) => Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('')

export function newNonce(): string {
  return hex(crypto.getRandomValues(new Uint8Array(24)))
}

const sha256 = async (...parts: Uint8Array[]) => {
  const all = new Uint8Array(parts.reduce((n, p) => n + p.length, 0))
  let at = 0
  for (const p of parts) {
    all.set(p, at)
    at += p.length
  }
  return new Uint8Array(await crypto.subtle.digest('SHA-256', all))
}

/**
 * HMAC-SHA256 of `<port>:<nonce>` under the session token, as the backend answers it. Built from digests (RFC 2104),
 * since a mod's `crypto.subtle` has only `digest`.
 */
export async function proofOf(token: string, port: number | string, nonce: string): Promise<string> {
  const enc = new TextEncoder()
  const secret = enc.encode(token)
  const key = new Uint8Array(64)
  key.set(secret.length > 64 ? await sha256(secret) : secret)
  const inner = await sha256(key.map((x) => x ^ 0x36), enc.encode(`pierside-proof:${port}:${nonce}`))
  return hex(await sha256(key.map((x) => x ^ 0x5c), inner))
}

/** `get` fetches a path from the backend without the token. false: something else, nothing, or a Pierside before 2.9.0. */
export async function proves(token: string, port: number, get: (path: string) => Promise<{ status: number; text: string }>): Promise<boolean> {
  try {
    const nonce = newNonce()
    const r = await get(`/standalone/proof?nonce=${nonce}`)
    return r.status === 200 && (JSON.parse(r.text) as { portProof?: unknown }).portProof === (await proofOf(token, port, nonce))
  } catch {
    return false
  }
}
