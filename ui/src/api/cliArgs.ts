/**
 * Docker command lines from the user's options: splitting free-text arguments, paths relative to a folder,
 * and quoting for display. No imports, so tests can load it alone (dev/tests/test_build_parse.mjs).
 */

/** Split a free-text argument string, honouring "double" and 'single' quotes. */
export function splitArgs(text: string): string[] {
  const out: string[] = [];
  const re = /"([^"]*)"|'([^']*)'|(\S+)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) out.push(m[1] ?? m[2] ?? m[3]);
  return out;
}

/** `file` relative to `dir` (Windows or POSIX style, following `dir`); absolute paths unchanged. */
export function resolveIn(dir: string, file: string): string {
  if (!dir || /^([a-zA-Z]:[\\/]|[\\/])/.test(file)) return file;
  const sep = dir.includes("\\") ? "\\" : "/";
  return dir.replace(/[\\/]+$/, "") + sep + file.replace(/^\.[\\/]/, "");
}

/** An argument as a shell would need it, for display and copying. */
export function quoteArg(a: string): string {
  return /^[\w@%+=:,./\\-]+$/.test(a) ? a : `"${a.replace(/(["\\$`])/g, "\\$1")}"`;
}
