import { useEffect, useState } from "react";
import { mayLeave, wouldDrop } from "../api/unsaved";

/** Minimal hash router: "#/containers/abc/logs" -> ["containers", "abc", "logs"]. */
export function parseHash(hash = window.location.hash): string[] {
  return hash
    .replace(/^#\/?/, "")
    .split("?")[0]
    .split("/")
    .filter(Boolean)
    .map((s) => {
      try {
        return decodeURIComponent(s);
      } catch {
        return s; // a lone %: an address typed by hand
      }
    });
}

export function navigate(...segments: string[]) {
  window.location.hash = "/" + segments.map(encodeURIComponent).join("/");
}

export function href(...segments: string[]) {
  return "#/" + segments.map(encodeURIComponent).join("/");
}

export function useRoute(): string[] {
  const [route, setRoute] = useState(parseHash);
  useEffect(() => {
    let shown = window.location.hash;
    let allowed: string | null = null;
    const on = () => {
      const next = window.location.hash;
      if (next === shown) return; // put back below
      if (next !== allowed && wouldDrop(parseHash(next))) {
        // An unsaved edit: stay (this doesn't fire hashchange) until the user has answered.
        window.history.replaceState(null, "", shown || "#/");
        void mayLeave(true).then((ok) => {
          if (!ok) return;
          allowed = next;
          window.location.hash = next;
        });
        return;
      }
      allowed = null;
      shown = next;
      setRoute(parseHash());
    };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}
