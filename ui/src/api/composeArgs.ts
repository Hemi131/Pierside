/**
 * The arguments of the `docker compose` commands Pierside runs for a project. Apart from ./cliArgs without
 * imports, so tests can load it alone (dev/tests/test_compose_args.mjs).
 */
import { quoteArg, resolveIn, splitArgs } from "./cliArgs";

export interface UpOptions {
  build?: boolean;
  pull?: boolean;
  forceRecreate?: boolean;
  removeOrphans?: boolean;
  noDeps?: boolean;
  services?: string[];
  profiles?: string[];
  /** The user's own env files, one per line: "" is none, undefined the ones the project was started with. */
  envFile?: string;
  extra?: string;
}
export interface DownOptions {
  volumes?: boolean;
  rmi?: boolean;
  removeOrphans?: boolean;
  extra?: string;
}

/** Where a project's files are. */
export interface ComposeLocation {
  configFiles: string[];
  workingDir: string;
  /** Given with `--env-file` when it was started (Compose doesn't record its default, the folder's .env). */
  envFiles: string[];
}

const REMOTE = /^([a-z][a-z0-9+.-]+:\/\/|git@|github\.com\/)/i;

/** Two spellings of one folder: separators, a trailing one, and the case of Windows paths. */
function sameDir(a: string, b: string): boolean {
  const norm = (d: string) => {
    const s = d.replace(/\\/g, "/").replace(/\/+$/, "");
    return /^([a-z]:|\/\/)/i.test(s) ? s.toLowerCase() : s;
  };
  return norm(a) === norm(b);
}

/** The env files a command gets: the user's own, else the recorded ones. */
export function envFilesOf(p: ComposeLocation, envFile: string | undefined): string[] {
  if (envFile === undefined) return p.envFiles;
  return envFile.split("\n").map((f) => f.trim()).filter(Boolean).map((f) => resolveIn(p.workingDir, f));
}

/** Global args selecting the project: its files, folder, name, profiles and env files. */
export function projectArgs(p: ComposeLocation & { name: string }, o: { profiles?: string[]; envFile?: string } = {}): string[] {
  const args = ["--ansi", "never"];
  for (const f of p.configFiles) args.push("-f", f);
  // Compose takes the first file's folder as the project's; relative paths in the files and .env depend on it.
  const first = p.configFiles[0] ?? "";
  if (first && p.workingDir && !REMOTE.test(first) && !sameDir(first.replace(/[^\\/]*$/, ""), p.workingDir)) args.push("--project-directory", p.workingDir);
  args.push("-p", p.name);
  for (const prof of o.profiles ?? []) args.push("--profile", prof);
  for (const f of envFilesOf(p, o.envFile)) args.push("--env-file", f);
  return args;
}

export function upArgs(p: ComposeLocation & { name: string }, o: UpOptions): string[] {
  const args = [...projectArgs(p, o), "up", "-d"];
  if (o.build) args.push("--build");
  if (o.pull) args.push("--pull", "always");
  if (o.forceRecreate) args.push("--force-recreate");
  if (o.removeOrphans) args.push("--remove-orphans");
  if (o.noDeps && o.services?.length) args.push("--no-deps");
  args.push(...splitArgs(o.extra ?? ""));
  args.push(...(o.services ?? []));
  return args;
}

/** The `--scale x=n` among the user's extra arguments, of these services or of all. */
function scalesOf(extra: string | undefined, services?: string[]): string[] {
  const words = splitArgs(extra ?? "");
  const all = words.flatMap((w, i) => (w.startsWith("--scale=") ? [w.slice(8)] : w === "--scale" && words[i + 1] ? [words[i + 1]] : []));
  return all.filter((s) => !services || services.includes(s.split("=")[0]));
}

/** What an update is about: a whole project, or one service with those that have to come along. */
export interface PullTarget {
  service?: string;
  /** In its network, process or IPC namespace. */
  followers?: string[];
  /** They link to it, or come after one that does. */
  linked?: string[];
}

/**
 * Pull & recreate. Of the options saved for Up it takes only what says which project this is (env files, profiles)
 * and the scale of what it updates, without which Compose deletes the other copies: `--remove-orphans`, `--build`
 * and the like are for an Up, and an update must not do more than its question says (`pullText`).
 *
 * One service with others in its network, process or IPC namespace takes two commands: Compose moves those along only
 * when they are named, and `up --pull always` would update their images, too. A pull that fails changes nothing.
 * Compose never sees that a link broke, so those that link to it are made again by force (Compose 5.7.0).
 */
export function pullSteps(p: ComposeLocation & { name: string }, saved: UpOptions, t: PullTarget = {}): string[][] {
  const up = (services: string[] | undefined, more: UpOptions) =>
    upArgs(p, { envFile: saved.envFile, profiles: saved.profiles, services, noDeps: !!services, extra: scalesOf(saved.extra, services).map((s) => `--scale ${quoteArg(s)}`).join(" "), ...more });
  if (!t.service) return [up(undefined, { pull: true })];
  const linked = (t.linked ?? []).filter((s) => s !== t.service);
  const followers = (t.followers ?? []).filter((s) => s !== t.service);
  if (!linked.length && !followers.length) return [up([t.service], { pull: true })];
  return [[...projectArgs(p, saved), "pull", t.service], up([t.service, ...followers], {}), ...(linked.length ? [up(linked, { forceRecreate: true })] : [])];
}

/** The same commands for the question, without the project's files. */
export function pullText(p: ComposeLocation & { name: string }, saved: UpOptions, t: PullTarget = {}): string {
  const skip = projectArgs(p, saved).length;
  return pullSteps(p, saved, t).map((a) => `docker compose ${a.slice(skip).map(quoteArg).join(" ")}`).join(", then ");
}

export function downArgs(p: ComposeLocation & { name: string }, o: DownOptions, up: UpOptions = {}): string[] {
  const args = [...projectArgs(p, up), "down"];
  if (o.volumes) args.push("--volumes");
  if (o.rmi) args.push("--rmi", "local");
  if (o.removeOrphans) args.push("--remove-orphans");
  args.push(...splitArgs(o.extra ?? ""));
  return args;
}
