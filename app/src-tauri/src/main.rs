// No console window next to the app in release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    // The uninstaller's clean-up (nsis/hooks.nsh): before Tauri, so the single-instance plugin
    // doesn't hand it to a running window.
    if std::env::args().nth(1).as_deref() == Some("--uninstall-cleanup") {
        pierside_app_lib::uninstall_cleanup();
        return;
    }
    // The installer: the `pierside` command (bin\pierside.exe) on the user's PATH.
    if std::env::args().nth(1).as_deref() == Some("--install-command") {
        pierside_app_lib::install_command();
        return;
    }
    pierside_app_lib::run();
}
