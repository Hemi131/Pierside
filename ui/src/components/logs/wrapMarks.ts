/**
 * A ↪ beside each visible row that goes on with the line above. Merged logs start every line with its
 * service's name, and a container can print a line so long that the row it wraps onto starts with
 * another service's. The marks are outside the terminal's text: nothing a container prints makes or
 * hides one, and they are in no copy or search.
 */
import type { Terminal } from "@xterm/xterm";

/** The visible rows (from 0) that continue the row above. */
export function continued(t: Pick<Terminal, "rows" | "buffer">): number[] {
  const b = t.buffer.active;
  const rows: number[] = [];
  for (let i = 0; i < t.rows; i++) if (b.getLine(b.viewportY + i)?.isWrapped) rows.push(i);
  return rows;
}

/** Keeps the marks in the free space left of the rows (`GUTTER` px of padding), until it is disposed. */
export function markWrapped(t: Terminal, color: string): () => void {
  const screen = t.element?.querySelector<HTMLElement>(".xterm-screen");
  if (!screen) return () => undefined;
  const gutter = document.createElement("div");
  gutter.setAttribute("aria-hidden", "true");
  gutter.dataset.wrapMarks = "";
  Object.assign(gutter.style, { position: "absolute", top: "0", left: `-${GUTTER}px`, width: `${GUTTER}px`, pointerEvents: "none", userSelect: "none", color, fontSize: "11px", textAlign: "center" });
  screen.appendChild(gutter);
  let shown = "";
  const draw = () => {
    const rows = continued(t);
    const height = screen.clientHeight / t.rows;
    const now = `${height}:${rows.join()}`;
    if (now === shown) return;
    shown = now;
    gutter.replaceChildren(
      ...rows.map((r) => {
        const mark = document.createElement("div");
        mark.textContent = "↪";
        Object.assign(mark.style, { position: "absolute", top: `${r * height}px`, width: "100%", height: `${height}px`, lineHeight: `${height}px` });
        return mark;
      }),
    );
  };
  const sub = t.onRender(draw);
  draw();
  return () => {
    sub.dispose();
    gutter.remove();
  };
}

export const GUTTER = 16;
