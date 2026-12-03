// Finds Pierside connections in Claude Code's own MCP configuration: every stdio server whose command
// is Pierside's bridge (`… docker exec -i <container> python -m app.mcp_stdio --profile <id>`, the shape
// host/mcpsetup registers). Pure: no `$`, so it is unit-tested.

export type PiersideServer = {
  /** The server's name in Claude Code; its tools are `mcp__<toolPrefix>__<tool>`. */
  name: string
  toolPrefix: string
  /** The docker command up to `exec`: `docker`, `docker --context X`, `wsl.exe -d D --exec docker`. */
  prefix: string[]
  container: string
  profileId: string
}

type McpEntry = { command?: unknown; args?: unknown; type?: unknown }

/** A docker context, WSL distro or container name (docker's own rule without `+`, as mcpsetup's validContext). */
const validName = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/

/** The tool-name spelling of a server name, as Claude Code builds `mcp__<server>__<tool>`. */
export function toolPrefix(name: string): string {
  return name.replace(/[^a-zA-Z0-9_-]/g, '_')
}

/**
 * Only the exact shape host/mcpsetup registers (its `pierside()`): `[wsl.exe -d <distro> --exec] docker
 * [--context <name>] exec -i [-e PIERSIDE_MCP_TOKEN=…] <container> python -m app.mcp_stdio --profile <id>`.
 * The prefix this add-on runs is built from the checked parts, never taken from the entry, so no other
 * program or docker option can come in through a configuration file.
 */
export function parseServer(name: string, entry: McpEntry): PiersideServer | null {
  if (typeof entry.command !== 'string') return null
  if (entry.type !== undefined && entry.type !== 'stdio') return null
  if (entry.args !== undefined && !Array.isArray(entry.args)) return null
  const args = (entry.args ?? []) as unknown[]
  if (!args.every((a): a is string => typeof a === 'string')) return null
  let cmd = [entry.command, ...(args as string[])]
  let prefix: string[]
  if (cmd[0] === 'wsl.exe') {
    // Docker Engine in a WSL distro: its own docker uses its own engine, so no context.
    if (cmd.length < 5 || cmd[1] !== '-d' || !validName.test(cmd[2]!) || cmd[3] !== '--exec' || cmd[4] !== 'docker') return null
    prefix = cmd.slice(0, 5)
    cmd = cmd.slice(4)
  } else if (cmd[0] === 'docker' && cmd[1] === '--context') {
    if (!validName.test(cmd[2] ?? '')) return null
    prefix = ['docker', '--context', cmd[2]!]
    cmd = ['docker', ...cmd.slice(3)]
  } else {
    prefix = ['docker']
  }
  if (cmd[0] !== 'docker' || cmd[1] !== 'exec' || cmd[2] !== '-i') return null
  const rest = cmd.slice(3)
  // A token connection is never asked anything, so it has nothing to show.
  if (rest[0] === '-e') return null
  if (rest.length !== 6 || rest[1] !== 'python' || rest[2] !== '-m' || rest[3] !== 'app.mcp_stdio' || rest[4] !== '--profile') return null
  const container = rest[0]!
  const profileId = rest[5]!
  if (!validName.test(container) || profileId === '' || profileId.startsWith('-')) return null
  return { name, toolPrefix: toolPrefix(name), prefix, container, profileId }
}

function serversOf(block: unknown): PiersideServer[] {
  if (!block || typeof block !== 'object') return []
  const out: PiersideServer[] = []
  for (const [name, entry] of Object.entries(block as Record<string, unknown>)) {
    if (entry && typeof entry === 'object') {
      const s = parseServer(name, entry as McpEntry)
      if (s) out.push(s)
    }
  }
  return out
}

function samePath(a: string, b: string): boolean {
  const norm = (p: string) => p.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
  return norm(a) === norm(b)
}

/**
 * The Pierside servers this session can use: user scope from ~/.claude.json and the current folder's
 * local scope from its `projects` entry (the two scopes mcpsetup writes); the local one wins by name,
 * as in Claude Code. A project's .mcp.json is never read: it comes with whatever folder is opened.
 */
export function findServers(claudeJson: string | null, cwd: string): PiersideServer[] {
  const byName = new Map<string, PiersideServer>()
  const add = (list: PiersideServer[]) => list.forEach((s) => byName.set(s.name, s))
  const parse = (text: string | null): any => {
    if (!text) return null
    try {
      return JSON.parse(text)
    } catch {
      return null
    }
  }
  const global = parse(claudeJson)
  add(serversOf(global?.mcpServers))
  const projects = global?.projects
  if (projects && typeof projects === 'object') {
    for (const [path, entry] of Object.entries(projects as Record<string, any>)) {
      if (samePath(path, cwd)) add(serversOf(entry?.mcpServers))
    }
  }
  return [...byName.values()]
}

/** The host port in `docker port <c> 8080/tcp`'s first line (`127.0.0.1:49153`, `[::]:49153`). */
export function parsePort(out: string): number | null {
  const line = out.split(/\r?\n/).find((l) => l.trim() !== '')
  const m = line?.trim().match(/:(\d+)$/)
  return m ? Number(m[1]) : null
}
