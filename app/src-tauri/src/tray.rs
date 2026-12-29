//! What closing the window does (About → "When I close the window"), and the tray icon that brings
//! the window back. Windows only: GNOME shows tray icons only with an extension, so a hidden window
//! could be out of reach on Linux, where closing quits as always.
//!
//! Hiding keeps the page: its events connection stays, so desktop notifications keep coming, and
//! `Shell::keep_distro` goes on holding the engine's WSL distro. The webview is hidden along with the
//! window, so the page knows nobody is looking (`document.hidden`).

use serde::{Deserialize, Deserializer, Serialize};
use tauri::{AppHandle, Manager};

pub const SUPPORTED: bool = cfg!(windows);

/// The user's choice (settings.json `onClose`); None there = not asked yet.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum OnClose {
    Quit,
    Tray,
}

/// An unknown value (a newer version's) is "not asked", and doesn't cost the rest of the settings.
pub fn lenient<'de, D: Deserializer<'de>>(d: D) -> Result<Option<OnClose>, D::Error> {
    let v = serde_json::Value::deserialize(d)?;
    Ok(serde_json::from_value(v).ok())
}

#[derive(Debug, PartialEq, Eq)]
pub enum Close {
    Hide,
    Quit,
    Ask,
}

/// Nobody is asked before Pierside has worked once, nor on the start screen (a failed start, most often).
pub fn on_close(choice: Option<OnClose>, started: bool, on_splash: bool) -> Close {
    match choice {
        Some(OnClose::Tray) => Close::Hide,
        Some(OnClose::Quit) => Close::Quit,
        None if started && !on_splash => Close::Ask,
        None => Close::Quit,
    }
}

/// The window, wherever it is: hidden, minimized or behind others.
pub fn show(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let view: &tauri::Webview = w.as_ref();
        let _ = view.show();
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

/// The window into the tray; without an icon there (it couldn't be made) into the taskbar, so it is
/// never out of reach.
pub fn hide(app: &AppHandle) {
    let Some(w) = app.get_webview_window("main") else { return };
    if !icon::exists(app) {
        let _ = w.minimize();
        let _ = w.show();
        return;
    }
    let _ = w.hide();
    let view: &tauri::Webview = w.as_ref();
    let _ = view.hide();
}

pub use icon::{apply, stopping};

#[cfg(windows)]
mod icon {
    use tauri::menu::{Menu, MenuItem};
    use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
    use tauri::AppHandle;

    const ID: &str = "pierside";

    pub fn exists(app: &AppHandle) -> bool {
        app.tray_by_id(ID).is_some()
    }

    /// The icon is there while closing keeps Pierside running.
    pub fn apply(app: &AppHandle, on: bool) -> Result<(), String> {
        if !on {
            app.remove_tray_by_id(ID);
            return Ok(());
        }
        if exists(app) {
            return Ok(());
        }
        make(app).map_err(|e| format!("The tray icon couldn't be shown: {e}"))
    }

    fn make(app: &AppHandle) -> tauri::Result<()> {
        let open = MenuItem::with_id(app, "open", "Open Pierside", true, None::<&str>)?;
        let quit = MenuItem::with_id(app, "quit", "Quit Pierside", true, None::<&str>)?;
        let menu = Menu::with_items(app, &[&open, &quit])?;
        let mut b = TrayIconBuilder::with_id(ID)
            .tooltip("Pierside")
            .menu(&menu)
            .show_menu_on_left_click(false)
            .on_menu_event(|app, e| match e.id().as_ref() {
                "open" => crate::bring_up(app),
                "quit" => crate::quit_asking(app),
                _ => {}
            })
            .on_tray_icon_event(|tray, e| {
                if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = e {
                    crate::bring_up(tray.app_handle());
                }
            });
        if let Some(i) = app.default_window_icon() {
            b = b.icon(i.clone());
        }
        b.build(app).map(|_| ())
    }

    /// Quitting: the engine may take a while to stop, and the icon says so (nothing left to choose).
    pub fn stopping(app: &AppHandle) {
        if let Some(t) = app.tray_by_id(ID) {
            let _ = t.set_tooltip(Some("Pierside is stopping…"));
            let _ = t.set_menu(None::<Menu<tauri::Wry>>);
        }
    }
}

#[cfg(not(windows))]
mod icon {
    use tauri::AppHandle;

    pub fn exists(_: &AppHandle) -> bool {
        false
    }
    pub fn apply(_: &AppHandle, _: bool) -> Result<(), String> {
        Ok(())
    }
    pub fn stopping(_: &AppHandle) {}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_closing_does() {
        for started in [true, false] {
            for splash in [true, false] {
                assert_eq!(on_close(Some(OnClose::Tray), started, splash), Close::Hide);
                assert_eq!(on_close(Some(OnClose::Quit), started, splash), Close::Quit);
            }
        }
        assert_eq!(on_close(None, true, false), Close::Ask);
        assert_eq!(on_close(None, true, true), Close::Quit, "start screen");
        assert_eq!(on_close(None, false, false), Close::Quit, "never started");
    }
}
