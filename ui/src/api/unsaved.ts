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
let ask: ((files: string[], uploads: string[]) => Promise<boolean>) | null = null;
let asking = false;
let dropped = false;

/** Uploads that are running: a reload or an engine switch would cut them off. Going to another page doesn't. */
const uploads = new Set<{ file: string }>();

export function addUpload(file: string): () => void {
  const u = { file };
  uploads.add(u);
  changed();
  return () => void (uploads.delete(u) && changed());
}

let report: ((files: string[], uploads: string[]) => void) | null = null;
const names = (of: Set<{ file: string }>) => [...of].map((x) => x.file);
const changed = () => report?.(names(edits), names(uploads));

/** Who is told what is unsaved, now and whenever it changes (the app, which asks before it quits). */
export function setReport(f: typeof report): void {
  report = f;
  changed();
}

/** The page a route shows: the same container or volume, whichever of its tabs. */
const home = (route: string[]): string => JSON.stringify(route.slice(0, 2));

/** `file` has an unsaved edit on the page `route`, until the returned function is called. */
export function addEdit(file: string, route: string[]): () => void {
  const e = { file, home: home(route) };
  edits.add(e);
  changed();
  return () => void (edits.delete(e) && changed());
}

export const hasEdits = (): boolean => !dropped && edits.size > 0;

/** Edits or uploads: what loading the page anew would lose. */
export const hasWork = (): boolean => !dropped && edits.size + uploads.size > 0;

/** Whether going to `route` closes the page of an unsaved edit. */
export const wouldDrop = (route: string[]): boolean => hasEdits() && [...edits].some((e) => e.home !== home(route));

/** Who asks the user (null: nobody, everything may be left). */
export function setAsk(f: typeof ask): void {
  ask = f;
}

/** Work on the engine being left that a switch would end or delete, in any window (the backend's 409 `wouldLose`). */
export interface Losing {
  kind: "snapshot" | "delete" | "chmod";
  name: string; // the container, or the folder on the server
  files?: number | null; // of a snapshot shell; null: the engine didn't say
}

let askSwitch: ((losing: Losing[]) => Promise<boolean>) | null = null;

/** Who asks whether to switch all the same (null: nobody, then it doesn't switch). */
export function setAskSwitch(f: typeof askSwitch): void {
  askSwitch = f;
}

export const maySwitch = async (losing: Losing[]): Promise<boolean> => (askSwitch ? askSwitch(losing) : false);

export function losingText(l: Losing): string {
  if (l.kind === "delete") return `Deleting ${l.name} on the server would break off halfway.`;
  if (l.kind === "chmod") return `Changing the permissions in ${l.name} on the server would break off halfway.`;
  if (l.files == null) return `Snapshot shell of ${l.name}: changes not written to the container will be deleted. The engine doesn't answer, so there may be none.`;
  return `Snapshot shell of ${l.name}: ${l.files} change${l.files === 1 ? "" : "s"} not written to the container will be deleted.`;
}

/** Whether what the page still has to do may be dropped: true without any, else the user's answer. While the
 *  question is open, a second one is a no. `withinPage`: only another page is shown, so uploads go on. */
export async function mayLeave(withinPage = false): Promise<boolean> {
  if (!(withinPage ? hasEdits() : hasWork()) || !ask) return true;
  if (asking) return false;
  asking = true;
  try {
    return await ask(
      names(edits),
      withinPage ? [] : names(uploads),
    );
  } finally {
    asking = false;
  }
}

/** Right before the page is loaded anew (mayLeave() said yes): nothing asks again. */
export function dropEdits(): void {
  dropped = true;
}
