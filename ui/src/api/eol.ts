/**
 * Line endings of an edited file. The editor's lines end with \n; a carriage return that isn't part of
 * \r\n is text of its line and stays (progress output, a script with a literal one, old Mac files).
 * No imports: dev/tests/test_settings_rules.mjs checks it.
 */
export type Eol = "\n" | "\r\n";

/** The majority style, and whether both occur. New files default to LF. */
export function detectEol(text: string): { eol: Eol; mixed: boolean } {
  const crlf = (text.match(/\r\n/g) ?? []).length;
  const lf = (text.match(/\n/g) ?? []).length - crlf;
  return { eol: crlf > lf ? "\r\n" : "\n", mixed: crlf > 0 && lf > 0 };
}

export const toEditor = (text: string): string => text.replace(/\r\n/g, "\n");
export const toFile = (draft: string, eol: Eol): string => (eol === "\r\n" ? draft.replace(/\n/g, "\r\n") : draft);
