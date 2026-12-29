/**
 * File names as shown. Control characters and those that turn the reading direction are written out, or
 * `report⏎x` would look like another file, and one character could turn round everything after it, buttons
 * included. For every title, path, dialog and message with a file name in it (dev/tests/test_visible.mjs).
 */
// eslint-disable-next-line no-control-regex
const HIDDEN = /[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/g;

const written = (c: string) => (c === "\n" ? "\\n" : c === "\t" ? "\\t" : `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);

export const visible = (name: string): string => name.replace(HIDDEN, written);

/** A whole message with names in it: its own line breaks stay. */
export const visibleText = (text: string): string => text.replace(HIDDEN, (c) => (c === "\n" ? c : written(c)));
