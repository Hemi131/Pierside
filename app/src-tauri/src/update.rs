//! Updates of the app itself (tauri-plugin-updater): the release's latest.json on the public repo,
//! signed with the updater key (tauri.conf.json `plugins.updater.pubkey`). The shell never asks on
//! its own: the UI calls `check` only when the backend's release check (which the user can switch
//! off) already says there is a newer version. After an update the backend follows on the next
//! start: the new version wants its own image, so backend::ensure pulls it and recreates the container.

use serde::Serialize;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use tauri::{AppHandle, Emitter, Runtime, Url};
use tauri_plugin_updater::{Updater, UpdaterExt};

#[derive(Clone, Serialize)]
pub struct Available {
    pub version: String,
    pub notes: Option<String>,
}

#[derive(Clone, Serialize)]
pub struct Progress {
    pub downloaded: u64,
    pub total: Option<u64>,
}

/// Builds that can update themselves: a release (not 0.0.0), and on Linux only the AppImage
/// (a .deb is updated by downloading the new package; the UI then shows the release page).
pub fn updatable(version: &str, appimage: bool, linux: bool) -> bool {
    version != "0.0.0" && (!linux || appimage)
}

/// `updatable`, for this build where it runs.
pub fn by_itself(version: &str) -> bool {
    updatable(version, std::env::var_os("APPIMAGE").is_some(), cfg!(target_os = "linux"))
}

/// The app stopped everything for the installer (`on_before_exit` below): there is no way back into
/// this process, its window and tray icon are gone and `quitting` keeps it from starting anything.
static STOPPED: AtomicBool = AtomicBool::new(false);

/// Why the update wasn't installed, for the process started after it (`refused`, `take_error`).
const FAILED: &str = "PIERSIDE_UPDATE_FAILED";
static ERROR: Mutex<Option<String>> = Mutex::new(None);

/// Read at the start, and taken out of the environment: other programs and later restarts don't get it.
pub fn read_error() {
    if let Ok(e) = std::env::var(FAILED) {
        std::env::remove_var(FAILED);
        *ERROR.lock().unwrap() = Some(e).filter(|e| !e.is_empty());
    }
}

pub fn take_error() -> Option<String> {
    ERROR.lock().unwrap().take()
}

/// The update's `install` failed. After the app was stopped for the installer (Windows refused to start
/// it: antivirus, a policy) nobody sees an error here, and the process would stay without a window, not
/// to be opened or ended: Pierside starts again and says it there.
fn refused(e: String, stopped: bool, restart: impl FnOnce()) -> String {
    if stopped {
        std::env::set_var(FAILED, &e);
        std::env::set_var(crate::autostart::REOPENED, "1"); // with its window, also when started minimized
        restart();
    }
    e
}

fn updater<R: Runtime>(app: &AppHandle<R>) -> Result<Updater, String> {
    // On Windows the installer's start ends this process without RunEvent::Exit, so what that does
    // (stopping Pierside's own engine cleanly) happens here; then what the plugin's own hook does.
    let exiting = app.clone();
    let mut b = app.updater_builder().on_before_exit(move || {
        STOPPED.store(true, Ordering::SeqCst);
        crate::stop_all(&exiting);
        exiting.cleanup_before_exit();
    });
    // Development only: test an update against a latest.json of one's own.
    if let Ok(url) = std::env::var("PIERSIDE_UPDATE_URL") {
        let url: Url = url.parse().map_err(|e| format!("PIERSIDE_UPDATE_URL: {e}"))?;
        b = b.endpoints(vec![url]).map_err(|e| e.to_string())?;
    }
    b.build().map_err(|e| e.to_string())
}

fn enabled<R: Runtime>(app: &AppHandle<R>) -> bool {
    let version = app.package_info().version.to_string();
    by_itself(&version) || std::env::var_os("PIERSIDE_UPDATE_URL").is_some()
}

pub async fn check<R: Runtime>(app: AppHandle<R>) -> Result<Option<Available>, String> {
    if !enabled(&app) {
        return Ok(None);
    }
    let update = updater(&app)?.check().await.map_err(|e| e.to_string())?;
    Ok(update.map(|u| Available { version: u.version.clone(), notes: u.body.clone() }))
}

/// The page's bar is animated and Windows' installer ends this process at once: time to reach its end.
const FULL_BAR: std::time::Duration = std::time::Duration::from_millis(600);

/// Download (progress as `update-progress` events), install, start the new version. On Windows the
/// installer ends this process itself.
pub async fn install<R: Runtime>(app: AppHandle<R>) -> Result<(), String> {
    if !enabled(&app) {
        return Err("This build of Pierside doesn't update itself".into());
    }
    let Some(update) = updater(&app)?.check().await.map_err(|e| e.to_string())? else {
        return Err("No newer version of the app was found".into());
    };
    let mut downloaded: u64 = 0;
    let progress = app.clone();
    let package = update
        .download(
            move |chunk, total| {
                downloaded += chunk as u64;
                let _ = progress.emit("update-progress", Progress { downloaded, total });
            },
            || {},
        )
        .await
        .map_err(|e| e.to_string())?;
    let _ = tauri::async_runtime::spawn_blocking(|| std::thread::sleep(FULL_BAR)).await;
    update.install(package).map_err(|e| refused(e.to_string(), STOPPED.load(Ordering::SeqCst), || app.request_restart()))?;
    app.restart();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn who_updates_itself() {
        assert!(!updatable("0.0.0", false, false), "development builds never");
        assert!(updatable("1.6.0", false, false), "Windows release");
        assert!(updatable("1.6.0", true, true), "Linux AppImage");
        assert!(!updatable("1.6.0", false, true), "Linux .deb: by package");
    }

    #[test]
    fn a_refused_installer_starts_the_app_again() {
        let mut restarts = 0;
        assert_eq!(refused("the download failed".into(), false, || restarts += 1), "the download failed");
        read_error();
        assert_eq!((restarts, take_error()), (0, None), "the app still runs: the page says it");
        refused("Access is denied. (os error 5)".into(), true, || restarts += 1);
        read_error();
        assert_eq!(restarts, 1);
        assert_eq!(take_error().as_deref(), Some("Access is denied. (os error 5)"));
        read_error();
        assert_eq!(take_error(), None, "said once");
        std::env::remove_var(crate::autostart::REOPENED);
    }

    /// Each package is signed for one version (.github/scripts/sign-updates.sh), and the app insists on it: a changed
    /// latest.json can't offer an old installer, properly signed once, as a new version.
    #[test]
    fn an_update_must_be_signed_for_its_version() {
        let conf: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let updater: tauri_plugin_updater::Config = serde_json::from_value(conf["plugins"]["updater"].clone()).unwrap();
        assert!(updater.require_signed_version);
    }
}
