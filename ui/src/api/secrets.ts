/**
 * Which typed docker commands hold a secret, so the console doesn't keep them. No imports beyond the
 * argument splitter, so tests can load it alone (dev/tests/test_secrets.mjs).
 */
import { splitArgs } from "./cliArgs";

/** Options whose value can be a password or token when it has a NAME=value form. */
const SETS = /^(-e|--env|--build-arg|--password|--secret|--label|-l|--set|--opt|-o|--driver-opt|--config|--proxy.*)$/;
const WORDS = /pass(word|wd|phrase)?|secret|token|api[-_]?key|access[-_]?key|credential|private[-_]?key|auth/i;

/**
 * Whether a docker command (without the leading `docker`) must not be written to disk: a login with a
 * password, an environment variable or build argument with a value, an address with a password in it, or
 * anything named like a secret that is given a value. Rather one too many: it only stays out of the history.
 */
export function holdsSecret(text: string): boolean {
  const args = splitArgs(text);
  const login = args.includes("login");
  return args.some((a, i) => {
    const prev = args[i - 1] ?? "";
    if (/^--password=/.test(a) || prev === "--password") return true;
    if (login && (prev === "-p" || /^-p./.test(a))) return true;
    if (/:\/\/[^/\s@]*:[^/\s@]+@/.test(a)) return true;
    if (/^(--env|--build-arg)=[^=]+=./.test(a) || /^-[a-z]*e[^=\s]*=./i.test(a)) return true;
    if (SETS.test(prev) && /^[^=]+=./.test(a) && (/^(-e|--env|--build-arg)$/.test(prev) || WORDS.test(a))) return true;
    if (/^-[a-z]*e$/.test(prev) && !prev.startsWith("--") && /^[^=]+=./.test(a)) return true; // -ite NAME=value
    return /=./.test(a) && WORDS.test(a.split("=").slice(0, -1).join("=")); // API_TOKEN=x inside a command
  });
}
