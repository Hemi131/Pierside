/**
 * Edits that aren't saved yet, so that whatever would drop them asks first: leaving for another page
 * (hooks/useRoute.ts), switching the engine or anything else that loads the page anew, F5
 * (hooks/useUnsavedGuard.ts). Within its own page (another tab of the same container) an edit stays open.
 *
 * No imports, so tests can load it alone (dev/tests/test_unsaved.mjs).
 */

interface Edit {
  file: string;
  home: string;
}

const edits = new Set<Edit>();
let ask: ((files: string[]) => Promise<boolean>) | null = null;
let asking = false;
let dropped = false;

/** The page a route shows: the same container or volume, whichever of its tabs. */
const home = (route: string[]): string => JSON.stringify(route.slice(0, 2));

/** `file` has an unsaved edit on the page `route`, until the returned function is called. */
export function addEdit(file: string, route: string[]): () => void {
  const e = { file, home: home(route) };
  edits.add(e);
  return () => void edits.delete(e);
}

export const hasEdits = (): boolean => !dropped && edits.size > 0;

/** Whether going to `route` closes the page of an unsaved edit. */
export const wouldDrop = (route: string[]): boolean => hasEdits() && [...edits].some((e) => e.home !== home(route));

/** Who asks the user (null: nobody, everything may be left). */
export function setAsk(f: typeof ask): void {
  ask = f;
}

/** Whether the unsaved edits may be dropped: true without any, else the user's answer. While the question is
 *  open, a second one is a no. */
export async function mayLeave(): Promise<boolean> {
  if (!hasEdits() || !ask) return true;
  if (asking) return false;
  asking = true;
  try {
    return await ask([...edits].map((e) => e.file));
  } finally {
    asking = false;
  }
}

/** Right before the page is loaded anew (mayLeave() said yes): nothing asks again. */
export function dropEdits(): void {
  dropped = true;
}
