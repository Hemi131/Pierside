/**
 * Another window switched Pierside to a different engine. This page still shows the one it was loaded with:
 * it starts over on the new one by itself, unless that would lose something (an open dialog, an edit, an
 * upload, a command or build running in this window). Then it says so and waits; nothing can be changed
 * from it meanwhile (api/pageEngine.ts).
 */
import { useEffect, useSyncExternalStore } from "react";
import { Alert, Button } from "@mui/material";
import { dropEdits, mayLeave } from "../api/unsaved";
import { movedTo, onMoved, pageHeld } from "../api/pageEngine";
import { useLiveBuilds } from "../api/builds";
import { useHoldPage } from "../hooks/useHoldPage";
import { useEngine } from "../hooks/useEngine";
import { parseHash } from "../hooks/useRoute";

/** The list of the section, not the item: one of the same name on the new engine is another one. */
function startOver() {
  dropEdits();
  const section = parseHash()[0] ?? "containers";
  window.location.hash = `#/${section === "projects" ? "containers" : section}`;
  window.location.reload();
}

const CHECK_MS = 1000;

export function EngineMoved() {
  const to = useSyncExternalStore(onMoved, movedTo);
  const { engine } = useEngine();
  const building = useLiveBuilds().some((b) => b.engine === "local" && b.state === "running");
  useHoldPage(building);

  useEffect(() => {
    if (!to) return;
    const check = () => {
      if (!pageHeld() && !document.querySelector(".MuiDialog-root")) startOver();
    };
    const first = window.setTimeout(check, 0); // after the holds of this render
    const t = window.setInterval(check, CHECK_MS);
    return () => {
      window.clearTimeout(first);
      window.clearInterval(t);
    };
  }, [to]);

  if (!to) return null;
  return (
    <Alert
      severity="warning"
      square
      sx={{ flexShrink: 0, alignItems: "center", py: 0.25 }}
      action={
        <Button color="inherit" size="small" onClick={() => void mayLeave().then((ok) => ok && startOver())}>
          Show {to.name}
        </Button>
      }
    >
      Another window switched Pierside to <b>{to.name}</b>. This page still shows {engine?.engine?.name ?? "the previous engine"}, because something in it isn't finished. You can copy from it, but not change
      anything.
    </Alert>
  );
}
