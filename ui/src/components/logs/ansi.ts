// eslint-disable-next-line no-control-regex
const ANSI_RE = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g;

/** Plain text, for search and copying. What is left of an escape character after the sequences are gone goes too:
 *  taking one out can join the pieces around it into a new one (ESC ESC[0m [201~), and so do the 8-bit ones. */
export function stripAnsi(s: string): string {
  // eslint-disable-next-line no-control-regex
  return s.replace(ANSI_RE, "").replace(/[\x1b\x80-\x9f]/g, "");
}

// Control characters (the 8-bit ones too: xterm reads U+009B as ESC [) other than tab, line feed, carriage return, BEL and ESC (those two end and start
// escape sequences, so they go only after the escape pass).
// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\x00-\x06\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f]/g;
// Any escape sequence: CSI (ESC [ … final), OSC (ESC ] … BEL / ST), charset (ESC ( B etc.), or a single ESC x.
// eslint-disable-next-line no-control-regex
// An OSC that never ends (at the end of the line) counts as one too, so it goes whole.
const ESCAPE_RE = /\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)|\x1b[()*+#%][\x20-\x7e]|\x1b[\x20-\x7e]/g;
// Colours (SGR) and finished OSC 8 links: an unfinished link would swallow the lines after it.
// eslint-disable-next-line no-control-regex
const KEEP_RE = /^(?:\x1b\[[0-9;:]*m|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\))$/;
// A BEL or ESC left over after the escape pass (outside any sequence, e.g. a lone ESC at the end).
// eslint-disable-next-line no-control-regex
const LEFTOVER_RE = /[\x07\x1b]/g;
// eslint-disable-next-line no-control-regex
const NEEDS_CLEANING = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/;

/**
 * A log line as the log view may write it into xterm: colours (SGR, ESC[…m) and OSC 8 links stay;
 * everything that moves the cursor, clears or switches the screen, or resets the terminal goes (a TTY
 * container's logs carry those, and they would wreck scrolling, search and copy). So do other control
 * characters except tab and carriage return.
 *
 * The order matters: control characters are removed first, so that removing one can't join the pieces
 * around it into a new sequence (ESC NUL [2J); then the sequences; then what is left of BEL and ESC (a
 * lone ESC at the end of a line, an OSC that never ends), which would otherwise start a sequence that
 * swallows the following lines.
 */
export function logSafe(s: string): string {
  if (!NEEDS_CLEANING.test(s)) return s;
  const kept: string[] = [];
  const out = s
    .replace(CONTROL_RE, "")
    .replace(ESCAPE_RE, (seq) => {
      if (!KEEP_RE.test(seq)) return "";
      kept.push(seq);
      return `\u0000${kept.length - 1}\u0000`; // set aside, so the leftover pass can't touch them
    })
    .replace(LEFTOVER_RE, "");
  // eslint-disable-next-line no-control-regex
  return out.replace(/\x00(\d+)\x00/g, (_m, i: string) => kept[Number(i)]);
}

/**
 * A log line as one row group that can't touch another: whatever it starts ends with it (a colour such as
 * "concealed" would hide the other services' lines after it, an open link take them along), and only what
 * a terminal would show at the end of its carriage returns is written, so that nothing goes over the
 * service's name and the time in front of it.
 */
export function logLine(s: string): string {
  let out = logSafe(s);
  if (out.includes("\r")) {
    const parts = out.split("\r");
    let last = parts.length - 1;
    while (last > 0 && !stripAnsi(parts[last]).trim()) last--;
    // Colours set before it still count for it, as in a terminal.
    // eslint-disable-next-line no-control-regex
    const colours = parts.slice(0, last).flatMap((p) => p.match(/\x1b\[[0-9;:]*m/g) ?? []).slice(-20);
    out = colours.join("") + parts[last];
  }
  return out.includes("\x1b") ? `${out}\x1b]8;;\x1b\\\x1b[0m` : out;
}

/** Empties the view in order with what is still waiting to be drawn, scrollback included, cursor hidden again. */
export const CLEAR = "\x1bc\x1b[?25l";

export const sgr = (codes: string, text: string) => `\x1b[${codes}m${text}\x1b[0m`;

/** 24-bit foreground colour escape from #rrggbb. */
export function fg(hex: string, text: string): string {
  const n = parseInt(hex.slice(1), 16);
  return `\x1b[38;2;${(n >> 16) & 255};${(n >> 8) & 255};${n & 255}m${text}\x1b[39m`;
}
