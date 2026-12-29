/**
 * Keeps an error in one part of the window there: without one, React takes everything down and leaves an
 * empty window. `ErrorBoundary` is for a page and for the whole window, `DialogBoundary` for a dialog.
 */
import { Component, type ReactNode } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack } from "@mui/material";
import { report } from "../diagnostics";
import { copyText } from "../utils/format";
import { EmptyState } from "./common";

interface Props {
  children: ReactNode;
  /** The error, how to try again, and how to copy it. */
  fallback: (error: Error, retry: () => void, copy: () => void) => ReactNode;
  /** A change of this clears the error: another page. */
  resetKey?: string;
}

class Boundary extends Component<Props, { error: Error | null; where: string }> {
  state = { error: null as Error | null, where: "" };

  static getDerivedStateFromError(e: unknown) {
    return { error: e instanceof Error ? e : new Error(String(e)) };
  }

  componentDidCatch(e: Error, info: { componentStack?: string | null }) {
    this.setState({ where: info.componentStack ?? "" });
    report("react", { message: String(e?.message ?? e), stack: e?.stack, component: info.componentStack?.slice(0, 2000) });
  }

  componentDidUpdate(prev: Props) {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null });
  }

  render() {
    const { error, where } = this.state;
    if (!error) return this.props.children;
    const details = `${error.stack ?? error.message}\n${where}`;
    return this.props.fallback(error, () => this.setState({ error: null }), () => void copyText(details));
  }
}

/** Around a page (`resetKey`: its address), or the whole window (`reload`: trying again loads it anew). */
export function ErrorBoundary({ children, resetKey, reload }: { children: ReactNode; resetKey?: string; reload?: boolean }) {
  return (
    <Boundary
      resetKey={resetKey}
      fallback={(error, retry, copy) => (
        <EmptyState title={reload ? "Pierside ran into an error" : "This page ran into an error"}>
          <Stack spacing={2} alignItems="center">
            <Alert severity="error" sx={{ textAlign: "left", wordBreak: "break-word" }}>
              {error.message}
            </Alert>
            <Stack direction="row" spacing={1}>
              <Button variant="contained" onClick={reload ? () => window.location.reload() : retry}>
                Try again
              </Button>
              <Button variant="outlined" onClick={copy}>
                Copy details
              </Button>
            </Stack>
          </Stack>
        </EmptyState>
      )}
    >
      {children}
    </Boundary>
  );
}

/** Around one of the window's shared dialogs. `onClose` takes the dialog away. */
export function DialogBoundary({ children, onClose }: { children: ReactNode; onClose: () => void }) {
  return (
    <Boundary
      fallback={(error, retry, copy) => (
        <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
          <DialogTitle>This dialog ran into an error</DialogTitle>
          <DialogContent>
            <Alert severity="error" sx={{ wordBreak: "break-word" }}>
              {error.message}
            </Alert>
          </DialogContent>
          <DialogActions sx={{ px: 3, pb: 2 }}>
            <Button onClick={copy}>Copy details</Button>
            <Button onClick={retry}>Try again</Button>
            <Button variant="contained" onClick={onClose}>
              Close
            </Button>
          </DialogActions>
        </Dialog>
      )}
    >
      {children}
    </Boundary>
  );
}
