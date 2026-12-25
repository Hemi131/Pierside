import { useEffect } from "react";
import { dropEdits, hasEdits, mayLeave, setAsk } from "../api/unsaved";
import { useFeedback } from "../components/Feedback";
import { host } from "../host";

/** Asks before unsaved edits are dropped (api/unsaved.ts). Once, in App. */
export function useUnsavedGuard(): void {
  const { confirm } = useFeedback();
  useEffect(() => {
    setAsk((files) =>
      confirm({
        title: "Discard unsaved changes?",
        message: `Your edits to ${files.join(", ")} haven't been saved.`,
        confirmLabel: "Discard",
        destructive: true,
      }),
    );
    return () => setAsk(null);
  }, [confirm]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const reload = e.key === "F5" || ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "r");
      if (!reload || !hasEdits()) return;
      e.preventDefault();
      void mayLeave().then((ok) => {
        if (!ok) return;
        dropEdits();
        window.location.reload();
      });
    };
    // Closing a browser tab, or its reload button. Only where the host shows a question for it.
    const onUnload = (e: BeforeUnloadEvent) => {
      if (hasEdits()) e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    if (host.asksBeforeClosing) window.addEventListener("beforeunload", onUnload);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("beforeunload", onUnload);
    };
  }, []);
}
