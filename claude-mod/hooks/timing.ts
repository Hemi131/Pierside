// When an allowing button may be pressed. Pure: the time comes in, so it is unit-tested.

/** An allowing button works only after its question has been on screen this long, and this long after an answer. */
export const ARM_MS = 700

/** The place above the prompt; the others are the calls (`tool_use_id`) whose row draws a question. */
export const BAND = 'band'

/** A question at one place, as `View.armed` lists it. */
export function shownKey(place: string, question: string): string {
  return `${place}|${question}`
}

/**
 * Which question each place draws, and since when. The time counts from the drawing, not from when
 * Pierside was asked: a second question waits unseen behind the first ("1 more waiting"), and a double
 * click on the first would otherwise allow it the moment it appears.
 */
export class Shown {
  private readonly at = new Map<string, { question: string; since: number }>()
  private answeredAt = -Infinity

  /** `place` draws `question` now; true when it didn't before. */
  draw(place: string, question: string, now: number): boolean {
    if (this.at.get(place)?.question === question) return false
    this.at.set(place, { question, since: now })
    return true
  }

  /** `place` draws no question any more. */
  clear(place: string): void {
    this.at.delete(place)
  }

  /** Any button was pressed: the next allowing press has to wait again. */
  answer(now: number): void {
    this.answeredAt = now
  }

  /** An answer was given a moment ago: this press may be the second half of a double click. */
  justAnswered(now: number): boolean {
    return now - this.answeredAt < ARM_MS
  }

  /** Whether an allowing press at `place` counts now. */
  ready(place: string, question: string, now: number): boolean {
    const d = this.at.get(place)
    return d?.question === question && now - d.since >= ARM_MS && now - this.answeredAt >= ARM_MS
  }

  /** Everything `ready` now, for drawing the buttons. */
  armed(now: number): string[] {
    return [...this.at].filter(([place, d]) => this.ready(place, d.question, now)).map(([place, d]) => shownKey(place, d.question)).sort()
  }
}
