//! Windows shutting down, restarting or signing the user out while Pierside's own engine runs: time to
//! stop its containers, and a record of how far that got.
//!
//! Windows ends programs one after another, highest shutdown level first, and WSL's VM goes with the
//! session. At the default level our wsl.exe that holds the distro may be ended before us, so the app
//! asks to be told first (a child doesn't inherit the level; verified). A program that takes longer
//! than 5 s and gave no reason is ended when it has no visible window (the tray), so it gives one.

use std::io::Write;
use std::sync::Mutex;
use std::time::Instant;
use tauri::{AppHandle, Runtime};

/// The record of the last time the session ended, next to the engine (nothing is written otherwise).
static RECORD: Mutex<Option<(std::fs::File, Instant)>> = Mutex::new(None);

/// Before the programs at the default level (0x280); 0x3FF is the highest for an application.
pub fn first_in_line() {
    #[cfg(windows)]
    unsafe {
        windows_sys::Win32::System::Threading::SetProcessShutdownParameters(0x3FF, 0);
    }
}

/// The session ends: start the record and tell Windows what it waits for. On the main thread (the
/// reason belongs to a window, and only its own thread may give it).
pub fn begin<R: Runtime>(app: &AppHandle<R>) {
    let file = crate::own_engine::dir_hint().join("session-end.log");
    if let Ok(f) = std::fs::File::create(file) {
        *RECORD.lock().unwrap() = Some((f, Instant::now()));
    }
    let unix = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    note(&format!("Windows ends the session (unix time {unix})"));
    if crate::own_engine::is_own(&crate::docker::choice()) {
        note(if give_reason(app) { "reason given" } else { "Windows took no reason" });
    }
}

#[cfg(windows)]
fn give_reason<R: Runtime>(app: &AppHandle<R>) -> bool {
    use tauri::Manager;
    let Some(h) = app.get_webview_window("main").and_then(|w| w.hwnd().ok()) else { return false };
    let text: Vec<u16> = "Stopping the containers on Pierside's engine".encode_utf16().chain(std::iter::once(0)).collect();
    unsafe { windows_sys::Win32::System::Shutdown::ShutdownBlockReasonCreate(h.0.cast(), text.as_ptr()) != 0 }
}

#[cfg(not(windows))]
fn give_reason<R: Runtime>(_: &AppHandle<R>) -> bool {
    false
}

/// One step, on the disk at once. Nothing outside a session's end.
pub fn note(step: &str) {
    if let Some((f, since)) = RECORD.lock().unwrap().as_mut() {
        let _ = writeln!(f, "{:>6} ms  {step}", since.elapsed().as_millis());
        let _ = f.sync_all();
    }
}
