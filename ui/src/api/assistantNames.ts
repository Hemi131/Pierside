/**
 * Under which name a connection is registered with an assistant. The name comes from the connection's, so two
 * connections can want the same one, and a renamed one another than it was registered under: what was
 * registered is remembered by the connection's id. No imports: dev/tests/test_assistant_names.mjs runs this file.
 */
export interface Conn {
  id: string;
  name: string;
}
export type Names = Record<string, string[]>; // connection id -> server names it was registered under

const base = (c: Conn) =>
  `pierside-${
    c.name
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .slice(0, 46) // mcpsetup takes 64 characters in all, its own "-new" and the id's piece included
      .replace(/^-+|-+$/g, "") || "containers"
  }`;
const withId = (c: Conn) => `${base(c)}-${c.id.replace(/[^A-Za-z0-9]/g, "").slice(0, 4)}`;

/** Whether another connection uses this name, or would. */
const taken = (name: string, c: Conn, all: Conn[], names: Names) => all.some((o) => o.id !== c.id && (names[o.id]?.includes(name) || base(o) === name));

export function nameFor(c: Conn, all: Conn[], names: Names): string {
  const own = base(c);
  if (names[c.id]?.includes(own) && !all.some((o) => o.id !== c.id && names[o.id]?.includes(own))) return own;
  return taken(own, c, all, names) ? withId(c) : own;
}

/** What to take out of the assistants with the connection: never a name another one uses. */
export function namesToRemove(c: Conn, all: Conn[], names: Names): string[] {
  const known = names[c.id];
  // Registered with a copied command, or before the names were remembered: by its name of today.
  if (!known?.length) return [nameFor(c, all, names)];
  return known.filter((n) => !all.some((o) => o.id !== c.id && names[o.id]?.includes(n)));
}
