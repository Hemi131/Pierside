import { useEffect } from "react";
import { holdPage } from "../api/pageEngine";

/** While `on`, a switch in another window doesn't reload this page by itself (components/EngineMoved.tsx). */
export function useHoldPage(on: boolean): void {
  useEffect(() => (on ? holdPage() : undefined), [on]);
}
