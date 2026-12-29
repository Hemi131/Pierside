// Pierside's AI access questions in Claude Code: under the Pierside call that waits for the answer,
// above the prompt when that call has returned or is out of view, a status line while any wait, and a
// system notification when one has waited a few seconds.
//
// Security rules (keep them):
// - Only a person's press answers. No `$.tool.register`, no slash command, no prompt hook, nothing the
//   model can trigger, sends an answer. The notification only brings the person back.
// - Only short-lived answers (see answersFor in match.ts). Lasting trust, "Add to connection", scripts
//   and change plans are answered in Pierside's own window.
// - The token goes only to a backend that has just proved it knows it (proof.ts): another program can be
//   on the port. That needs Pierside 2.9.0.
// - The backend's token stays in this module's memory: never in $.state, a log, a toast, a
//   notification or a result.

import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Question, View } from '../types'
import { findServers, parsePort, type PiersideServer } from './config'
import { anchorOf, answersFor, codesIn, connOf, isOurs, keyOf, tooLong, type Answer, type Call } from './match'
import { dueNotifications, headlineOf, notificationText, statusText } from './notify'
import { PROOF_AGE_MS, proves } from './proof'
import { ARM_MS, BAND, Shown, shownKey } from './timing'

const EMPTY: View = { questions: [], armed: [], note: null, anchors: {}, placed: [] }
const view = atom({ plugin: 'pierside', key: 'view' } as const, EMPTY)

const POLL_MS = 1000
/** Session and access questions stay open in Pierside for ten minutes after the call that asked returned. */
const LINGER_MS = 600_000
const RUN_TIMEOUT_MS = 10_000

/** `at`: when it last proved itself or answered. */
type Conn = { port: number; token: string; at: number }
type ResolveArg = Parameters<EngineInterface['ui']['resolve']>[0]

// Module state: a reload starts it over, which only means asking Pierside again.
let servers: PiersideServer[] = []
let notifications = true
const conns = new Map<string, Conn>()
/** Codes and running calls, both by connection (connOf). */
const codes = new Map<string, Set<string>>()
const inFlight = new Map<string, Call[]>()
/** When a question first came from Pierside (for the notification, not for the buttons: see `shown`). */
const seenAt = new Map<string, number>()
const shown = new Shown()
const answered = new Set<string>()
/** Question keys a system notification went out for. */
const notified = new Set<string>()
/** Calls whose row draws its question on screen right now (kept by the row hooks). */
const placedNow = new Set<string>()
let placedSync = false
let lastStatus: string | undefined
let lingerUntil = 0
let ticking = false

function backendKey(s: PiersideServer): string {
  return `${s.prefix.join(' ')}|${s.container}`
}

function connKey(s: PiersideServer): string {
  return connOf({ backend: backendKey(s), profileId: s.profileId })
}

async function loadServers($: EngineInterface): Promise<void> {
  const home = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME'))
  const cwd = await $.session.cwd()
  const readOr = async (path: string) => {
    try {
      return await $.fs.read(path)
    } catch {
      return null
    }
  }
  // Where Claude Code keeps it: CLAUDE_CONFIG_DIR, else the home folder.
  const dir = (await $.env.get('CLAUDE_CONFIG_DIR')) || home
  const claudeJson = dir ? await readOr(`${dir}/.claude.json`) : null
  servers = findServers(typeof claudeJson === 'string' ? claudeJson : null, cwd)
}

/** Whether the backend that has this token answers on the port; the token isn't sent. */
function isPierside($: EngineInterface, port: number, token: string): Promise<boolean> {
  return proves(token, port, (path) => $.http.fetch(`http://127.0.0.1:${port}${path}`, { timeoutMs: PROOF_AGE_MS, redirect: 'manual' }))
}

async function connect($: EngineInterface, s: PiersideServer): Promise<Conn | null> {
  const run = (args: string[]) => $.process.run([...s.prefix, ...args], { timeoutMs: RUN_TIMEOUT_MS })
  try {
    const port = await run(['port', s.container, '8080/tcp'])
    const p = port.exitCode === 0 ? parsePort(port.stdout) : null
    if (!p) return null
    const token = await run(['exec', s.container, 'cat', '/run/pierside-token'])
    const t = token.exitCode === 0 ? token.stdout.trim() : ''
    if (!t || !(await isPierside($, p, t))) return null
    return { port: p, token: t, at: await $.clock.now() }
  } catch {
    return null
  }
}

/** One request to a backend; a refused token is read again once (it changes when the backend restarts). */
async function call($: EngineInterface, s: PiersideServer, path: string, body?: unknown) {
  const key = backendKey(s)
  for (let attempt = 0; attempt < 2; attempt++) {
    let c = conns.get(key)
    if (c && (await $.clock.now()) - c.at > PROOF_AGE_MS && !(await isPierside($, c.port, c.token))) {
      conns.delete(key)
      c = undefined
    }
    if (!c) {
      const fresh = await connect($, s)
      if (!fresh) return null
      conns.set(key, fresh)
      c = fresh
    }
    try {
      const r = await $.http.fetch(`http://127.0.0.1:${c.port}${path}`, {
        method: body === undefined ? 'GET' : 'POST',
        headers: { 'X-Pierside-Token': c.token, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      })
      if (r.status === 403 && attempt === 0) {
        conns.delete(key)
        continue
      }
      c.at = await $.clock.now()
      return r
    } catch {
      conns.delete(key)
      if (attempt === 1) return null
    }
  }
  return null
}

function active(now: number): boolean {
  return [...inFlight.values()].some((l) => l.length > 0) || now < lingerUntil
}

function runningIds(): Set<string> {
  return new Set([...inFlight.values()].flat().map((c) => c.id))
}

/** Notifications for questions left waiting; taken back once a question is gone. */
async function notifyWaiting($: EngineInterface, questions: readonly Question[], now: number): Promise<void> {
  const live = new Set(questions.map(keyOf))
  for (const k of [...notified]) {
    if (!live.has(k)) {
      notified.delete(k)
      void $.ui.cancelNotify(k).catch(() => undefined)
    }
  }
  if (!notifications) return
  for (const k of dueNotifications(questions, seenAt, notified, now)) {
    const q = questions.find((x) => keyOf(x) === k)
    if (!q) continue
    notified.add(k)
    void $.ui.notify(notificationText(q), { title: 'Pierside', key: k }).catch(() => undefined)
  }
}

function setStatus($: EngineInterface, questions: readonly Question[]): void {
  const text = statusText(questions)
  if (text === lastStatus) return
  lastStatus = text
  $.ui.status(text)
}

async function tick($: EngineInterface): Promise<void> {
  if (ticking) return
  ticking = true
  try {
    const now = await $.clock.now()
    const current = await read($, view)
    if (!active(now)) {
      if (current.questions.length > 0 || current.note) await update($, view, () => EMPTY)
      setStatus($, [])
      await notifyWaiting($, [], now)
      return
    }
    const ours = { connections: new Set(servers.map(connKey)), codes, inFlight }
    const questions: Question[] = []
    let unreachable: string | null = null
    const done = new Set<string>()
    for (const s of servers) {
      const key = backendKey(s)
      if (done.has(key)) continue
      done.add(key)
      const r = await call($, s, '/mcp-access/requests')
      if (!r || !r.ok) {
        if ((inFlight.get(connKey(s)) ?? []).length > 0) unreachable = s.name
        continue
      }
      let list: unknown
      try {
        list = JSON.parse(r.text)
      } catch {
        continue
      }
      if (!Array.isArray(list)) continue
      for (const raw of list as Question[]) {
        const q: Question = { ...raw, backend: key }
        if (isOurs(q, ours) && !answered.has(keyOf(q)) && !questions.some((x) => keyOf(x) === keyOf(q))) questions.push(q)
      }
    }
    const anchors: Record<string, string | null> = {}
    for (const q of questions) {
      if (!seenAt.has(keyOf(q))) seenAt.set(keyOf(q), now)
      if (q.kind === 'session' || q.kind === 'access') lingerUntil = Math.max(lingerUntil, now + LINGER_MS)
      anchors[keyOf(q)] = anchorOf(q, inFlight.get(connOf(q)) ?? [])
    }
    const running = runningIds()
    for (const id of [...placedNow]) if (!running.has(id)) placedNow.delete(id)
    const armed = shown.armed(now)
    const note = questions.length === 0 && unreachable ? `Pierside (${unreachable}) can't be reached from here: answer in Pierside's window.` : null
    const next: View = { questions, armed, note, anchors, placed: [...placedNow].sort() }
    if (JSON.stringify(next) !== JSON.stringify(current)) await update($, view, () => next)
    setStatus($, questions)
    await notifyWaiting($, questions, now)
  } finally {
    ticking = false
  }
}

/** Rows report where their question is drawn while drawing; the view learns it right after. */
function markPlaced($: EngineInterface, id: string, isPlaced: boolean, v: View): void {
  if (isPlaced) placedNow.add(id)
  else placedNow.delete(id)
  if (v.placed.includes(id) === isPlaced || placedSync) return
  placedSync = true
  $.clock.after(0, () => void syncPlaced($))
}

async function syncPlaced($: EngineInterface): Promise<void> {
  placedSync = false
  const placed = [...placedNow].sort()
  await update($, view, (v) => (JSON.stringify(v.placed) === JSON.stringify(placed) ? v : { ...v, placed }))
}

/** `place` is drawing this question (null: none); its buttons work once it has been there a moment. */
async function markDrawn($: EngineInterface, place: string, q: Question | null): Promise<void> {
  if (!q) shown.clear(place)
  else if (shown.draw(place, keyOf(q), await $.clock.now())) $.clock.after(ARM_MS, () => void tick($).catch(() => undefined)) // the next poll draws them if this fails
}

async function answer($: EngineInterface, q: Question, a: Answer, place: string): Promise<void> {
  const k = keyOf(q)
  // The press itself is the check: an allowing answer needs the question to have been on screen, and no
  // answer a moment ago (the second half of a double click).
  const now = await $.clock.now()
  if (a.allows ? !shown.ready(place, k, now) : shown.justAnswered(now)) return
  shown.answer(now)
  const s = servers.find((x) => connKey(x) === connOf(q)) // the backend that asked, never another with the same connection
  if (!s) return
  const r = await call($, s, `/mcp-access/requests/${encodeURIComponent(q.id)}`, { decision: a.decision, createdAt: q.createdAt, answeredIn: 'Claude Code' })
  if (r?.ok) {
    answered.add(k)
    $.ui.toast(a.allows ? `Pierside: ${a.label.toLowerCase()} (${q.code})` : `Pierside: denied (${q.code})`)
  } else if (r?.status === 404) {
    answered.add(k)
    $.ui.toast('Pierside: that question was already answered or has expired')
  } else if (r?.status === 409) {
    $.ui.toast('Pierside: the question changed; read it again')
  } else {
    $.ui.toast("Pierside: the answer didn't go through; answer in Pierside's window")
  }
  await tick($)
}

/** The questions a row draws: those anchored to its call, oldest first. */
function questionsOf(v: View, id: string): Question[] {
  return v.questions.filter((q) => v.anchors[keyOf(q)] === id)
}

/** The server a full tool name (`mcp__<server>__<tool>`) belongs to, if it is one of ours. */
function serverOfTool(tool: string): PiersideServer | undefined {
  return servers.find((s) => tool.startsWith(`mcp__${s.toolPrefix}__`))
}

/**
 * One question: who asks, the code to compare, what is asked, and the answers this place may give.
 * `more` counts the other questions waiting at the same place (the call's id, or BAND).
 */
function questionBox($: EngineInterface, e: ResolveArg, q: Question, v: View, more: number, framed: boolean, place: string) {
  const { Box, Text, Button } = $.ui.resolve(e)
  const isArmed = v.armed.includes(shownKey(place, keyOf(q)))
  const answers = answersFor(q)
  const elsewhere =
    q.kind === 'session'
      ? 'To trust it for longer, answer in Pierside.'
      : q.kind === 'access' && !tooLong(q)
        ? 'To add it to the connection for good, answer in Pierside.'
        : q.kind === 'script' || q.kind === 'plan'
          ? "Review it and answer in Pierside's window."
          : tooLong(q)
            ? 'Too long to show here: read it and answer in Pierside.'
            : null
  const frame = framed ? { borderStyle: 'round', borderColor: 'permission', paddingX: 1 } : { paddingX: 1 }
  return (
    <Box key={`q-${keyOf(q)}`} flexDirection="column" {...frame}>
      <Box flexDirection="row" justifyContent="space-between">
        <Text>
          <Text color="permission" weight="bold">
            Pierside
          </Text>
          <Text dimColor> · {q.profile}</Text>
        </Text>
        <Text>
          <Text dimColor>code </Text>
          <Text weight="bold">{q.code}</Text>
        </Text>
      </Box>
      <Text wrap="wrap">{headlineOf(q)}</Text>
      {q.kind === 'call' && q.about ? (
        <Text dimColor wrap="wrap">
          {q.about}
        </Text>
      ) : null}
      {q.kind === 'call' && q.warning ? (
        <Text color="warning" wrap="wrap">
          This container {q.warning}. An assistant renamed it.
        </Text>
      ) : null}
      {q.kind === 'call' && q.detail ? <Text wrap="wrap">{q.detail}</Text> : null}
      {q.kind === 'access' ? (q.items ?? []).map((item, i) => <Text key={`item-${i}`} wrap="wrap">  • {item}</Text>) : null}
      <Box flexDirection="row" justifyContent="space-between">
        <Box flexDirection="row" gap={1}>
          {answers.map((a, i) =>
            !a.allows || isArmed ? (
              <Button
                key={a.decision}
                label={a.label}
                variant={a.allows ? 'primary' : 'secondary'}
                {...(i === 0 ? { autoFocus: true as const } : {})}
                onPress={() => answer($, q, a, place)}
              />
            ) : (
              <Text key={a.decision} dimColor>
                [ {a.label} ]
              </Text>
            ),
          )}
        </Box>
        <Text dimColor>
          {elsewhere ?? ''}
          {more > 0 ? `${elsewhere ? '  ' : ''}${more} more waiting` : ''}
        </Text>
      </Box>
    </Box>
  )
}

export const register: Register = (on, options) => {
  notifications = (options as { notifications?: unknown } | undefined)?.notifications !== false

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await loadServers($)
    $.clock.every(POLL_MS, () => void tick($))
    return started
  })

  on('tool.call', async ($, e, next) => {
    if (!e.tool.startsWith('mcp__')) return next(e)
    let s = serverOfTool(e.tool)
    if (!s) {
      await loadServers($) // a connection added while the session runs
      s = serverOfTool(e.tool)
    }
    if (!s) return next(e)
    const conn = connKey(s)
    const record: Call = { id: e.tool_use_id, tool: e.tool.slice(`mcp__${s.toolPrefix}__`.length), startedAt: await $.clock.now() }
    inFlight.set(conn, [...(inFlight.get(conn) ?? []), record])
    void tick($)
    try {
      const result = await next(e)
      if (typeof result.text === 'string') codes.set(conn, new Set([...(codes.get(conn) ?? []), ...codesIn(result.text, result.isError === true)]))
      return result
    } finally {
      inFlight.set(
        conn,
        (inFlight.get(conn) ?? []).filter((c) => c !== record),
      )
      placedNow.delete(record.id)
      void tick($)
    }
  })

  // Under the waiting call's row. The frame around the row and the question also asks the mobile app
  // for a card under the row.
  on('ui.render', { component: 'ToolUse' }, async ($, e, next) => {
    const p = e.props
    if (!p.isRunning || !serverOfTool(p.tool)) return next(e)
    const v = await read($, view)
    const mine = questionsOf(v, p.tool_use_id)
    markPlaced($, p.tool_use_id, mine.length > 0 && p.onScreen !== null, v)
    await markDrawn($, p.tool_use_id, p.onScreen !== null ? (mine[0] ?? null) : null)
    if (mine.length === 0) return next(e)
    const row = await next(e)
    const { Box } = $.ui.resolve(e)
    return (
      <Box flexDirection="column" borderStyle="round" borderColor="permission">
        {row}
        {questionBox($, e, mine[0]!, v, mine.length - 1, false, p.tool_use_id)}
      </Box>
    )
  })

  // A collapsed group folds a running call into one count line, so its own row isn't drawn: the
  // question goes under the group's line instead.
  on('ui.render', { component: 'ToolGroup' }, async ($, e, next) => {
    const p = e.props
    if (!p.isActive || p.isExpanded) return next(e)
    const ids = p.calls.filter((c) => c.isRunning && c.tool_use_id && serverOfTool(c.tool)).map((c) => c.tool_use_id!)
    if (ids.length === 0) return next(e)
    const v = await read($, view)
    const mine = ids.flatMap((id) => questionsOf(v, id))
    for (const id of ids) markPlaced($, id, questionsOf(v, id).length > 0 && p.onScreen !== null, v)
    await markDrawn($, `group ${ids[0]}`, p.onScreen !== null ? (mine[0] ?? null) : null)
    if (mine.length === 0) return next(e)
    const group = await next(e)
    const { Box } = $.ui.resolve(e)
    return (
      <Box flexDirection="column" borderStyle="round" borderColor="permission">
        {group}
        {questionBox($, e, mine[0]!, v, mine.length - 1, false, `group ${ids[0]}`)}
      </Box>
    )
  })

  // Above the prompt: what has no running call (a session question that outlived its call), and what
  // its row doesn't show on screen.
  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const v = await read($, view)
    const rest = v.questions.filter((q) => {
      const anchor = v.anchors[keyOf(q)]
      return !anchor || !v.placed.includes(anchor)
    })
    const q = rest[0]
    await markDrawn($, BAND, e.props.hasSurvey || e.props.isCollapsed ? null : (q ?? null)) // collapsed: nothing of it is on screen
    if (e.props.hasSurvey || (!q && !v.note)) return next(e)
    const { Box, Text } = $.ui.resolve(e)
    if (!q) {
      return (
        <Box>
          <Text dimColor>{v.note}</Text>
        </Box>
      )
    }
    // marginY keeps it apart from other mods' rows in the band (e.g. a usage row above or below).
    return (
      <Box flexDirection="column" marginY={1}>
        {questionBox($, e, q, v, rest.length - 1, true, BAND)}
      </Box>
    )
  })
}
