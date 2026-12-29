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
  /** Pierside has more to show than `detail` holds (absent before Pierside 2.8). */
  long?: boolean
  /** The container the call names: id, image, age; and a name an assistant changed lately. */
  about?: string
  warning?: string
  items?: string[]
  via?: string | null
  kindOption?: boolean
  createdAt: number
  /** Set here, not by Pierside: the backend it came from (register.tsx, backendKey). */
  backend?: string
}

/** What the band draws. */
export type View = {
  questions: Question[]
  /** `<place>|<id@createdAt>` whose allowing buttons are pressable: drawn there for at least ARM_MS (timing.ts). */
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
