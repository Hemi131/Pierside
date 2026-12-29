/**
 * Which typed docker commands hold a secret, so the console doesn't keep them. No imports beyond the
 * argument splitter, so tests can load it alone (dev/tests/test_secrets.mjs).
 */
import { splitArgs } from "./cliArgs";

/** Options whose value can be a password or token when it has a NAME=value form. */
const SETS = /^(-e|--env|--build-arg|--password|--secret|--label|-l|--set|--opt|-o|--driver-opt|--config|--proxy.*)$/;
const WORDS = /pass(word|wd|phrase)?|secret|token|api[-_]?key|access[-_]?key|credential|private[-_]?key|auth/i;

/** An option named like a secret, whose value is the next word (--token x, --api-key x, --requirepass x). */
const SECRET_OPTION = /^--?[\w-]*(pass(word|wd|phrase)?|secret|token|api[-_]?key|access[-_]?key|private[-_]?key)$/i;
/** Options that only name a secret, or a file with it, and docker's own flags without a value. */
const NOT_A_VALUE = /^--(secret|password-stdin|config|pid|[\w-]*-file)$/i;

/** Programs whose `-a` or `-p` is a password. */
const PROGRAM = /^(redis-cli|valkey-cli|mysql\w*|mariadb[\w-]*|mongosh?|mongodump|mongorestore|sshpass)$/;
const base = (a: string) => a.split(/[\\/]/).pop() ?? "";

/**
 * Whether a docker command (without the leading `docker`) must not be written to disk: a login with a
 * password, an environment variable or build argument with a value, an address with a password in it, or
 * anything named like a secret that is given a value. Rather one too many: it only stays out of the history.
 */
export function holdsSecret(text: string): boolean {
  const args = splitArgs(text);
  const login = args.includes("login");
  const program = args.findIndex((a) => PROGRAM.test(base(a)));
  return args.some((a, i) => {
    const prev = args[i - 1] ?? "";
    const tool = program >= 0 && i > program ? base(args[program]) : ""; // `run -p8080:80 mysql`: docker's own -p
    if (/^--password=/.test(a) || prev === "--password") return true;
    if (login && (prev === "-p" || /^-p./.test(a))) return true;
    if (/:\/\/[^/\s@]*:[^/\s@]+@/.test(a)) return true;
    if (/SWMTKN-|\b(bearer|basic)\s+\S/i.test(a) || (/^(bearer|basic)$/i.test(prev) && a)) return true;
    if (SECRET_OPTION.test(prev) && !NOT_A_VALUE.test(prev) && a && !a.startsWith("-")) return true;
    if (args[0] === "plugin" && (args[1] === "set" || args[1] === "install") && /^[^=-][^=]*=./.test(a)) return true;
    if (/^(redis|valkey)-cli$/.test(tool) && ((prev === "-a" && a) || /^-a./.test(a))) return true;
    if (/^(mysql|mariadb|sshpass)/.test(tool) && /^-p./.test(a)) return true;
    if (/^mongo/.test(tool) && ((prev === "-p" && a && !a.startsWith("-")) || /^-p./.test(a))) return true;
    // A whole command line in one word (sh -c "mysql -px").
    if (/\s/.test(a) && a !== text && holdsSecret(a)) return true;
    if (/^(--env|--build-arg)=[^=]+=./.test(a) || /^-[a-z]*e[^=\s]*=./i.test(a)) return true;
    if (SETS.test(prev) && /^[^=]+=./.test(a) && (/^(-e|--env|--build-arg)$/.test(prev) || WORDS.test(a))) return true;
    if (/^-[a-z]*e$/.test(prev) && !prev.startsWith("--") && /^[^=]+=./.test(a)) return true; // -ite NAME=value
    return /=./.test(a) && WORDS.test(a.split("=").slice(0, -1).join("=")); // API_TOKEN=x inside a command
  });
}
