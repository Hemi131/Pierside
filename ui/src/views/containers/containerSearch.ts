/**
 * A search for the Containers list asked for from elsewhere (the notification center, when the container an
 * alert was about is gone): taken by the list when it opens, or at once when it is open already.
 */
let pending: string | null = null;
const listeners = new Set<(q: string) => void>();

export function requestContainerSearch(q: string): void {
  if (listeners.size) listeners.forEach((l) => l(q));
  else pending = q;
}

/** The search waiting for the list, if any (once). */
export function takeContainerSearch(): string | null {
  const q = pending;
  pending = null;
  return q;
}

export function onContainerSearch(l: (q: string) => void): () => void {
  listeners.add(l);
  return () => void listeners.delete(l);
}
