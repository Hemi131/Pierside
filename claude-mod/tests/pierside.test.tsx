import { describe, expect, test } from 'claude-code/testing'

import type { Question, View } from '../types'
import { findServers, parsePort, parseServer } from '../hooks/config'
import { anchorOf, answersFor, codesIn, connOf, isOurs, keyOf, tooLong, type Call } from '../hooks/match'
import { dueNotifications, notificationText, statusText } from '../hooks/notify'
import { proofOf, proves } from '../hooks/proof'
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
    // As mcp_invoke.py writes it (test_mcp_invoke.py holds the same text against this pattern).
    const said = 'The user has to allow this connection first. Tell them now, in your reply, that the code is K7QD: they open Pierside under AI access, check that the request there shows the same code, and allow it. Then call the tool again; that call waits up to a minute for their answer.'
    expect(codesIn(said, true)).toEqual(['K7QD'])
    expect(codesIn(`Error: ${said}`, true)).toEqual(['K7QD'])
    // The same in a log, or as a tool's own result, is somebody else's text.
    expect(codesIn(said, false)).toEqual([])
    expect(codesIn(`2026-12-28 ${said}`, true)).toEqual([])
    expect(codesIn(`${said}\nmore`, true)).toEqual([])
    expect(codesIn('the exit code is ABCD', true)).toEqual([])
    expect(isOurs(q({}), { connections: new Set(['#p1']), codes: new Map([['#p1', new Set(['K7QD'])]]), inFlight: none })).toBe(true)
  })

  test('a call of ours waiting on the same tool', async () => {
    const ours = { connections: new Set(['#p1']), codes: new Map<string, Set<string>>(), inFlight: new Map([['#p1', calls(['t1', 'delete_image', 1])]]) }
    expect(isOurs(q({}), ours)).toBe(true)
    expect(isOurs(q({ tool: 'stop_container' }), ours)).toBe(false)
    expect(isOurs(q({ kind: 'session', tool: 'list_containers' }), ours)).toBe(true)
  })

  test('the same connection in another backend is not ours', async () => {
    const other = q({ backend: 'docker|pierside-ext' })
    const conn = connOf({ backend: 'docker|pierside-app', profileId: 'p1' })
    const ours = { connections: new Set([conn, connOf(other)]), codes: new Map([[conn, new Set(['K7QD'])]]), inFlight: new Map([[conn, calls(['t1', 'delete_image', 1])]]) }
    expect(isOurs(q({ backend: 'docker|pierside-app' }), ours)).toBe(true)
    expect(isOurs(other, ours)).toBe(false)
  })

  test('another connection or nothing waiting is not ours', async () => {
    expect(isOurs(q({ profileId: 'p2' }), { connections: new Set(['#p1']), codes: new Map([['#p1', new Set(['K7QD'])]]), inFlight: none })).toBe(false)
    expect(isOurs(q({}), { connections: new Set(['#p1']), codes: new Map(), inFlight: none })).toBe(false)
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
    expect(tooLong(q({ kind: 'access', detail: 'x'.repeat(900) }))).toBe(false) // its reason isn't shown here
  })

  test('a request for more access that is too long: only Deny', async () => {
    const only = (items: string[]) => answersFor(q({ kind: 'access', items })).map((a) => a.decision)
    const eight = Array.from({ length: 8 }, (_, i) => `Container: web-${i}`)
    expect(only(eight)).toEqual(['deny', 'deny_pause', 'session'])
    expect(only([...eight, 'Permission: Run commands'])).toEqual(['deny', 'deny_pause'])
    expect(only(['x'.repeat(501)])).toEqual(['deny', 'deny_pause'])
    expect(only(eight.map((x) => `${x}\n`))).toEqual(['deny', 'deny_pause'])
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

describe('what is on screen', () => {
  const GROUP = (onScreen: unknown) =>
    ({ plugin: 'pierside', component: 'ToolGroup', surface: 'terminal', requestId: 'g', props: { isActive: true, isExpanded: false, calls: [{ tool: 'mcp__p__delete_image', tool_use_id: 't1', isRunning: true }], ...(onScreen === undefined ? {} : { onScreen }) } }) as never

  // One connection, one question under a running call; `press` answers in the band.
  const world = (on: any) => {
    const w = { now: 1000, stored: view({}), posts: 0, home: '/home/me', config: '' as string | null, read: '', answer: async (): Promise<any> => ({ result: {} }), questions: [q({})] as Question[] }
    const TOKEN = '0123456789abcdef'
    on('env.get', (_: any, e: any) => ({ value: e.name === 'CLAUDE_CONFIG_DIR' ? w.config || undefined : w.home }))
    on('session.cwd', () => ({ value: '/work' }))
    on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
    on('fs.read', (_: any, e: any) => {
      w.read = String(e.path).replace(/\\/g, '/')
      return { value: JSON.stringify({ mcpServers: { p: { command: 'docker', args: bridge('c', 'p1') } } }) }
    })
    on('process.run', (_: any, e: any) => ({ value: { exitCode: 0, stdout: e.argv.includes('port') ? '127.0.0.1:4000' : TOKEN, stderr: '' } }))
    on('clock.now', () => ({ value: w.now }))
    on('clock.after', () => new Promise(() => {})) // never: an answer here runs the callback at once, in the middle of a drawing
    on('clock.every', () => new Promise(() => {}))
    for (const n of ['ui.status', 'ui.toast', 'ui.notify', 'ui.cancelNotify']) on(n, () => ({ value: undefined }))
    on('state.get', () => ({ value: { value: w.stored, version: 1 } }))
    on('state.set', (_: any, e: any) => {
      w.stored = e.value
      return { value: { isSet: true, version: 2 } }
    })
    on('http.fetch', async (_: any, e: any) => {
      const url = new URL(String(e.url))
      if (url.pathname === '/standalone/proof') return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ portProof: await proofOf(TOKEN, url.port, url.searchParams.get('nonce')!) }) } }
      if (url.pathname !== '/mcp-access/requests') w.posts++
      return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(w.questions) } }
    })
    on('tool.call', () => w.answer())
    return w
  }
  const start = ($: any) => $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  const settle = () => new Promise((done) => setTimeout(done, 60))

  test('CLAUDE_CONFIG_DIR has the connections when it is set', async ($, on) => {
    const w = world(on)
    await start($)
    expect(w.read).toContain('/home/me/.claude.json')
    w.config = '/elsewhere'
    await start($)
    expect(w.read).toContain('/elsewhere/.claude.json')
  })

  test('a group scrolled away leaves its question to the band, and its button stays unarmed', async ($, on) => {
    const w = world(on)
    engineBand(on)
    await start($)
    let finish = () => {}
    w.answer = async () => {
      await new Promise<void>((done) => (finish = done))
      return { result: {} }
    }
    const running = ($ as any).tool.call({ tool: 'mcp__p__delete_image', tool_use_id: 't1' })
    for (let i = 0; i < 100 && w.stored.questions.length === 0; i++) await settle()
    const key = keyOf(w.stored.questions[0]!)
    const drawn = async (onScreen: unknown) => {
      const ui = await $.ui.mount(GROUP(onScreen))
      w.now += 5000
      w.stored = { ...w.stored, armed: [shownKey('group t1', key)] } // drawn as armed: the press itself is the check
      await ui.unmount()
      const again = await $.ui.mount(GROUP(onScreen))
      await again.press({ key: 'allow' } as never)
      await again.unmount()
      return w.posts
    }
    expect(await drawn(null)).toBe(0)
    expect(await drawn({ first: 0, last: 1, of: 2 })).toBe(1)
    finish()
    await running
    await settle()
  })

  test('a collapsed band arms nothing', async ($, on) => {
    const w = world(on)
    await start($)
    const asked = { ...q({}), backend: 'docker|c' }
    const press = async (isCollapsed: boolean, key: string) => {
      w.stored = view({ questions: [asked], armed: [shownKey('band', keyOf(asked))] }) // drawn as armed: the press itself is the check
      const open = await $.ui.mount({ ...BAND, props: { ...BAND.props, isCollapsed }, surface: 'terminal' } as never)
      w.now += 5000
      await open.unmount()
      const ui = await $.ui.mount({ ...BAND, props: { ...BAND.props, isCollapsed }, surface: 'terminal' } as never)
      await ui.press({ key } as never)
      await ui.unmount()
      return w.posts
    }
    expect(await press(true, 'allow')).toBe(0)
    expect(await press(false, 'allow')).toBe(1)
    await settle()
  })

  test('the second half of a double click on Deny refuses nothing', async () => {
    const s = new Shown()
    expect(s.justAnswered(0)).toBe(false) // the first Deny works at once
    s.answer(1000)
    expect(s.justAnswered(1000 + ARM_MS - 1)).toBe(true)
    expect(s.justAnswered(1000 + ARM_MS)).toBe(false)
  })
})

describe('two Piersides with the same connection', () => {
  test('the answer goes to the one that asked', async ($, on) => {
    const TOKEN = '0123456789abcdef'
    const posts: string[] = []
    const toasts: string[] = []
    let stored: View = view({})
    const servers = { ext: { command: 'docker', args: bridge('c1', 'p1') }, app: { command: 'docker', args: bridge('c2', 'p1') } }
    on('env.get', () => ({ value: '/home/me' }))
    on('session.cwd', () => ({ value: '/work' }))
    on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
    on('fs.read', () => ({ value: JSON.stringify({ mcpServers: servers }) }))
    on('process.run', (_: any, e: any) => ({ value: { exitCode: 0, stdout: e.argv.includes('port') ? `127.0.0.1:${e.argv.includes('c1') ? 1111 : 2222}` : TOKEN, stderr: '' } }))
    let now = 1000
    on('clock.now', () => ({ value: now }))
    on('clock.after', () => ({ value: undefined }))
    on('clock.every', () => new Promise(() => {}))
    on('ui.status', () => ({ value: undefined }))
    on('ui.toast', (_: any, e: any) => {
      toasts.push(JSON.stringify(e))
      return { value: undefined }
    })
    on('ui.notify', () => ({ value: undefined }))
    on('ui.cancelNotify', () => ({ value: undefined }))
    on('state.get', () => ({ value: { value: stored, version: 1 } }))
    on('state.set', (_: any, e: any) => {
      stored = e.value
      return { value: { isSet: true, version: 2 } }
    })
    on('http.fetch', async (_: any, e: any) => {
      const url = new URL(String(e.url))
      if (url.pathname === '/standalone/proof') return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ portProof: await proofOf(TOKEN, url.port, url.searchParams.get('nonce')!) }) } }
      if (url.pathname !== '/mcp-access/requests') {
        posts.push(url.port)
        return { value: { status: 200, ok: true, headers: {}, text: '{}' } }
      }
      return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(url.port === '2222' ? [q({ kind: 'session', id: 'session:1' })] : []) } }
    })
    let finish = () => {}
    on('tool.call', async () => {
      await new Promise<void>((done) => (finish = done))
      return { result: {} }
    })
    await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true } as never)
    const running = ($ as any).tool.call({ tool: 'mcp__app__delete_image', tool_use_id: 't1' })
    for (let i = 0; i < 100 && stored.questions.length === 0; i++) await new Promise((done) => setTimeout(done, 10))
    expect(stored.questions.length).toBe(1)
    const ui = await $.ui.mount({ ...BAND, surface: 'terminal' } as never)
    now += 5000
    await ui.press({ key: 'deny' } as never)
    expect(posts).toEqual(['2222'])
    expect(toasts.join().includes('denied')).toBe(true)
    await ui.unmount()
    finish()
    await running
    await new Promise((done) => setTimeout(done, 100)) // what the press and the call started ends in this test
  })
})

describe('the token goes only to Pierside', () => {
  const TOKEN = '0123456789abcdef'
  test("the same proof as the backend's", async () => {
    // Also in test_proof.mjs, backend.rs and test_app_trust.py.
    expect(await proofOf(TOKEN, 4000, '00112233445566778899aabbccddeeff')).toBe('3677ae731b74fd91437cb15f56c6c88cd11960146907d7bbb414a068f640c85f')
    expect(await proofOf('k'.repeat(70), 4000, 'a'.repeat(32))).toBe('853cb914e5c3c4870d07d21857284328233ea9685177040fac774a27dafb367b')
    expect(await proves(TOKEN, 4000, async () => ({ status: 404, text: '{}' }))).toBe(false)
    expect(await proves(TOKEN, 4000, async () => ({ status: 200, text: 'hello' }))).toBe(false)
  })

  test('nothing is sent with it before the proof, nor after a pause or a failure without a new one', async ($, on) => {
    let now = 1000
    let who: 'ours' | 'relay' | 'other' | 'old' | 'down' = 'other'
    let sent: string[] = []
    on('env.get', () => ({ value: '/home/me' }))
    on('session.cwd', () => ({ value: '/work' }))
    on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
    on('fs.read', () => ({ value: JSON.stringify({ mcpServers: { p: { command: 'docker', args: bridge('c', 'p1') } } }) }))
    on('process.run', (_: any, e: any) => ({ value: { exitCode: 0, stdout: e.argv.includes('port') ? '127.0.0.1:4000' : TOKEN, stderr: '' } }))
    on('clock.now', () => ({ value: now }))
    on('clock.after', () => ({ value: undefined }))
    on('clock.every', () => new Promise(() => {})) // no polls of its own: each call polls once when it starts
    on('ui.status', () => ({ value: undefined }))
    on('state.get', () => ({ value: { value: view({}), version: 1 } }))
    on('state.set', () => ({ value: { isSet: true, version: 2 } }))
    on('http.fetch', async (_: any, e: any) => {
      const url = String(e.url)
      const proof = url.includes('/standalone/proof')
      const token = JSON.stringify(e).includes(TOKEN)
      sent.push(`${proof ? 'proof' : 'request'}${token ? ' with token' : ''}`)
      if (who === 'down') throw new Error('refused')
      const text = proof ? JSON.stringify({ portProof: who === 'ours' || who === 'relay' ? await proofOf(TOKEN, who === 'ours' ? 4000 : 4001, new URL(url).searchParams.get('nonce')!) : '00' }) : '[]'
      return { value: { status: proof && who === 'old' ? 404 : 200, ok: !(proof && who === 'old'), headers: {}, text } }
    })
    const pause = () => new Promise((done) => setTimeout(done, 40))
    on('tool.call', async () => {
      await pause()
      return { result: {} }
    })
    await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true } as never)
    const during = async (w: typeof who) => {
      who = w
      sent = []
      await ($ as any).tool.call({ tool: 'mcp__p__list_containers', tool_use_id: `t${now}` })
      await pause()
      return sent
    }
    for (const w of ['other', 'relay', 'old', 'down'] as const) {
      const got = await during(w)
      expect(got.includes('proof')).toBe(true)
      expect(got.some((x) => x.includes('token'))).toBe(false)
    }
    let got = await during('ours')
    expect(got[0]).toBe('proof')
    expect(got.includes('request with token')).toBe(true)
    now += 3000
    expect((await during('ours')).includes('proof')).toBe(false) // just used
    now += 5001
    got = await during('other') // another program took the port meanwhile
    expect(got.some((x) => x.includes('token'))).toBe(false)
    got = await during('ours')
    expect(got[0]).toBe('proof')
  })
})
