import { createElement, useEffect } from "react";
import { dropEdits, hasWork, losingText, mayLeave, setAsk, setAskSwitch, setReport } from "../api/unsaved";
import { useFeedback } from "../components/Feedback";
import { host } from "../host";

/** Asks before unsaved edits and running uploads are dropped (api/unsaved.ts). Once, in App. */
export function useUnsavedGuard(): void {
  const { confirm } = useFeedback();
  useEffect(() => {
    setAsk((files, uploads) =>
      confirm({
        title: files.length ? "Discard unsaved changes?" : "Stop the upload?",
        message: [files.length ? `Your edits to ${files.join(", ")} haven't been saved.` : "", uploads.length ? `The upload of ${uploads.join(", ")} isn't finished and would be cut off.` : ""].filter(Boolean).join(" "),
        confirmLabel: files.length ? "Discard" : "Stop upload",
        destructive: true,
      }),
    );
    setAskSwitch((losing) =>
      confirm({
        title: "Switch engines and lose this?",
        message: losing.map((l, i) => createElement("div", { key: i, style: { marginBottom: 8 } }, losingText(l))),
        warning: "It may belong to another Pierside window.",
        confirmLabel: "Switch anyway",
        destructive: true,
      }),
    );
    return () => {
      setAsk(null);
      setAskSwitch(null);
    };
  }, [confirm]);

  useEffect(() => {
    if (!host.unsavedWork) return;
    setReport(host.unsavedWork);
    return () => setReport(null);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const reload = e.key === "F5" || ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "r");
      if (!reload || !hasWork()) return;
      e.preventDefault();
      void mayLeave().then((ok) => {
        if (!ok) return;
        dropEdits();
        window.location.reload();
      });
    };
    // Closing a browser tab, or its reload button. Only where the host shows a question for it.
    const onUnload = (e: BeforeUnloadEvent) => {
      if (hasWork()) e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    if (host.asksBeforeClosing) window.addEventListener("beforeunload", onUnload);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, []);
}
