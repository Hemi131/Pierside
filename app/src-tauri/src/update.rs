//! Updates of the app itself (tauri-plugin-updater): the release's latest.json on the public repo,
//! signed with the updater key (tauri.conf.json `plugins.updater.pubkey`). The shell never asks on
//! its own: the UI calls `check` only when the backend's release check (which the user can switch
//! off) already says there is a newer version. After an update the backend follows on the next
//! start: the new version wants its own image, so backend::ensure pulls it and recreates the container.

use serde::Serialize;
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

fn updater<R: Runtime>(app: &AppHandle<R>) -> Result<Updater, String> {
    // On Windows the installer's start ends this process without RunEvent::Exit, so what that does
    // (stopping Pierside's own engine cleanly) happens here; then what the plugin's own hook does.
    let exiting = app.clone();
    let mut b = app.updater_builder().on_before_exit(move || {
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
    updatable(&version, std::env::var_os("APPIMAGE").is_some(), cfg!(target_os = "linux")) || std::env::var_os("PIERSIDE_UPDATE_URL").is_some()
}

pub async fn check<R: Runtime>(app: AppHandle<R>) -> Result<Option<Available>, String> {
    if !enabled(&app) {
        return Ok(None);
    }
    let update = updater(&app)?.check().await.map_err(|e| e.to_string())?;
    Ok(update.map(|u| Available { version: u.version.clone(), notes: u.body.clone() }))
}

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
    update
        .download_and_install(
            move |chunk, total| {
                downloaded += chunk as u64;
                let _ = progress.emit("update-progress", Progress { downloaded, total });
            },
            || {},
        )
        .await
        .map_err(|e| e.to_string())?;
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
}
