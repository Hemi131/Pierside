/**
 * Whether a docker command waits for the keyboard, which the Docker console doesn't have. Only docker's own
 * options count, those before the container's or image's name: in `exec web ls -lt` the -t is ls's.
 * No imports, so tests can load it alone (dev/tests/test_needs_input.mjs).
 */

// Options without a value of `run` and `exec`; all others take one (`--name x`, `-e A=b`).
const BARE = new Set(
  "detach disable-content-trust help init interactive no-healthcheck oom-kill-disable privileged publish-all quiet read-only rm sig-proxy tty use-api-socket".split(" "),
);
const BARE_SHORT = "ditPq";
// docker's own, before the command, with a value.
const GLOBAL_VALUE = new Set(["--context", "-c", "--host", "-H", "--config", "--log-level", "-l", "--tlscacert", "--tlscert", "--tlskey"]);

const INPUT = "This command needs keyboard input, which the console can't provide. Leave out -i/-t, or use the container's Exec tab for a shell.";

/** The options docker reads: names without dashes, a cluster such as -it as its letters. `mixed` (start): also those after the name. */
function options(args: string[], mixed: boolean): Set<string> {
  const found = new Set<string>();
  const bare = (x: string) => (mixed && (x === "a" || x === "attach")) || (x.length === 1 ? BARE_SHORT.includes(x) : BARE.has(x)); // start's -a has none
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === "--") break;
    if (!a.startsWith("-") || a === "-") {
      if (mixed) continue;
      break;
    }
    let takesNext = false;
    if (a.startsWith("--")) {
      const [name, value] = [a.slice(2).split("=")[0], a.includes("=") ? a.slice(a.indexOf("=") + 1) : null];
      if (value !== "false") found.add(name);
      takesNext = value === null && !bare(name);
    } else {
      for (let k = 1; k < a.length; k++) {
        if (a[k + 1] === "=") {
          if (a.slice(k + 2) !== "false") found.add(a[k]);
          break;
        }
        found.add(a[k]);
        if (!bare(a[k])) {
          takesNext = k === a.length - 1; // else the rest is its value: -p80:80
          break;
        }
      }
    }
    // An option this list doesn't know may take no value: then the next one is an option of its own.
    if (takesNext && !args[i + 1]?.startsWith("-")) i++;
  }
  return found;
}

/** Why a command can't run in the console, or null. */
export function needsInput(all: string[]): string | null {
  let at = 0;
  while (all[at]?.startsWith("-")) at += GLOBAL_VALUE.has(all[at]) ? 2 : 1;
  let [cmd, ...rest] = all.slice(at);
  if (cmd === "container") [cmd, ...rest] = rest;
  if (cmd === "attach") return INPUT;
  if (cmd === "run" || cmd === "exec" || cmd === "start") {
    const o = options(rest, cmd === "start");
    const detached = cmd !== "start" && (o.has("d") || o.has("detach"));
    if (!detached && ["i", "interactive", ...(cmd === "start" ? [] : ["t", "tty"])].some((x) => o.has(x))) return INPUT;
  }
  if (cmd === "login" && !rest.includes("--password-stdin") && !rest.some((a) => a.startsWith("-p") || a.startsWith("--password"))) {
    return "docker login asks for a password interactively, which the console can't do. Run it in a terminal.";
  }
  return null;
}
