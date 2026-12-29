import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/ddclient";

export interface CopyJobBase {
  id: string;
  state: "running" | "done" | "error" | "cancelled";
  /** Cancelled, and still tidying up (a helper to remove, containers to start again). */
  cancelling?: boolean;
}

const POLL_MS = 600;
/** This many failed reads in a row before the dialog says so; reading goes on. */
const LOST_AFTER = 5;

/**
 * The copies started from one dialog, each followed to its end, also after the dialog closed or was opened
 * for something else. `onEnd` gets each job once when it ends. A failed read doesn't stop the following.
 */
export function useCopyJobs<J extends CopyJobBase>(base: string, onEnd: (job: J) => void) {
  const [jobs, setJobs] = useState<J[]>([]);
  const [lost, setLost] = useState(false);
  const onEndRef = useRef(onEnd);
  onEndRef.current = onEnd;

  const put = useCallback((job: J) => setJobs((all) => (all.some((j) => j.id === job.id) ? all.map((j) => (j.id === job.id ? job : j)) : [...all, job])), []);

  const running = jobs.filter((j) => j.state === "running").map((j) => j.id).join(",");
  useEffect(() => {
    if (!running) return;
    let gone = false;
    let timer: number | undefined;
    let failed = 0;
    const tick = async () => {
      const read = await Promise.allSettled(running.split(",").map((id) => api.get<J>(`${base}/${id}`)));
      if (gone) return;
      const down = read.some((r) => r.status === "rejected" && !(r.reason instanceof ApiError && r.reason.status === 404));
      failed = down ? failed + 1 : 0;
      setLost(failed >= LOST_AFTER);
      timer = window.setTimeout(() => void tick(), POLL_MS); // before the updates below, which can end this effect
      const ids = running.split(",");
      read.forEach((r, i) => {
        if (r.status === "fulfilled") {
          put(r.value);
          if (r.value.state !== "running") onEndRef.current(r.value);
        } else if (r.reason instanceof ApiError && r.reason.status === 404) {
          setJobs((all) => all.filter((j) => j.id !== ids[i])); // the backend restarted: it knows nothing of it
        }
      });
    };
    timer = window.setTimeout(() => void tick(), POLL_MS);
    return () => {
      gone = true;
      window.clearTimeout(timer);
      setLost(false);
    };
  }, [running, base, put]);

  const cancel = useCallback(
    (id: string) => {
      setJobs((all) => all.map((j) => (j.id === id ? { ...j, cancelling: true } : j))); // the next read says what the backend made of it
      void api.del(`${base}/${id}`).catch(() => undefined); // finished meanwhile
    },
    [base],
  );

  return { jobs, put, cancel, lost };
}
