//! The user's PATH on Windows (HKCU\Environment\Path): the folder of the downloaded docker CLI
//! (cli_download.rs) and of the `pierside` command (`install_command`) are appended to it, so whatever
//! is there already comes first, and taken out by the uninstaller.

/// A folder as it is compared: any case, either slash, quoted or with a slash at its end.
pub fn norm(s: &str) -> String {
    s.trim().trim_matches('"').replace('/', "\\").trim_end_matches('\\').to_lowercase()
}

/// `path` with `dir` appended; None when it is there already.
pub fn path_with(path: &str, dir: &str) -> Option<String> {
    if path.split(';').any(|e| norm(e) == norm(dir)) {
        return None;
    }
    let base = path.trim_end_matches(';');
    Some(if base.is_empty() { dir.to_string() } else { format!("{base};{dir}") })
}

/// `path` without `dir`; None when it isn't there.
pub fn path_without(path: &str, dir: &str) -> Option<String> {
    if !path.split(';').any(|e| norm(e) == norm(dir)) {
        return None;
    }
    Some(path.split(';').filter(|e| !e.is_empty() && norm(e) != norm(dir)).collect::<Vec<_>>().join(";"))
}

/// The folder of the `pierside` command: `bin` beside the app, where the installer put it
/// (tauri.windows.conf.json). None: this build has none there (development).
#[cfg(windows)]
fn command_dir() -> Option<std::path::PathBuf> {
    let dir = std::env::current_exe().ok()?.parent()?.join("bin");
    dir.join("pierside.exe").is_file().then_some(dir)
}

/// Where it is noted that this folder was put on the PATH: a user who takes it out again keeps it out.
#[cfg(windows)]
fn command_note() -> Option<std::path::PathBuf> {
    crate::cli_download::base().map(|b| b.join("command-on-path.txt"))
}

/// Whether the installer still has to put `dir` on the PATH: once per folder, not at every update.
fn first_time(note: Option<&str>, dir: &str) -> bool {
    note.is_none_or(|n| norm(n) != norm(dir))
}

/// `pierside-app --install-command` (the NSIS hook after the files are there, also on an update): the
/// `pierside` command on the user's PATH.
pub fn install_command() {
    #[cfg(windows)]
    if let Some(dir) = command_dir() {
        let dir = dir.to_string_lossy();
        let note = command_note();
        if !first_time(note.as_deref().and_then(|n| std::fs::read_to_string(n).ok()).as_deref(), &dir) {
            return;
        }
        if let Err(e) = change_path(|p| path_with(p, &dir)) {
            eprintln!("PATH: {e}");
            return;
        }
        if let Some(n) = note {
            let _ = n.parent().map(std::fs::create_dir_all);
            let _ = std::fs::write(n, dir.as_bytes());
        }
    }
}

/// And off it again (`--uninstall-cleanup`).
pub fn remove_command() {
    #[cfg(windows)]
    if let Some(dir) = command_dir() {
        if let Err(e) = change_path(|p| path_without(p, &dir.to_string_lossy())) {
            eprintln!("PATH: {e}");
        }
    }
    #[cfg(windows)]
    if let Some(n) = command_note() {
        let _ = std::fs::remove_file(n);
    }
}

#[cfg(windows)]
pub use imp::change_path;

#[cfg(windows)]
mod imp {
    use winreg::enums::{RegType, HKEY_CURRENT_USER, KEY_READ, KEY_WRITE};
    use winreg::{RegKey, RegValue};

    fn decode(bytes: &[u8]) -> String {
        let units: Vec<u16> = bytes.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
        let end = units.iter().position(|&u| u == 0).unwrap_or(units.len());
        String::from_utf16_lossy(&units[..end])
    }

    fn encode(s: &str) -> Vec<u8> {
        s.encode_utf16().chain(std::iter::once(0)).flat_map(u16::to_le_bytes).collect()
    }

    /// The user's Path as read from the registry: its text and type. Only a value that isn't there counts as
    /// empty; one that can't be read, or isn't text, must not be replaced by our folder alone.
    pub fn path_value(read: std::io::Result<RegValue>) -> Result<(String, RegType), String> {
        match read {
            Ok(v) if matches!(v.vtype, RegType::REG_SZ | RegType::REG_EXPAND_SZ) => Ok((decode(&v.bytes), v.vtype)),
            Ok(v) => Err(format!("the user's Path isn't text ({:?}), so it stays as it is", v.vtype)),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok((String::new(), RegType::REG_EXPAND_SZ)),
            Err(e) => Err(format!("the user's Path can't be read, so it stays as it is: {e}")),
        }
    }

    /// HKCU\Environment\Path changed by `f` (None: unchanged), its type kept (REG_EXPAND_SZ for a new
    /// one), then running programs told (Explorer, so new terminals get it).
    pub fn change_path(f: impl Fn(&str) -> Option<String>) -> Result<(), String> {
        let env = RegKey::predef(HKEY_CURRENT_USER).open_subkey_with_flags("Environment", KEY_READ | KEY_WRITE).map_err(|e| e.to_string())?;
        let (current, vtype) = path_value(env.get_raw_value("Path"))?;
        let Some(next) = f(&current) else { return Ok(()) };
        env.set_raw_value("Path", &RegValue { bytes: encode(&next).into(), vtype }).map_err(|e| e.to_string())?;
        broadcast();
        Ok(())
    }

    fn broadcast() {
        use windows_sys::Win32::UI::WindowsAndMessaging::{SendMessageTimeoutW, HWND_BROADCAST, SMTO_ABORTIFHUNG, WM_SETTINGCHANGE};
        let what: Vec<u16> = "Environment".encode_utf16().chain(std::iter::once(0)).collect();
        let mut result = 0usize;
        unsafe {
            SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, what.as_ptr() as isize, SMTO_ABORTIFHUNG, 5000, &mut result);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DIR: &str = r"C:\Users\u\AppData\Local\dev.pierside.desktop\docker-cli";

    #[test]
    fn path_append_and_remove() {
        assert_eq!(path_with("", DIR).as_deref(), Some(DIR));
        assert_eq!(path_with(r"C:\a;C:\b", DIR), Some(format!(r"C:\a;C:\b;{DIR}")));
        assert_eq!(path_with(r"C:\a;", DIR), Some(format!(r"C:\a;{DIR}")), "trailing ;");
        assert_eq!(path_with(&format!(r"C:\a;{}\", DIR.to_uppercase()), DIR), None, "there already (case, trailing \\)");
        assert_eq!(path_without(&format!(r"C:\a;{DIR};C:\b"), DIR).as_deref(), Some(r"C:\a;C:\b"));
        assert_eq!(path_without(&format!("{DIR};"), DIR).as_deref(), Some(""));
        assert_eq!(path_without(r"C:\a;C:\b", DIR), None);
    }

    #[test]
    fn the_command_goes_on_the_path_once() {
        assert!(first_time(None, r"C:\P\bin"));
        assert!(!first_time(Some("c:/p/bin/\n"), r"C:\P\bin"), "an update: taken out by the user, or still there");
        assert!(first_time(Some(r"C:\P\bin"), r"D:\P\bin"), "installed elsewhere");
    }

    #[cfg(windows)]
    #[test]
    fn path_that_cannot_be_read_stays() {
        use std::io::{Error, ErrorKind};
        use winreg::{enums::RegType, RegValue};
        assert_eq!(imp::path_value(Err(Error::from(ErrorKind::NotFound))).unwrap().0, "");
        assert!(imp::path_value(Err(Error::from(ErrorKind::PermissionDenied))).is_err());
        assert!(imp::path_value(Ok(RegValue { bytes: vec![1u8, 0, 0, 0].into(), vtype: RegType::REG_DWORD })).is_err());
        let text = RegValue { bytes: vec![b'C', 0, b':', 0, 0, 0].into(), vtype: RegType::REG_SZ };
        assert_eq!(imp::path_value(Ok(text)).unwrap(), ("C:".to_string(), RegType::REG_SZ));
    }
}
