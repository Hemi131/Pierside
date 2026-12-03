// The status line and the system notification for waiting questions. Pure: no `$`, so it is unit-tested.

import type { Question } from '../types'
import { keyOf } from './match'

/** A question still unanswered this long gets a system notification: the person is likely elsewhere. */
export const NOTIFY_AFTER_MS = 8000

/** The keys of questions shown at least `afterMs` and not notified yet, oldest first. */
export function dueNotifications(
  questions: readonly Question[],
  seenAt: ReadonlyMap<string, number>,
  notified: ReadonlySet<string>,
  now: number,
  afterMs = NOTIFY_AFTER_MS,
): string[] {
  return questions
    .map(keyOf)
    .filter((k) => !notified.has(k) && now - (seenAt.get(k) ?? now) >= afterMs)
    .sort((a, b) => (seenAt.get(a) ?? 0) - (seenAt.get(b) ?? 0))
}

/** The line under the prompt while questions wait; undefined clears it. */
export function statusText(questions: readonly Question[]): string | undefined {
  if (questions.length === 0) return undefined
  const codes = [...new Set(questions.map((q) => q.code))].join(', ')
  const n = questions.length
  return `Pierside: ${n} question${n === 1 ? '' : 's'} waiting · ${codes}`
}

/** What a question asks, in one line: the box's headline and the notification's text. */
export function headlineOf(q: Question): string {
  const what = q.target ? `${q.tool} ${q.target}` : q.tool
  switch (q.kind) {
    case 'session':
      return `A Claude session wants to use this connection (first call: ${what})`
    case 'call':
      return `Claude wants to: ${what}${q.via ? ` (from ${q.via})` : ''}`
    case 'access':
      return 'Claude asks for more access. Decide by this list, not by its reason:'
    case 'plan':
      return `A script wants to make changes (${q.via ?? 'script'})`
    default:
      return 'Claude wants to run a script'
  }
}

/** The notification's body: what is asked and the code to compare, nothing that answers. */
export function notificationText(q: Question): string {
  const head = q.kind === 'access' ? `Claude asks for more access: ${(q.items ?? []).join('; ')}` : headlineOf(q)
  return `${head} (${q.profile}, code ${q.code}). Answer in Claude Code or Pierside.`
}
