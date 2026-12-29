//! Windows shutting down, restarting or signing the user out while Pierside's own engine runs: time to
//! stop its containers, and a record of how far that got.
//!
//! Windows ends programs one after another, highest shutdown level first, and WSL's VM goes with the
//! session. At the default level our wsl.exe that holds the distro may be ended before us, so the app
//! asks to be told first (a child doesn't inherit the level; verified). A program that takes longer
//! than 5 s and gave no reason is ended when it has no visible window (the tray), so it gives one.

use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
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

/// The last WM_QUERYENDSESSION / WM_ENDSESSION was for this app alone.
static ONLY_US: AtomicBool = AtomicBool::new(false);

/// Windows' Restart Manager (an installer that needs our files) closes a program with the messages of a
/// session's end. Windows goes on then: nothing else ends our programs, and new ones start.
pub fn only_this_app() -> bool {
    ONLY_US.load(Ordering::SeqCst)
}

/// Hear those messages before tao does: it ends the process on the second one without saying which it was.
/// On the main thread (the window's).
pub fn watch<R: Runtime>(w: &tauri::WebviewWindow<R>) {
    #[cfg(windows)]
    if let Ok(h) = w.hwnd() {
        listen(h.0.cast());
    }
    #[cfg(not(windows))]
    let _ = w;
}

#[cfg(windows)]
fn listen(window: windows_sys::Win32::Foundation::HWND) {
    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::UI::Shell::{DefSubclassProc, SetWindowSubclass};
    use windows_sys::Win32::UI::WindowsAndMessaging::{ENDSESSION_CLOSEAPP, WM_ENDSESSION, WM_QUERYENDSESSION};
    unsafe extern "system" fn heard(h: HWND, msg: u32, w: WPARAM, l: LPARAM, _: usize, _: usize) -> LRESULT {
        if msg == WM_QUERYENDSESSION || msg == WM_ENDSESSION {
            ONLY_US.store(l as u32 & ENDSESSION_CLOSEAPP != 0, Ordering::SeqCst);
        }
        DefSubclassProc(h, msg, w, l)
    }
    unsafe {
        SetWindowSubclass(window, Some(heard), 1, 0);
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

#[cfg(all(test, windows))]
mod tests {
    use super::*;

    #[test]
    fn an_installer_closing_the_app_is_not_the_end_of_the_session() {
        use windows_sys::Win32::UI::WindowsAndMessaging::{CreateWindowExW, DestroyWindow, SendMessageW, ENDSESSION_CLOSEAPP, ENDSESSION_LOGOFF, WM_ENDSESSION, WM_QUERYENDSESSION};
        let class: Vec<u16> = "STATIC\0".encode_utf16().collect();
        unsafe {
            let w = CreateWindowExW(0, class.as_ptr(), std::ptr::null(), 0, 0, 0, 0, 0, std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null());
            assert!(!w.is_null());
            listen(w);
            assert_eq!(SendMessageW(w, WM_QUERYENDSESSION, 0, ENDSESSION_CLOSEAPP as isize), 1, "still answered as before");
            assert!(only_this_app());
            // Signing out or shutting down, also after an installer that gave up.
            for flags in [ENDSESSION_LOGOFF, 0] {
                ONLY_US.store(true, Ordering::SeqCst);
                SendMessageW(w, WM_QUERYENDSESSION, 0, flags as i32 as isize);
                assert!(!only_this_app(), "{flags:x}");
            }
            SendMessageW(w, WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP as isize);
            assert!(only_this_app());
            DestroyWindow(w);
        }
        ONLY_US.store(false, Ordering::SeqCst);
    }
}
