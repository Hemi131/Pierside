/** What the desktop app itself has to say (app/src-tauri/src/notices.rs): at the page's start, and when more comes. */
import { useEffect } from "react";
import { host } from "../host";
import { useFeedback } from "./Feedback";

export function AppNotices() {
  const { toast } = useFeedback();
  useEffect(
    () => host.appNotices?.((n) => toast(n.severity, n.text)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );
  return null;
}
