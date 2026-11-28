/**
 * Theme provider: always our own Docker Desktop–like light/dark theme. Rancher Desktop ≥ 1.25
 * injects `window.__ddMuiV5Themes`, but only with `palette.mode` and a `palette.docker` colour
 * ramp, so switching to it would leave MUI's stock defaults (huge headings, uppercase buttons).
 */
import { ReactNode, useEffect, useMemo, useSyncExternalStore } from "react";
import { createTheme, ThemeOptions, ThemeProvider, useMediaQuery } from "@mui/material";
import { readPref, writePref } from "./api/prefs";
import { host } from "./host";

const FONT = `"Roboto", "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif`;
export const MONO = `"Roboto Mono", "Cascadia Mono", Consolas, "SFMono-Regular", Menlo, monospace`;

function options(mode: "light" | "dark"): ThemeOptions {
  const dark = mode === "dark";
  return {
    palette: {
      mode,
      primary: { main: dark ? "#3d8bff" : "#0a63ed", contrastText: "#fff" },
      secondary: { main: dark ? "#9aa7b4" : "#505f6e" },
      success: { main: dark ? "#3fb950" : "#1a7f37" },
      warning: { main: dark ? "#d29922" : "#bf8700" },
      error: { main: dark ? "#f85149" : "#cf222e" },
      info: { main: dark ? "#58a6ff" : "#0969da" },
      background: dark ? { default: "#1b1f24", paper: "#22272e" } : { default: "#f4f5f7", paper: "#ffffff" },
      text: dark
        ? { primary: "#e6edf3", secondary: "#9aa7b4", disabled: "#5c6772" }
        : { primary: "#17202a", secondary: "#56626e", disabled: "#9aa3ad" },
      divider: dark ? "#353c45" : "#e1e4e8",
      action: dark ? { hover: "rgba(255,255,255,0.06)", selected: "rgba(61,139,255,0.16)" } : { hover: "rgba(10,99,237,0.05)", selected: "rgba(10,99,237,0.10)" },
    },
    shape: { borderRadius: 4 },
    typography: {
      fontFamily: FONT,
      fontSize: 13,
      h1: { fontSize: 24, fontWeight: 500 },
      h2: { fontSize: 20, fontWeight: 500 },
      h3: { fontSize: 18, fontWeight: 500 },
      h4: { fontSize: 16, fontWeight: 500 },
      h5: { fontSize: 14, fontWeight: 500 },
      h6: { fontSize: 13, fontWeight: 600 },
      body1: { fontSize: 13 },
      body2: { fontSize: 12 },
      button: { textTransform: "none", fontWeight: 500 },
    },
    components: {
      MuiButton: {
        defaultProps: { disableElevation: true, size: "small" },
        styleOverrides: { root: { borderRadius: 4, paddingLeft: 12, paddingRight: 12 } },
      },
      MuiIconButton: { defaultProps: { size: "small" } },
      MuiTextField: { defaultProps: { size: "small" } },
      MuiTooltip: { defaultProps: { arrow: true, disableInteractive: true } },
      MuiTableCell: {
        styleOverrides: {
          root: { borderBottomColor: dark ? "#2f353d" : "#eaecef", paddingTop: 6, paddingBottom: 6 },
          head: { fontWeight: 500, color: dark ? "#9aa7b4" : "#56626e", whiteSpace: "nowrap" },
        },
      },
      MuiPaper: { styleOverrides: { root: { backgroundImage: "none" } } },
      MuiTab: { styleOverrides: { root: { textTransform: "none", minHeight: 40, fontWeight: 500 } } },
      MuiTabs: { styleOverrides: { root: { minHeight: 40 } } },
      MuiCssBaseline: {
        styleOverrides: {
          "*::-webkit-scrollbar": { width: 10, height: 10 },
          "*::-webkit-scrollbar-thumb": { backgroundColor: dark ? "#3a424c" : "#c9ced4", borderRadius: 5, border: "2px solid transparent", backgroundClip: "content-box" },
          "*::-webkit-scrollbar-corner": { background: "transparent" },
        },
      },
    },
  };
}

/**
 * Light / dark: "system" follows what the page's webview reports (Rancher's and Docker Desktop's own
 * theme setting, the OS for the app and the separate window); the user can fix it in About. Kept with
 * the other view settings (api/prefs.ts), so each view has its own.
 */
export type ThemeChoice = "system" | "light" | "dark";
const THEME_PREF = "theme";

let choice: ThemeChoice | null = null; // read on first use: the separate window loads its prefs before rendering
const listeners = new Set<() => void>();

function currentChoice(): ThemeChoice {
  if (choice === null) {
    const saved = readPref<string>(THEME_PREF);
    choice = saved === "light" || saved === "dark" ? saved : "system";
  }
  return choice;
}

export function setThemeChoice(next: ThemeChoice): void {
  choice = next;
  writePref(THEME_PREF, next);
  listeners.forEach((l) => l());
}

export function useThemeChoice(): ThemeChoice {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    currentChoice,
  );
}

export function AppThemeProvider({ children }: { children: ReactNode }) {
  const chosen = useThemeChoice();
  const prefersDark = useMediaQuery("(prefers-color-scheme: dark)", { noSsr: true });
  // The app's window frame (title bar) follows too; null gives it back to the system.
  useEffect(() => host.setWindowTheme?.(chosen === "system" ? null : chosen), [chosen]);
  const mode = chosen === "system" ? (prefersDark ? "dark" : "light") : chosen;
  const theme = useMemo(() => createTheme(options(mode)), [mode]);
  return <ThemeProvider theme={theme}>{children}</ThemeProvider>;
}
