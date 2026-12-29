/**
 * Links a program prints as links (OSC 8, `ls --hyperlink`, gcc, gh, …), for every xterm. Their text can
 * say something else than where they lead, so the address is shown first. xterm's own handler uses
 * window.confirm and window.open, which do nothing in the desktop app.
 */
import { useRef } from "react";
import type { ILinkHandler } from "@xterm/xterm";
import { openExternal } from "../../api/ddclient";
import { useFeedback } from "../Feedback";

/** The address as it is opened, or null when it isn't a web address. */
export function webAddress(uri: string): string | null {
  try {
    const u = new URL(uri);
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

/** The same object for the component's life, for `new Terminal({ linkHandler })`. */
export function useOscLinks(): ILinkHandler {
  const { confirm } = useFeedback();
  const ask = useRef(confirm);
  ask.current = confirm;
  return useRef<ILinkHandler>({
    activate: (_e, uri) => {
      const url = webAddress(uri);
      if (!url) return;
      void ask.current({ title: "Open this link?", message: url, confirmLabel: "Open" }).then((yes) => {
        if (yes) openExternal(url);
      });
    },
  }).current;
}
