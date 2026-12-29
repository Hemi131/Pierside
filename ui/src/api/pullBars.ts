/** How far a pull's bars are (no imports: dev/tests/test_pull_bars.mjs loads this file alone). */

export interface PullLayer {
  status: string;
  current: number;
  total: number;
}

export const layerDone = (l: PullLayer) => l.status === "Pull complete" || l.status === "Already exists";

/** One layer's bar in percent, null while its size isn't known. A finished layer is always full: one
 *  that was there already, or is very small, never reports a size. */
export function layerPercent(l: PullLayer): number | null {
  if (layerDone(l)) return 100;
  return l.total ? (Math.min(l.current, l.total) / l.total) * 100 : null;
}

/** The whole pull: bytes over the layers that report a size, and the bar's percent (null: not known yet). */
export function pullTotals(layers: PullLayer[]): { current: number; total: number; done: number; percent: number | null } {
  const total = layers.reduce((s, l) => s + (l.total || 0), 0);
  const current = layers.reduce((s, l) => s + (layerDone(l) ? l.total || 0 : Math.min(l.current || 0, l.total || 0)), 0);
  const done = layers.filter(layerDone).length;
  const percent = layers.length > 0 && done === layers.length ? 100 : total > 0 ? (current / total) * 100 : null;
  return { current, total, done, percent };
}
