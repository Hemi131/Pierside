//! No code: the Windows app depends on this crate only to switch on Tauri's `tray-icon` feature (tray.rs).
//!
//! The Tauri CLI adds up the features of every `tauri` entry in the app's Cargo.toml, those under
//! `cfg(windows)` too, so with the feature there it looks for an appindicator library on Linux (and
//! would put it into the AppImage). Cargo itself keeps the feature to Windows either way.
