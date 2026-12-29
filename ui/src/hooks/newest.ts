/**
 * Which of several answers to show, and when to ask again. No imports, so tests can load it alone
 * (dev/tests/test_newest.mjs).
 */

/** Answers can come out of order: each one newer than the last one shown counts, also while a newer request
 *  is still under way (with constant events there always is one). */
export class Newest {
  private asked = 0;
  private shown = 0;
  private open = new Map<number, number>(); // not answered yet: when they were asked

  /** A new request: its number, for `take`. */
  ask(): number {
    this.open.set(++this.asked, Date.now());
    return this.asked;
  }

  /** Whether the answer to request `n` is to be shown. */
  take(n: number): boolean {
    if (n <= this.shown) return false;
    this.shown = n;
    return true;
  }

  /** Request `n` was answered, or failed. */
  done(n: number): void {
    this.open.delete(n);
  }

  /** Whether a poll may ask: not while a request is under way, or a slow engine gets more and more of them.
   *  One that hangs for longer than `maxMs` doesn't count. */
  mayPoll(maxMs = 60_000): boolean {
    return ![...this.open.values()].some((at) => Date.now() - at < maxMs);
  }

  /** Whether no newer request was made. */
  isLast(n: number): boolean {
    return n === this.asked;
  }

  /** None of the requests so far counts any more (another list is asked for now). */
  startOver(): void {
    this.shown = this.asked;
    this.open.clear();
  }
}

/** Runs `run` once `quietMs` pass without another call, but at the latest `maxMs` after the first one. */
export function settled(run: () => void, quietMs: number, maxMs: number): { call: () => void; stop: () => void } {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let first: number | null = null;
  return {
    call: () => {
      const now = Date.now();
      first ??= now;
      clearTimeout(timer);
      timer = setTimeout(() => {
        first = null;
        run();
      }, Math.max(0, Math.min(quietMs, first + maxMs - now)));
    },
    stop: () => clearTimeout(timer),
  };
}
