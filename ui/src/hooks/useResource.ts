import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/ddclient";
import { isEngineChanged, movedTo, onMoved } from "../api/pageEngine";
import { Newest, settled } from "./newest";
import { useEngine } from "./useEngine";

/** While events keep coming, the list is still read this often. */
const MAX_WAIT_MS = 2000;

/**
 * GET a backend resource and re-fetch it (debounced) whenever an engine event of one of `eventTypes`
 * arrives, so non-container lists (volumes, images) update live like Docker Desktop.
 */
export function useResource<T>(url: string | null, eventTypes: string[] = [], debounceMs = 300, pollMs = 0) {
  const { onEvent, socket } = useEngine();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const newest = useRef(new Newest());

  const reload = useCallback(async () => {
    if (!url || movedTo()) return; // another engine's list isn't this page's
    const my = newest.current.ask();
    setLoading(true);
    try {
      const d = await api.get<T>(url);
      if (newest.current.take(my)) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      if (isEngineChanged(e)) return; // said by EngineMoved; the page reads again once it is back
      if (newest.current.take(my)) setError((e as Error).message);
    } finally {
      newest.current.done(my);
      if (newest.current.isLast(my)) setLoading(false);
    }
  }, [url]);

  useEffect(() => {
    newest.current.startOver();
    setData(null);
    void reload();
  }, [reload]);

  // Back on the page's engine (another window switched away and back): what was skipped meanwhile.
  useEffect(() => onMoved(() => void (movedTo() || reload())), [reload]);

  // Optional polling backstop (e.g. swarm replica counts converge without discrete events).
  useEffect(() => {
    if (!pollMs || !url) return;
    const id = window.setInterval(() => void (newest.current.mayPoll() && reload()), pollMs);
    return () => window.clearInterval(id);
  }, [pollMs, url, reload]);

  const typesKey = eventTypes.join(",");
  useEffect(() => {
    if (!typesKey) return;
    const types = new Set(typesKey.split(","));
    const soon = settled(() => void reload(), debounceMs, MAX_WAIT_MS);
    const off = onEvent((e) => {
      if (types.has(e.type)) soon.call();
    });
    return () => {
      off();
      soon.stop();
    };
  }, [onEvent, reload, typesKey, debounceMs]);

  // Events missed while the events socket was down: read again once it is back (at most every 10 s,
  // in case the socket keeps dropping and coming back).
  const wasOpen = useRef(socket === "open");
  const lastCatchUp = useRef(0);
  const catchUpTimer = useRef<number | undefined>(undefined);
  // The timer calls the reload of when it fires: the URL may have changed during the wait.
  const latestReload = useRef(reload);
  latestReload.current = reload;
  useEffect(() => {
    if (socket === "open" && !wasOpen.current && typesKey && catchUpTimer.current === undefined) {
      // Within 10 s of the last one: postponed to then, not skipped (what changed meanwhile counts too).
      const wait = Math.max(0, lastCatchUp.current + 10_000 - Date.now());
      catchUpTimer.current = window.setTimeout(() => {
        catchUpTimer.current = undefined;
        lastCatchUp.current = Date.now();
        void latestReload.current();
      }, wait);
    }
    wasOpen.current = socket === "open";
  }, [socket, typesKey, reload]);
  useEffect(() => () => window.clearTimeout(catchUpTimer.current), []);

  return { data, error, loading, reload, setData };
}
