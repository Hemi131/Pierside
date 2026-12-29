fn main() {
    // bundle.resources names licenses/, which app/licenses.py fills (gitignored). Tauri refuses a
    // missing resource folder, so a fresh checkout's `cargo test` / `cargo check` would fail without it.
    let _ = std::fs::create_dir_all("licenses");
    // Our own commands get permissions (allow-<name>) so the capabilities grant them per page:
    // the start screen gets start / status, the backend's UI page the rest. Without an app manifest
    // they'd be open to every page in the window.
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(
            tauri_build::AppManifest::new().commands(&[
                "start",
                "status",
                "start_engine",
                "start_installed",
                "contexts",
                "choosing",
                "backend_logs",
                "use_context",
                "use_wsl",
                "use_own_engine",
                "install_wsl",
                "own_engine_status",
                "own_engine_remove",
                "own_engine_settings",
                "own_engine_settings_apply",
                "own_engine_settings_undo",
                "own_engine_compact",
                "own_engine_take_result",
                "own_engine_open_wslconfig",
                "cli_context_status",
                "cli_context_set",
                "cli_context_use",
                "cli_context_answered",
                "cli_download",
                "choose_context",
                "app_engine",
                "reconnect",
                "docker_cli",
                "docker_cli_kill",
                "run_host_binary",
                "notifications_available",
                "app_licenses",
                "update_check",
                "update_install",
                "update_take_error",
                "app_notices",
                "unsaved_work",
                "autostart_get",
                "autostart_set",
                "close_behavior_get",
                "close_behavior_set",
                "window_theme",
                "saved_theme",
            ]),
        ),
    )
    .expect("tauri build");
}
