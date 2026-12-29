/**
 * Containers that depend on another one itself, not on its name, so a recreate has to take them along (backend
 * services/recreate.py `sharers`): the words for the questions, and what Compose has to do. No imports, so tests
 * can load it alone (dev/tests/test_sharers.mjs).
 */

/** A container that uses this one's network, PID or IPC namespace or links to it (`how`), or does so with one
 *  that does (`through`, its name); `why` = Pierside can't recreate it; `service` = the one of `project` that
 *  Compose would make again. */
export interface Sharer {
  name: string;
  running: boolean;
  how: string[];
  why: string | null;
  through: string | null;
  project: string | null;
  service: string | null;
}

/** In `how`: a `--link` on the default bridge. */
const LINK = "link";
const shares = (s: Sharer) => s.how.some((h) => h !== LINK);
const links = (s: Sharer) => s.how.includes(LINK);
const list = (xs: Sharer[]) => xs.map((s) => s.name).join(", ");
const kinds = (xs: Sharer[]) => [...new Set(xs.flatMap((s) => s.how))].filter((h) => h !== LINK).join(" and ");

/** What a recreate does to those, in a sentence or two. */
export function sharersText(sharers: Sharer[]): string {
  const can = sharers.filter((s) => !s.why);
  const direct = can.filter((s) => !s.through);
  const sharing = direct.filter(shares);
  const linking = direct.filter((s) => links(s) && !shares(s));
  const uses = [
    sharing.length ? `${list(sharing)} ${sharing.length === 1 ? "shares" : "share"} its ${kinds(sharing)}` : "",
    linking.length ? `${list(linking)} ${linking.length === 1 ? "links" : "link"} to it` : "",
    ...can.filter((s) => s.through).map((s) => (shares(s) ? `${s.name} shares that of ${s.through}` : `${s.name} links to ${s.through}`)),
  ].filter(Boolean);
  return [
    can.length ? `${uses.join(", ")}: ${can.length === 1 ? "it is" : "they are"} recreated too, from the image ${can.length === 1 ? "it runs" : "they run"} (an old container with changed files is kept, stopped).` : "",
    ...sharers
      .filter((s) => s.why)
      .map((s) =>
        shares(s)
          ? `${s.name} shares ${s.through ? `${s.through}'s` : "its"} ${kinds([s])} but can't be recreated: ${s.why}. It stops working until you make it again.`
          : `${s.name} links to ${s.through ?? "it"} but can't be recreated: ${s.why}. Its link stops working, and it can't be started again, until you make it again.`,
      ),
  ]
    .filter(Boolean)
    .join(" ");
}

/** What Pull & recreate of a Compose service does about them: `services`, which Compose makes again when they are
 *  named with it; `linked`, which it makes again only when told to; and the words for the question. A container
 *  Compose doesn't know as a service of this project stays behind. */
export function composeFollowers(sharers: Sharer[], project: string, service: string): { services: string[]; linked: string[]; text: string } {
  const ours = sharers.filter((s) => s.project === project && s.service);
  const others = sharers.filter((s) => !ours.includes(s));
  // A link, or behind one: each comes after the one it goes through.
  const behind = new Set<string>();
  for (const s of ours) if (links(s) || (s.through && behind.has(s.through))) behind.add(s.name);
  const all = [...new Set(ours.map((s) => s.service!))].filter((s) => s !== service);
  const linked = all.filter((x) => ours.some((s) => s.service === x && behind.has(s.name)));
  const services = all.filter((x) => !linked.includes(x));
  const stopped = [...new Set(ours.filter((s) => !s.running).map((s) => s.service!))];
  const names = (xs: string[]) => xs.join(", ");
  const sharing = all.filter((x) => ours.some((s) => s.service === x && shares(s)));
  const linking = all.filter((x) => !sharing.includes(x));
  const text = [
    sharing.length ? `${names(sharing)} ${sharing.length === 1 ? "uses" : "use"} its ${kinds(ours)} and ${sharing.length === 1 ? "is" : "are"} recreated too, without a newer image.` : "",
    linking.length ? `${names(linking)} ${linking.length === 1 ? "links to it and is" : "link to it and are"} recreated too, without a newer image.` : "",
    stopped.length ? `${names(stopped)} ${stopped.length === 1 ? "is" : "are"} stopped now, and Compose starts ${stopped.length === 1 ? "it" : "them"}.` : "",
    others.length ? `${names(others.map((s) => s.name))} ${others.length === 1 ? "uses it too but isn't a service" : "use it too but aren't services"} of this project: ${others.length === 1 ? "it stops" : "they stop"} working until you make ${others.length === 1 ? "it" : "them"} again.` : "",
  ].filter(Boolean);
  return { services, linked, text: text.length ? ` ${text.join(" ")}` : "" };
}
