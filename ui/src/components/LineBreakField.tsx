/**
 * A text field whose value may hold line breaks (an environment variable with a certificate, a command
 * with a script). An <input> drops them silently, so the field becomes a <textarea> as soon as its value
 * has one, and stays one. Pasting several lines keeps them, without the single line break at the end
 * that copying a whole line adds. A <textarea> turns every break into \n: the value's own kind is kept.
 */
import { useEffect, useRef, useState } from "react";
import { TextField, TextFieldProps } from "@mui/material";

const BREAK = /[\r\n]/;
const toLf = (s: string) => s.replace(/\r\n?/g, "\n");
/** `text` (with \n) with the line breaks `like` has. */
const withBreaksOf = (like: string, text: string) => (like.includes("\r\n") ? text.replace(/\n/g, "\r\n") : text);

export function LineBreakField({ value, onText, ...rest }: Omit<TextFieldProps, "value" | "onChange" | "multiline" | "inputRef"> & { value: string; onText: (text: string) => void }) {
  const [multi, setMulti] = useState(() => BREAK.test(value));
  const caret = useRef<number | null>(null);
  const input = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null);
  const lines = multi || BREAK.test(value);
  useEffect(() => {
    if (lines && !multi) setMulti(true);
    // The <input> the paste went into is gone: go on in the <textarea>, after the pasted text.
    if (lines && caret.current != null && input.current) {
      input.current.focus();
      input.current.setSelectionRange(caret.current, caret.current);
      caret.current = null;
    }
  }, [lines, multi]);
  return (
    <TextField
      {...rest}
      value={toLf(value)}
      inputRef={input}
      multiline={lines}
      maxRows={lines ? 8 : undefined}
      onChange={(e) => onText(withBreaksOf(value, e.target.value))}
      onPaste={(e) => {
        if (lines) return;
        const pasted = toLf(e.clipboardData.getData("text")).replace(/\n$/, "");
        if (!pasted.includes("\n")) return;
        e.preventDefault();
        const el = e.target as HTMLInputElement;
        const from = el.selectionStart ?? value.length;
        caret.current = from + pasted.length;
        onText(value.slice(0, from) + pasted + value.slice(el.selectionEnd ?? from));
      }}
    />
  );
}
