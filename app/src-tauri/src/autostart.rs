//! Start at sign-in (About → "Start Pierside when you sign in"). Windows: the value `Pierside` in
//! HKCU\Software\Microsoft\Windows\CurrentVersion\Run (Task Manager's Startup apps can switch it off,
//! which `enabled` then reports); Linux: ~/.config/autostart/Pierside.desktop. The registered command
//! carries `--autostart`, so the app knows a sign-in start; whether that one opens minimized is the
//! app's setting (settings.json `startMinimized`), read at start, so changing it never re-registers.
//!
//! auto-launch itself, not tauri-plugin-autostart: the plugin can't keep it to the current user (its
//! default writes HKLM when the app runs elevated) nor quote the path, which auto-launch writes as it
//! is (`<path> <args>`), so a user folder with a space would break it.

use auto_launch::{AutoLaunch, AutoLaunchBuilder};
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, Runtime};

use crate::settings;

pub const ARG: &str = "--autostart";
const NAME: &str = "Pierside";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct State {
    pub enabled: bool,
    pub minimized: bool,
}

/// Set for the process that replaces one the user opened again while it was quitting (lib.rs `quit`):
/// it gets the same arguments, but the user wants the window.
pub const REOPENED: &str = "PIERSIDE_REOPENED";

/// This process was started by the sign-in entry.
pub fn at_sign_in() -> bool {
    std::env::var_os(REOPENED).is_none() && std::env::args().skip(1).any(|a| a == ARG)
}

/// `pierside start --minimized` started this process (cli/).
pub fn asked_minimized() -> bool {
    std::env::var_os(REOPENED).is_none() && std::env::args().skip(1).any(|a| a == pierside_cli::MINIMIZED)
}

/// The program to register: the AppImage file rather than its mounted executable.
fn program() -> Result<String, String> {
    if cfg!(target_os = "linux") {
        if let Some(p) = std::env::var_os("APPIMAGE") {
            return p.into_string().map_err(|_| "The AppImage's path isn't valid text".into());
        }
    }
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    exe.into_os_string().into_string().map_err(|_| "Pierside's path isn't valid text".into())
}

/// The path as the entry's command needs it (auto-launch adds ` --autostart` without quoting anything).
fn quoted(path: &str) -> Result<String, String> {
    if path.contains(['\n', '\r']) {
        return Err("Pierside's path contains a line break".into());
    }
    if cfg!(windows) {
        // A Windows path can't contain a double quote.
        Ok(format!("\"{path}\""))
    } else {
        Ok(desktop_exec_quoted(path))
    }
}

/// One argument of a desktop entry's Exec key: quoted with `"`, where `"`, `` ` ``, `$` and `\` take a
/// backslash; then escaped as the entry's string value (`\` doubled) and field codes' `%` doubled.
fn desktop_exec_quoted(arg: &str) -> String {
    let mut q = String::from("\"");
    for c in arg.chars() {
        if matches!(c, '"' | '`' | '$' | '\\') {
            q.push('\\');
        }
        q.push(c);
    }
    q.push('"');
    q.replace('\\', "\\\\").replace('%', "%%")
}

fn entry() -> Result<AutoLaunch, String> {
    let path = quoted(&program()?)?;
    let mut b = AutoLaunchBuilder::new();
    // Each mode applies on its own system only.
    b.set_app_name(NAME)
        .set_app_path(&path)
        .set_args(&[ARG])
        .set_windows_enable_mode(auto_launch::WindowsEnableMode::CurrentUser)
        .set_linux_launch_mode(auto_launch::LinuxLaunchMode::XdgAutostart);
    b.build().map_err(|e| e.to_string())
}

pub fn get<R: Runtime>(app: &AppHandle<R>) -> Result<State, String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    let enabled = entry()?.is_enabled().map_err(|e| e.to_string())?;
    Ok(State { enabled, minimized: settings::load(&dir).start_minimized })
}

pub fn set<R: Runtime>(app: &AppHandle<R>, s: &State) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    settings::change(&dir, |stored| stored.start_minimized = s.minimized)?;
    let e = entry()?;
    if s.enabled {
        e.enable()
    } else {
        e.disable()
    }
    .map_err(|e| e.to_string())
}

/// A release that is registered points the entry at itself again, so an AppImage moved elsewhere (or
/// an install in another folder) keeps starting. Never a development build (0.0.0): it would take over
/// the installed app's entry.
pub fn refresh(version: &str) {
    if version == "0.0.0" {
        return;
    }
    if let Ok(e) = entry() {
        if e.is_enabled().unwrap_or(false) {
            let _ = e.enable();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktop_exec_quoting() {
        assert_eq!(desktop_exec_quoted("/opt/Pierside.AppImage"), r#""/opt/Pierside.AppImage""#);
        assert_eq!(desktop_exec_quoted("/home/a b/P.AppImage"), r#""/home/a b/P.AppImage""#);
        // `$` → `\$` → `\\$` in the file; a backslash → `\\` → `\\\\`.
        assert_eq!(desktop_exec_quoted("/x/$HOME`"), r#""/x/\\$HOME\\`""#);
        assert_eq!(desktop_exec_quoted(r"/x\y"), r#""/x\\\\y""#);
        assert_eq!(desktop_exec_quoted("/100%/p"), r#""/100%%/p""#);
    }

    #[test]
    fn refuses_line_breaks() {
        assert!(quoted("/a\nb").is_err());
    }
}
