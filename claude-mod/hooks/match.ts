// Which of Pierside's pending questions belong to this Claude Code session, and which answers the band
// may give. Pure: no `$`, so it is unit-tested.

import type { Question } from '../types'

/** One of this session's Pierside calls still running. */
export type Call = {
  /** Claude Code's `tool_use_id`: the transcript row the call draws as. */
  id: string
  /** The tool's name on Pierside (`delete_image`), without `mcp__<server>__`. */
  tool: string
  startedAt: number
}

/** What this session knows about its own Pierside calls. */
export type Ours = {
  /** This session's Pierside connections (connOf). */
  connections: ReadonlySet<string>
  /** Per connection: the session codes Pierside told this session (in a tool result). */
  codes: ReadonlyMap<string, ReadonlySet<string>>
  /** Per connection: this session's calls still running. */
  inFlight: ReadonlyMap<string, readonly Call[]>
}

/**
 * One connection of one backend. The profile's id alone isn't enough: settings moved from the Rancher
 * extension to the app keep it, and then two backends have the same one.
 */
export function connOf(x: { backend?: string | undefined; profileId: string }): string {
  return `${x.backend ?? ''}#${x.profileId}`
}

/**
 * The code in Pierside's "allow this connection first" answer (mcp_invoke.py, `_approved`). Only when that
 * is the whole answer and an error, as Pierside sends it: any other result can hold text from a container,
 * whose log could name another session's code and make that session's question look like this one's.
 */
export function codesIn(text: string, isError: boolean): string[] {
  const m = /^(?:Error: )?The user has to allow this connection first\. Tell them now, in your reply, that the code is ([A-Z2-7]{4}): they open [^\n]{1,200} allow it\. Then call the tool again; [^\n]{1,100}$/.exec(text.trim())
  return isError && m ? [m[1]!] : []
}

/**
 * A question is this session's when its connection is one of ours and either its code is one Pierside
 * gave this session, or this session has a call waiting on that connection right now (for an action,
 * the same tool, or any call of a script). Two sessions on one connection at once can both see a
 * question; the code is always shown, as in Pierside, so the person can tell.
 */
export function isOurs(q: Question, ours: Ours): boolean {
  const conn = connOf(q)
  if (!ours.connections.has(conn)) return false
  if (ours.codes.get(conn)?.has(q.code)) return true
  const running = (ours.inFlight.get(conn) ?? []).map((c) => c.tool)
  if (running.length === 0) return false
  if (q.kind !== 'call') return true
  return Boolean(q.via) || running.includes(q.tool) || running.includes('run_script')
}

/**
 * The running call a question belongs to (its `tool_use_id`), so it can be shown under that call's row;
 * null when none is running (a session or access question outlives the call that asked it).
 * The oldest fitting call: Pierside asks for the call that has waited longest.
 */
export function anchorOf(q: Question, calls: readonly Call[]): string | null {
  const oldest = (tool?: string) =>
    [...calls].filter((c) => tool === undefined || c.tool === tool).sort((a, b) => a.startedAt - b.startedAt)[0]?.id ?? null
  switch (q.kind) {
    case 'call':
      return q.via ? oldest('run_script') : oldest(q.tool)
    case 'session':
      return oldest()
    case 'access':
      return oldest('request_access')
    case 'script':
    case 'plan':
      return oldest('run_script')
    default:
      return null
  }
}

/** Lines and characters of a question's text the band still shows whole (an older Pierside cuts at 500). */
const MAX_LINES = 4
const CUT_CHARS = 500
/** Of a request for more access: its list, one line each. */
const MAX_ITEMS = 8

/** The text is too long to be read whole here, so it can't be allowed here either. */
export function tooLong(q: Question): boolean {
  if (q.kind === 'access') {
    const list = (q.items ?? []).join('\n')
    return list.length > CUT_CHARS || list.split('\n').length > MAX_ITEMS
  }
  return q.kind === 'call' && (Boolean(q.long) || q.detail.length >= CUT_CHARS || q.detail.split('\n').length > MAX_LINES)
}

export type Answer = { decision: string; label: string; allows: boolean }

/**
 * The answers the band offers. Only short-lived ones: lasting trust (day … always), "Add to
 * connection", scripts and change plans are answered in Pierside, and so is allowing a call or
 * a request for more access too long to be read here. Deny comes first.
 */
export function answersFor(q: Question): Answer[] {
  switch (q.kind) {
    case 'session':
      return [
        { decision: 'deny', label: 'Deny', allows: false },
        { decision: 'once', label: 'Allow this session', allows: true },
      ]
    case 'call':
      return [
        { decision: 'deny', label: 'Deny', allows: false },
        ...(tooLong(q) ? [] : [{ decision: 'allow', label: 'Allow', allows: true }]),
        ...(q.kindOption && !tooLong(q) ? [{ decision: 'allow_kind', label: 'Allow all of this kind', allows: true }] : []),
      ]
    case 'access':
      return [
        { decision: 'deny', label: 'Deny', allows: false },
        { decision: 'deny_pause', label: 'Deny, pause 2 min', allows: false },
        ...(tooLong(q) ? [] : [{ decision: 'session', label: 'Allow this session', allows: true }]),
      ]
    default:
      return []
  }
}

/** The key an answer is tied to: an `access` question can be replaced under the same id. */
export function keyOf(q: Question): string {
  return `${q.id}@${q.createdAt}`
}
