/**
 * Docker command lines from the user's options: splitting free-text arguments, paths relative to a folder,
 * and quoting for display. No imports, so tests can load it alone (dev/tests/test_cli_args.mjs).
 */

/**
 * Split a free-text argument string as a shell would: quotes also inside a word (--label="a b"), nothing
 * special in 'single' ones, \\ \" \$ \` in "double" ones, "" is an empty argument. Two differences, for
 * what people type here: outside quotes a backslash stays (C:\dir), except before a quote or at the end
 * of a line (the command goes on), and a quote that is never closed is an ordinary character.
 * splitArgs(args.map(quoteArg).join(" ")) gives args again.
 */
export function splitArgs(text: string): string[] {
  const out: string[] = [];
  let word: string | null = null;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    const next = text[i + 1];
    if (c === "\\" && (next === "\n" || (next === "\r" && text[i + 2] === "\n"))) {
      i += next === "\n" ? 1 : 2;
      if (word !== null) out.push(word);
      word = null;
    } else if (/\s/.test(c)) {
      if (word !== null) out.push(word);
      word = null;
    } else if (c === "\\" && (next === '"' || next === "'")) {
      word = (word ?? "") + next;
      i++;
    } else if (c === '"' || c === "'") {
      let part = "";
      let j = i + 1;
      for (; j < text.length && text[j] !== c; j++) {
        if (c === '"' && text[j] === "\\" && j + 1 < text.length && '"\\$`'.includes(text[j + 1])) j++;
        part += text[j];
      }
      if (j < text.length) {
        word = (word ?? "") + part;
        i = j;
      } else word = (word ?? "") + c;
    } else word = (word ?? "") + c;
  }
  if (word !== null) out.push(word);
  return out;
}

/** `file` relative to `dir` (Windows or POSIX style, following `dir`); absolute paths unchanged. */
export function resolveIn(dir: string, file: string): string {
  if (!dir || /^([a-zA-Z]:[\\/]|[\\/])/.test(file)) return file;
  const sep = dir.includes("\\") ? "\\" : "/";
  return dir.replace(/[\\/]+$/, "") + sep + file.replace(/^\.[\\/]/, "");
}

/** An argument as splitArgs reads it back: for the form fields. For a shell: commandFor. */
export function quoteArg(a: string): string {
  return /^[\w@%+=:,./\\-]+$/.test(a) ? a : `"${a.replace(/(["\\$`])/g, "\\$1")}"`;
}

// ---- a command line to paste into a shell ------------------------------------------------------------------
// Paths and names come from labels and folders anybody may have named, so every value is quoted for the shell
// it is meant for (the backend does the same for `docker run`: services/runcmd.py).

export type Shell = "sh" | "powershell";

// eslint-disable-next-line no-control-regex
const CONTROL = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/;

/** For bash, zsh, …: 'single quotes', where nothing is special; control characters as $'\\033' (a tab too: an interactive shell completes file names on it). */
function forSh(a: string): string {
  if (/^[\w@%+=:,./-]+$/.test(a)) return a;
  if (!CONTROL.test(a.replace(/\n/g, ""))) return `'${a.replace(/'/g, `'\\''`)}'`;
  const bytes = (c: string) => [...new TextEncoder().encode(c)].map((b) => `\\${b.toString(8).padStart(3, "0")}`).join("");
  return `$'${[...a].map((c) => (c === "\\" || c === "'" ? `\\${c}` : CONTROL.test(c) ? bytes(c) : c)).join("")}'`;
}

const PLAIN_PS = /^(?:(?!-)[A-Za-z0-9_./\\:=-]+|--?[A-Za-z][A-Za-z-]*)$/;

/** An argument as Windows programs read their command line. */
const windowsWord = (a: string) => (a && !/[\s"]/.test(a) && !CONTROL.test(a) ? a : `"${a.replace(/(\\*)("|$)/g, (_m, b: string, q: string) => b + b + (q ? '\\"' : ""))}"`);

/** Text as PowerShell source. It takes ‘ ’ ‚ ‛ for ' too: each is doubled. Control characters: [char]N. */
function psText(text: string): string {
  const parts: string[] = [];
  let plain = "";
  const flush = () => {
    if (plain) parts.push(`'${plain.replace(/['\u2018\u2019\u201a\u201b]/g, "$&$&")}'`);
    plain = "";
  };
  for (const c of text) {
    if (!CONTROL.test(c)) plain += c;
    else {
      flush();
      parts.push(`[char]${c.charCodeAt(0)}`);
    }
  }
  flush();
  if (parts.length === 1 && parts[0].startsWith("'")) return parts[0];
  return `(${[...(parts[0]?.startsWith("'") ? [] : ["''"]), ...parts].join("+")})`;
}

/** Windows PowerShell counts double quotes without knowing \\" and splits a word with a space after an even number. */
function psSplits(word: string): boolean {
  let quotes = 0;
  for (const c of word) {
    if (c === '"') quotes++;
    else if (/\s/.test(c) && quotes % 2 === 0) return true;
  }
  return false;
}

/** `docker <args>` (in folder `cwd`) to paste into `shell`. For PowerShell anything that isn't plain goes into one
 *  `& { … }`, which cmd.exe refuses as a whole instead of running parts of it. */
export function commandFor(shell: Shell, args: string[], cwd = ""): string {
  if (shell === "sh") return (cwd ? `cd ${forSh(cwd)} && ` : "") + ["docker", ...args.map(forSh)].join(" ");
  if (!cwd && args.every((a) => PLAIN_PS.test(a))) return ["docker", ...args].join(" ");
  const words = args.map(windowsWord);
  const line = words.some(psSplits)
    ? `Start-Process -NoNewWindow -Wait docker ${psText(words.join(" "))}`
    : ["docker", ...args.map((a, i) => (PLAIN_PS.test(a) ? a : psText(words[i])))].join(" ");
  const legacy = words.some((w) => w.includes('"')) ? "$PSNativeCommandArgumentPassing = 'Legacy'; " : "";
  const folder = cwd ? `$ErrorActionPreference = 'Stop'; cd -LiteralPath ${psText(cwd)}; ` : "";
  return `& { ${legacy}${folder}${line} }`;
}
