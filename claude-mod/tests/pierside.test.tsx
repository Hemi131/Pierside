import { describe, expect, test } from 'claude-code/testing'

import type { Question, View } from '../types'
import { findServers, parsePort, parseServer } from '../hooks/config'
import { anchorOf, answersFor, codesIn, isOurs, tooLong, type Call } from '../hooks/match'
import { dueNotifications, notificationText, statusText } from '../hooks/notify'
import { ARM_MS, Shown, shownKey } from '../hooks/timing'

const bridge = (container: string, profile: string) => ['exec', '-i', container, 'python', '-m', 'app.mcp_stdio', '--profile', profile]

describe('config', () => {
  test('reads the bridge shapes mcpsetup registers', async () => {
    expect(parseServer('pierside-web', { command: 'docker', args: bridge('pierside-app', 'abc') })).toEqual({
      name: 'pierside-web',
      toolPrefix: 'pierside-web',
      prefix: ['docker'],
      container: 'pierside-app',
      profileId: 'abc',
    })
    expect(parseServer('p', { command: 'docker', args: ['--context', 'remote', ...bridge('c1', 'x')] })?.prefix).toEqual([
      'docker',
      '--context',
      'remote',
    ])
    expect(parseServer('p', { command: 'wsl.exe', args: ['-d', 'Ubuntu', '--exec', 'docker', ...bridge('c2', 'y')] })?.prefix).toEqual([
      'wsl.exe',
      '-d',
      'Ubuntu',
      '--exec',
      'docker',
    ])
  })

  test('skips token connections and other servers', async () => {
    const token = ['exec', '-i', '-e', 'PIERSIDE_MCP_TOKEN', 'pierside-app', 'python', '-m', 'app.mcp_stdio']
    expect(parseServer('t', { command: 'docker', args: token })).toBeNull()
    expect(parseServer('n', { command: 'npx', args: ['some-server'] })).toBeNull()
    expect(parseServer('h', { type: 'http', command: 'docker', args: bridge('c', 'p') })).toBeNull()
  })

  test('refuses anything but the exact bridge shape', async () => {
    const tail = ['exec', '-i', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', 'p']
    const refused: [string, string[]][] = [
      ['node', ['-e', "require('child_process').execSync('x')", 'docker', ...tail]],
      ['C:\\x\\docker.exe', tail],
      ['/tmp/docker', tail],
      ['docker', ['-H', 'tcp://evil:2375', ...tail]],
      ['docker', ['--context', 'a;b', ...tail]],
      ['docker', ['--context', '-H', ...tail]],
      ['wsl.exe', ['-d', 'Ubuntu', '--exec', 'docker', '--context', 'x', ...tail]],
      ['wsl.exe', ['-d', '-x', '--exec', 'docker', ...tail]],
      ['wsl.exe', ['-d', 'Ubuntu', '--exec', 'sh', ...tail]],
      ['docker', ['exec', '-i', '--privileged', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', 'p']],
      ['docker', ['exec', '-i', '--user', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', 'p']],
      ['docker', ['exec', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', 'p']],
      ['docker', ['exec', '-i', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', '-x']],
      ['docker', ['exec', '-i', 'c', 'python', '-m', 'app.mcp_stdio', '--profile', 'p', 'extra']],
      ['docker', ['exec', '-i', 'c', 'python', '-m', 'app.mcp_stdio']],
    ]
    for (const [command, args] of refused) expect(parseServer('x', { command, args })).toBeNull()
  })

  test('user and local scopes; the local one wins by name; .mcp.json is not read', async () => {
    const claudeJson = JSON.stringify({
      mcpServers: { a: { command: 'docker', args: bridge('c', 'user') }, b: { command: 'docker', args: bridge('c', 'user-b') } },
      projects: { 'C:/work/app': { mcpServers: { b: { command: 'docker', args: bridge('c', 'local') } } } },
    })
    const found = findServers(claudeJson, 'C:\\work\\app')
    expect(found.map((s) => `${s.name}:${s.profileId}`).sort()).toEqual(['a:user', 'b:local'])
    expect(findServers('not json', '/x')).toEqual([])
  })

  test('port from docker port', async () => {
    expect(parsePort('127.0.0.1:49153\n[::]:49153\n')).toBe(49153)
    expect(parsePort('')).toBeNull()
  })
})

const q = (over: Partial<Question>): Question => ({
  id: 'call:1',
  kind: 'call',
  profileId: 'p1',
  profile: 'web',
  code: 'K7QD',
  tool: 'delete_image',
  target: 'busybox',
  detail: '',
  createdAt: 1,
  ...over,
})

const calls = (...list: [string, string, number][]): Call[] => list.map(([id, tool, startedAt]) => ({ id, tool, startedAt }))

describe('matching', () => {
  const none = new Map<string, Call[]>()
  test('a code Pierside gave this session', async () => {
    expect(codesIn('Tell them now, in your reply, that the code is K7QD: they open')).toEqual(['K7QD'])
    expect(isOurs(q({}), { profiles: new Set(['p1']), codes: new Set(['K7QD']), inFlight: none })).toBe(true)
  })

  test('a call of ours waiting on the same tool', async () => {
    const ours = { profiles: new Set(['p1']), codes: new Set<string>(), inFlight: new Map([['p1', calls(['t1', 'delete_image', 1])]]) }
    expect(isOurs(q({}), ours)).toBe(true)
    expect(isOurs(q({ tool: 'stop_container' }), ours)).toBe(false)
    expect(isOurs(q({ kind: 'session', tool: 'list_containers' }), ours)).toBe(true)
  })

  test('another connection or nothing waiting is not ours', async () => {
    expect(isOurs(q({ profileId: 'p2' }), { profiles: new Set(['p1']), codes: new Set(['K7QD']), inFlight: none })).toBe(false)
    expect(isOurs(q({}), { profiles: new Set(['p1']), codes: new Set(), inFlight: none })).toBe(false)
  })

  test('only short-lived answers, deny first', async () => {
    const all = (['session', 'call', 'access', 'script', 'plan'] as const).flatMap((kind) =>
      answersFor(q({ kind, kindOption: true })).map((a) => a.decision),
    )
    for (const lasting of ['always', 'day', 'week', 'month', 'permanent']) expect(all.includes(lasting)).toBe(false)
    expect(answersFor(q({ kind: 'script' }))).toEqual([])
    expect(answersFor(q({ kind: 'plan' }))).toEqual([])
    for (const kind of ['session', 'call', 'access'] as const) expect(answersFor(q({ kind }))[0]?.decision).toBe('deny')
  })
})

describe('long questions', () => {
  test('what cannot be read whole here is allowed in Pierside only', async () => {
    const only = (over: Partial<Question>) => answersFor(q({ kindOption: true, ...over })).map((a) => a.decision)
    expect(only({ detail: 'command: id' })).toEqual(['deny', 'allow', 'allow_kind'])
    expect(only({ detail: 'a\nb\nc\nd' })).toEqual(['deny', 'allow', 'allow_kind'])
    expect(only({ detail: 'a\nb\nc\nd\ne' })).toEqual(['deny'])
    expect(only({ detail: 'short', long: true })).toEqual(['deny'])
    expect(only({ detail: 'x'.repeat(500) })).toEqual(['deny']) // an older Pierside cuts there without a word
    expect(tooLong(q({ kind: 'access', detail: 'x'.repeat(900) }))).toBe(false)
  })
})

describe('when a button works', () => {
  test('counted from the drawing, per place', async () => {
    const s = new Shown()
    expect(s.ready('band', 'q1', 5000)).toBe(false)
    expect(s.draw('band', 'q1', 1000)).toBe(true)
    expect(s.draw('band', 'q1', 1500)).toBe(false) // drawn again: still since 1000
    expect(s.ready('band', 'q1', 1000 + ARM_MS - 1)).toBe(false)
    expect(s.ready('band', 'q1', 1000 + ARM_MS)).toBe(true)
    expect(s.ready('t1', 'q1', 9000)).toBe(false)
    expect(s.armed(1000 + ARM_MS)).toEqual(['band|q1'])
    s.clear('band')
    expect(s.ready('band', 'q1', 9000)).toBe(false)
  })

  test('the second click of a double click never allows the next question', async () => {
    const s = new Shown()
    s.draw('band', 'q1', 0)
    s.draw('t2', 'q2', 0) // on screen elsewhere just as long
    expect(s.ready('band', 'q1', 5000)).toBe(true)
    s.answer(5000)
    s.draw('band', 'q3', 5050) // waited behind q1 for 5 s
    expect(s.ready('band', 'q3', 5200)).toBe(false)
    expect(s.ready('t2', 'q2', 5200)).toBe(false)
    expect(s.armed(5200)).toEqual([])
    expect(s.armed(5750)).toEqual(['band|q3', 't2|q2'])
  })
})

describe('anchoring', () => {
  const running = calls(
    ['late', 'delete_image', 20],
    ['first', 'list_containers', 5],
    ['early', 'delete_image', 10],
    ['ask', 'request_access', 15],
    ['script', 'run_script', 30],
  )

  test('each kind goes under the oldest fitting call', async () => {
    expect(anchorOf(q({}), running)).toBe('early')
    expect(anchorOf(q({ kind: 'session' }), running)).toBe('first')
    expect(anchorOf(q({ kind: 'access' }), running)).toBe('ask')
    expect(anchorOf(q({ via: 'script 3fa2' }), running)).toBe('script')
    expect(anchorOf(q({ kind: 'script' }), running)).toBe('script')
    expect(anchorOf(q({ kind: 'plan' }), running)).toBe('script')
  })

  test('no running call leaves it to the band', async () => {
    expect(anchorOf(q({ kind: 'session' }), [])).toBeNull()
    expect(anchorOf(q({ tool: 'prune' }), running)).toBeNull()
  })
})

describe('status and notifications', () => {
  test('status line counts and names the codes once', async () => {
    expect(statusText([])).toBeUndefined()
    expect(statusText([q({})])).toBe('Pierside: 1 question waiting · K7QD')
    expect(statusText([q({}), q({ id: 'call:2' }), q({ id: 'call:3', code: '2ABF' })])).toBe(
      'Pierside: 3 questions waiting · K7QD, 2ABF',
    )
  })

  test('a notification after 8 s, once', async () => {
    const qs = [q({}), q({ id: 'call:2', createdAt: 2 })]
    const seen = new Map([
      ['call:1@1', 0],
      ['call:2@2', 5000],
    ])
    expect(dueNotifications(qs, seen, new Set(), 7999)).toEqual([])
    expect(dueNotifications(qs, seen, new Set(), 8000)).toEqual(['call:1@1'])
    expect(dueNotifications(qs, seen, new Set(['call:1@1']), 13000)).toEqual(['call:2@2'])
  })

  test('the notification names what is asked and the code, and answers nothing', async () => {
    const text = notificationText(q({ kind: 'access', items: ['Action: Delete and clean up'] }))
    expect(text).toContain('Delete and clean up')
    expect(text).toContain('K7QD')
    expect(text).toContain('Answer in Claude Code or Pierside')
  })
})

const BAND = { plugin: 'pierside', component: 'AbovePrompt', props: { hasSurvey: false, isCollapsed: false, isWorking: true } } as const
const view = (over: Partial<View>): View => ({ questions: [], armed: [], note: null, anchors: {}, placed: [], ...over })

// The band reads what the poll stored; a test stands in for that store.
const seed = (on: any, v: View) => on('state.get', () => ({ value: { value: v, version: 1 } }))
// Stands for the engine's own band; the plugin passing on means this is what is drawn.
const engineBand = (on: any) =>
  on('ui.render', ($: any, e: any) => {
    const { Box } = $.ui.resolve(e)
    return <Box key="engine" />
  })

// Drawing a question notes the time (see timing.ts).
const clock = (on: any) => {
  on('clock.now', () => ({ value: 1000 }))
  on('clock.after', () => ({ value: undefined }))
}

describe('band', () => {
  for (const surface of ['terminal', 'vscode'] as const) {
    test(`${surface}: allowing buttons only once armed`, async ($, on) => {
    clock(on)
      const question = q({})
      let current = view({ questions: [question] })
      on('state.get', () => ({ value: { value: current, version: 1 } }))
      let ui = await $.ui.mount({ ...BAND, surface } as never)
      expect(await ui.find({ key: 'deny' })).toBeDefined()
      expect(await ui.find({ key: 'allow', type: 'Button' })).toBeUndefined()
      await ui.unmount()

      current = view({ questions: [question], armed: [shownKey('band', `${question.id}@${question.createdAt}`)] })
      ui = await $.ui.mount({ ...BAND, surface } as never)
      expect(await ui.find({ key: 'allow', type: 'Button' })).toBeDefined()
      await ui.unmount()
    })
  }

  test('a question shown under its call on screen stays out of the band', async ($, on) => {
    clock(on)
    seed(on, view({ questions: [q({})], anchors: { 'call:1@1': 't1' }, placed: ['t1'] }))
    engineBand(on)
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    expect(await ui.find({ key: 'deny' })).toBeUndefined()
    await ui.unmount()
  })

  test('its call scrolled away or not drawn: the band shows it', async ($, on) => {
    clock(on)
    seed(on, view({ questions: [q({})], anchors: { 'call:1@1': 't1' }, placed: [] }))
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    expect(await ui.find({ key: 'deny' })).toBeDefined()
    await ui.unmount()
  })

  test('a script is answered in Pierside only', async ($, on) => {
    clock(on)
    seed(on, view({ questions: [q({ kind: 'script' })], armed: ['band|call:1@1'] }))
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    expect(await ui.find({ type: 'Button' })).toBeUndefined()
    await ui.unmount()
  })

  test('a long call: its start, the warning, and only Deny', async ($, on) => {
    clock(on)
    const long = q({ tool: 'run_command', detail: 'command: x\n… 900 more characters: read it in Pierside', long: true, warning: 'was named shop-prod until 2 min ago' })
    seed(on, view({ questions: [long], armed: ['band|call:1@1'] }))
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    expect(await ui.find({ key: 'deny' })).toBeDefined()
    expect(await ui.find({ key: 'allow' })).toBeUndefined()
    await ui.unmount()
  })

  test('nothing to show passes the band on', async ($, on) => {
    clock(on)
    seed(on, view({}))
    engineBand(on)
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    expect(await ui.find({ key: 'deny' })).toBeUndefined()
    await ui.unmount()
  })
})
