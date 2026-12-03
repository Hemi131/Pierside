/** One of Pierside's pending questions, as GET /mcp-access/requests returns it (the fields the band uses). */
export type Question = {
  id: string
  kind: 'session' | 'call' | 'access' | 'script' | 'plan'
  profileId: string
  profile: string
  code: string
  tool: string
  target: string
  detail: string
  items?: string[]
  via?: string | null
  kindOption?: boolean
  createdAt: number
}

/** What the band draws. */
export type View = {
  questions: Question[]
  /** Keys (`id@createdAt`) whose allowing buttons are pressable: shown for at least ARM_MS. */
  armed: string[]
  /** A quiet one-line note while a call waits and Pierside can't be reached. */
  note: string | null
  /** Per question key: the running call (`tool_use_id`) it belongs to, or null. */
  anchors: Record<string, string | null>
  /** Calls whose row draws its question on screen now; the band shows the rest. */
  placed: string[]
}

declare module 'claude-code' {
  interface PluginState {
    pierside: { view: View }
  }
}
