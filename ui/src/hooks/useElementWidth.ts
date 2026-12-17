/**
 * The width of an element, kept current by a ResizeObserver. Layouts that must fit a narrow window decide by
 * the width of their own box, not the window's: a panel can be dragged, the sidebar collapsed, and the
 * extension sits in a host's tab.
 *
 *   const [ref, width] = useElementWidth();
 *   <Box ref={ref}>…</Box>   // width: null until measured
 */
import { useCallback, useEffect, useState } from "react";

export function useElementWidth<T extends HTMLElement = HTMLElement>(): [(el: T | null) => void, number | null] {
  const [el, setEl] = useState<T | null>(null);
  const [width, setWidth] = useState<number | null>(null);
  useEffect(() => {
    if (!el) return;
    setWidth(el.clientWidth);
    const ro = new ResizeObserver(([entry]) => setWidth(Math.round(entry.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  const ref = useCallback((node: T | null) => setEl(node), []);
  return [ref, width];
}
