//! The docker CLI for terminals (docker.exe, with compose and buildx in `cli-plugins`), downloaded on
//! demand like Pierside's own engine: a release asset built from the same sources as the engine's
//! CLI (app/engine, stage windows-cli), its URL / sha256 / version / size baked in at build
//! (PIERSIDE_CLI_*; development: PIERSIDE_CLI_ARCHIVE, a local file). Fetched in the background once
//! the own engine runs and the user has no docker CLI of their own, updated when a build carries
//! another version, kept in `%LOCALAPPDATA%\<identifier>\docker-cli`.
//!
//! Like Docker Desktop's, it is on the user's PATH: appended to HKCU's Path, so a docker.exe already
//! there (Docker Desktop, Rancher Desktop) still comes first. The CLI doesn't look for plugins next
//! to docker.exe; the plugin folder goes into config.json's `cliPluginsExtraDirs` (as Rancher Desktop
//! does with its own) only while no other compose plugin is found, so it never stands in front of the
//! user's own. An uninstall (`--uninstall-cleanup`, from the NSIS hook) takes all of it back, with
//! the docker context and the folder.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};

use crate::own_engine::{self, Source};

/// tauri.conf.json `identifier`: the app's local data folder, known before Tauri runs (uninstall).
const IDENTIFIER: &str = "dev.pierside.desktop";

fn base() -> Option<PathBuf> {
    if !cfg!(windows) {
        return None;
    }
    std::env::var_os("LOCALAPPDATA").map(|d| Path::new(&d).join(IDENTIFIER))
}

/// Where the CLI is (or goes).
pub fn dir() -> Option<PathBuf> {
    base().map(|b| b.join("docker-cli"))
}

pub fn installed_docker() -> Option<PathBuf> {
    dir().map(|d| d.join("docker.exe")).filter(|p| p.is_file())
}

/// The CLI this build fetches.
#[derive(Debug, Clone)]
pub struct Archive {
    pub version: String,
    pub sha256: String,
    pub bytes: Option<u64>,
    pub source: Source,
}

pub fn archive() -> Option<Archive> {
    static A: OnceLock<Option<Archive>> = OnceLock::new();
    A.get_or_init(|| {
        if !cfg!(windows) {
            return None;
        }
        if let Some(p) = std::env::var_os("PIERSIDE_CLI_ARCHIVE").map(PathBuf::from).filter(|p| p.is_file()) {
            let name = p.file_name().unwrap_or_default().to_string_lossy().into_owned();
            let version = name.strip_prefix("pierside-docker-cli-").and_then(|n| n.strip_suffix("-windows-x86_64.tar.gz")).unwrap_or("dev").to_string();
            return Some(Archive { version, sha256: own_engine::sha256_file(&p).ok()?, bytes: std::fs::metadata(&p).ok().map(|m| m.len()), source: Source::File(p) });
        }
        let url = option_env!("PIERSIDE_CLI_URL").filter(|u| !u.is_empty())?;
        let sha256 = option_env!("PIERSIDE_CLI_SHA256").filter(|s| s.len() == 64)?;
        Some(Archive {
            version: option_env!("PIERSIDE_CLI_VERSION").unwrap_or("").to_string(),
            sha256: sha256.to_ascii_lowercase(),
            bytes: option_env!("PIERSIDE_CLI_SIZE").and_then(|s| s.parse().ok()),
            source: Source::Url(url.to_string()),
        })
    })
    .clone()
}

/// What is installed (`docker-cli.json` next to the folder).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Installed {
    version: String,
    sha256: String,
}

fn record_file() -> Option<PathBuf> {
    base().map(|b| b.join("docker-cli.json"))
}

fn read_installed() -> Option<Installed> {
    std::fs::read(record_file()?).ok().and_then(|b| serde_json::from_slice(&b).ok())
}

fn up_to_date(i: &Installed, a: &Archive) -> bool {
    match a.source {
        Source::File(_) => i.sha256 == a.sha256,
        Source::Url(_) => i.version == a.version,
    }
}

/// The download as the settings dialog shows it.
#[derive(Debug, Clone, Serialize)]
#[serde(tag = "state", rename_all = "camelCase")]
pub enum State {
    /// Nothing downloaded (this build may have nothing to download: `available`; `bytes`: its size).
    Absent { available: bool, bytes: Option<u64> },
    Installed { version: String },
    Downloading { detail: Option<String>, fraction: Option<f32> },
    Failed { reason: String },
}

static BUSY: AtomicBool = AtomicBool::new(false);
static PROGRESS: Mutex<Option<State>> = Mutex::new(None);

fn set_progress(s: Option<State>) {
    *PROGRESS.lock().unwrap() = s;
}

pub fn state() -> State {
    if let Some(s) = PROGRESS.lock().unwrap().clone() {
        return s;
    }
    match (installed_docker(), read_installed()) {
        (Some(_), Some(i)) => State::Installed { version: i.version },
        (Some(_), None) => State::Installed { version: String::new() },
        _ => State::Absent { available: archive().is_some(), bytes: archive().and_then(|a| a.bytes) },
    }
}

/// Bring the CLI to this build's version: always when one is installed already (an update), and
/// when `wanted` (the own engine runs and the user has no CLI of their own, or the user asked).
/// Then the PATH entry and the plugin folder. true: a CLI is there now. Blocking; run off the main
/// thread. Only one at a time (a second call returns at once).
pub fn ensure(wanted: bool) -> Result<bool, String> {
    let installed = read_installed().filter(|_| installed_docker().is_some());
    let archive = archive();
    let current = match (&installed, &archive) {
        (Some(i), Some(a)) => up_to_date(i, a),
        (Some(_), None) => true, // this build has none to offer: keep what is there
        (None, _) => false,
    };
    if !current && (installed.is_some() || wanted) {
        if let Some(a) = &archive {
            if BUSY.swap(true, Ordering::SeqCst) {
                return Ok(false);
            }
            let done = fetch(a);
            BUSY.store(false, Ordering::SeqCst);
            match done {
                Ok(()) => set_progress(None),
                Err(e) => {
                    set_progress(Some(State::Failed { reason: e.clone() }));
                    // An update that failed leaves the old one working.
                    if installed.is_none() {
                        return Err(e);
                    }
                }
            }
        }
    }
    if installed_docker().is_none() {
        return Ok(false);
    }
    publish();
    Ok(true)
}

fn fetch(a: &Archive) -> Result<(), String> {
    let base = base().ok_or("no local app data folder")?;
    let target = dir().ok_or("no local app data folder")?;
    std::fs::create_dir_all(&base).map_err(|e| format!("{}: {e}", base.display()))?;
    set_progress(Some(State::Downloading { detail: None, fraction: Some(0.0) }));
    let (file, downloaded) = match &a.source {
        Source::File(p) => (p.clone(), false),
        Source::Url(url) => {
            let report = |s: crate::backend::Step| set_progress(Some(State::Downloading { detail: s.detail, fraction: s.fraction }));
            let p = own_engine::download(url, &a.sha256, &base, "docker-cli.tar.gz", "Downloading the docker CLI", &report, &|| false)?;
            (p, true)
        }
    };
    set_progress(Some(State::Downloading { detail: Some("Unpacking".into()), fraction: None }));
    let done = unpack(&file, &base, &target);
    if downloaded {
        let _ = std::fs::remove_file(&file);
    }
    done?;
    let rec = Installed { version: a.version.clone(), sha256: a.sha256.clone() };
    let f = record_file().ok_or("no local app data folder")?;
    std::fs::write(&f, serde_json::to_vec_pretty(&rec).map_err(|e| e.to_string())?).map_err(|e| format!("{}: {e}", f.display()))
}

/// Windows' own tar (bsdtar, in System32 since Windows 10 1803) into a new folder, then put in place
/// of the old one. Windows lets a folder with a running docker.exe be renamed (verified), so the old one
/// waits in docker-cli.old until the next swap; while that one can't be removed either, the update waits.
fn unpack(archive: &Path, base: &Path, target: &Path) -> Result<(), String> {
    let fresh = base.join("docker-cli.new");
    let _ = std::fs::remove_dir_all(&fresh);
    std::fs::create_dir_all(&fresh).map_err(|e| format!("{}: {e}", fresh.display()))?;
    let tar = std::env::var_os("SystemRoot").map(|r| Path::new(&r).join(r"System32\tar.exe")).filter(|p| p.is_file()).ok_or("Windows' tar.exe wasn't found")?;
    let mut cmd = std::process::Command::new(tar);
    cmd.arg("-xzf").arg(archive).arg("-C").arg(&fresh);
    let out = crate::docker::run_program(cmd, std::time::Duration::from_secs(300));
    if !out.ok() || !fresh.join("docker.exe").is_file() {
        let _ = std::fs::remove_dir_all(&fresh);
        return Err(format!("The docker CLI couldn't be unpacked: {}", out.problem()));
    }
    let old = base.join("docker-cli.old");
    let _ = std::fs::remove_dir_all(&old);
    if target.exists() {
        if let Err(e) = std::fs::rename(target, &old) {
            let _ = std::fs::remove_dir_all(&fresh);
            return Err(format!("The docker CLI is in use (a terminal running docker?), so it is updated at the next start: {e}"));
        }
    }
    put_in_place(&fresh, target, &old)
}

/// `fresh` becomes `target`; when that fails, the one there before (moved to `old`) comes back.
fn put_in_place(fresh: &Path, target: &Path, old: &Path) -> Result<(), String> {
    if let Err(e) = std::fs::rename(fresh, target) {
        if old.exists() {
            let _ = std::fs::rename(old, target);
        }
        let _ = std::fs::remove_dir_all(fresh);
        return Err(format!("{}: {e}", target.display()));
    }
    let _ = std::fs::remove_dir_all(old);
    Ok(())
}

/// The same folder, as Windows compares paths: case, `/` and a trailing separator don't matter.
pub fn same_dir(a: &Path, b: &Path) -> bool {
    norm(&a.to_string_lossy()) == norm(&b.to_string_lossy())
}

fn norm(s: &str) -> String {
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

/// config.json with `dir` added to (`add`) or taken out of `cliPluginsExtraDirs`, every other field
/// kept; None when nothing changes. A missing file is an empty object; a file that isn't a JSON
/// object is never touched (Err).
pub fn config_with_plugins_dir(text: Option<&[u8]>, dir: &str, add: bool) -> Result<Option<String>, String> {
    let mut v: serde_json::Value = match text {
        Some(t) if !t.iter().all(u8::is_ascii_whitespace) => serde_json::from_slice(t).map_err(|e| format!("config.json isn't valid JSON: {e}"))?,
        _ => serde_json::json!({}),
    };
    let obj = v.as_object_mut().ok_or("config.json isn't a JSON object")?;
    let dirs: Vec<String> = match obj.get("cliPluginsExtraDirs") {
        None | Some(serde_json::Value::Null) => Vec::new(),
        Some(serde_json::Value::Array(a)) => a.iter().filter_map(|x| x.as_str().map(String::from)).collect(),
        Some(_) => return Err("config.json's cliPluginsExtraDirs isn't a list".into()),
    };
    let has = dirs.iter().any(|d| norm(d) == norm(dir));
    let next: Vec<String> = match (add, has) {
        (true, false) => dirs.into_iter().chain(std::iter::once(dir.to_string())).collect(),
        (false, true) => dirs.into_iter().filter(|d| norm(d) != norm(dir)).collect(),
        _ => return Ok(None),
    };
    if next.is_empty() {
        obj.remove("cliPluginsExtraDirs");
    } else {
        obj.insert("cliPluginsExtraDirs".into(), serde_json::json!(next));
    }
    // Tabs, as the docker CLI writes the file itself.
    let mut out = Vec::new();
    let fmt = serde_json::ser::PrettyFormatter::with_indent(b"\t");
    let mut ser = serde_json::Serializer::with_formatter(&mut out, fmt);
    serde::Serialize::serialize(&v, &mut ser).map_err(|e| e.to_string())?;
    Ok(Some(String::from_utf8(out).map_err(|e| e.to_string())?))
}

/// Folders where the docker CLI finds plugins besides cliPluginsExtraDirs (Windows).
fn other_plugin_dirs() -> Vec<PathBuf> {
    let mut v = Vec::new();
    if let Some(c) = crate::cli_context::config_dir() {
        v.push(c.join("cli-plugins"));
    }
    for var in ["ProgramData", "ProgramFiles"] {
        if let Some(p) = std::env::var_os(var) {
            v.push(Path::new(&p).join(r"Docker\cli-plugins"));
        }
    }
    if let Some(p) = std::env::var_os("ProgramFiles") {
        v.push(Path::new(&p).join(r"Docker\Docker\resources\cli-plugins"));
    }
    v
}

/// Whether a compose plugin other than ours would be found (config.json's other extra folders too).
fn other_compose(config: Option<&[u8]>, ours: &Path) -> bool {
    let mut dirs = other_plugin_dirs();
    if let Some(v) = config.and_then(|t| serde_json::from_slice::<serde_json::Value>(t).ok()) {
        if let Some(a) = v.get("cliPluginsExtraDirs").and_then(|a| a.as_array()) {
            dirs.extend(a.iter().filter_map(|x| x.as_str()).map(PathBuf::from).filter(|d| !same_dir(d, ours)));
        }
    }
    dirs.iter().any(|d| d.join("docker-compose.exe").is_file())
}

fn write_config(file: &Path, text: &str) -> Result<(), String> {
    if let Some(dir) = file.parent() {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    let tmp = file.with_extension("json.pierside-part");
    std::fs::write(&tmp, text).and_then(|()| std::fs::rename(&tmp, file)).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        e.to_string()
    })
}

/// config.json's bytes; None only when there is no such file. Any other failure (another program has it
/// open, a network home that hiccups) is an error: taken as "missing", the whole file (logins, contexts)
/// would be replaced by one with our folder alone.
fn read_config(file: &Path) -> Result<Option<Vec<u8>>, String> {
    let read = || match std::fs::read(file) {
        Ok(b) => Ok(Some(b)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(format!("{} can't be read, so it stays as it is: {e}", file.display())),
    };
    // Empty: most likely another program is writing it anew right now.
    for _ in 0..5 {
        match read()? {
            Some(b) if b.iter().all(u8::is_ascii_whitespace) => std::thread::sleep(std::time::Duration::from_millis(100)),
            other => return Ok(other),
        }
    }
    read()
}

/// config.json (or another JSON file of the CLI) changed by `f` (None: unchanged). Changed by someone else meanwhile: done again on that.
pub(crate) fn change_config(file: &Path, f: impl Fn(Option<&[u8]>) -> Result<Option<String>, String>) -> Result<(), String> {
    for _ in 0..5 {
        let text = read_config(file)?;
        let Some(next) = f(text.as_deref())? else { return Ok(()) };
        if read_config(file)? == text {
            return write_config(file, &next);
        }
    }
    Err(format!("{} keeps changing, so it stays as it is", file.display()))
}

/// Our plugin folder in config.json while no other compose plugin is there, out of it once there is.
fn sync_plugins_dir(ours: &Path) -> Result<(), String> {
    let Some(file) = crate::cli_context::config_dir().map(|d| d.join("config.json")) else { return Ok(()) };
    change_config(&file, |text| config_with_plugins_dir(text, &ours.to_string_lossy(), !other_compose(text, ours)))
}

/// The installed CLI on the user's PATH and its plugins found (failures only logged).
fn publish() {
    let Some(dir) = dir() else { return };
    #[cfg(windows)]
    if let Err(e) = imp::change_path(|p| path_with(p, &dir.to_string_lossy())) {
        eprintln!("PATH: {e}");
    }
    let plugins = dir.join("cli-plugins");
    if plugins.is_dir() {
        if let Err(e) = sync_plugins_dir(&plugins) {
            eprintln!("docker config.json: {e}");
        }
    }
}

/// `pierside-app --uninstall-cleanup` (the NSIS hook, before the files go; never on an update): the
/// docker context, the PATH entry, the plugin folder in config.json (each only when it is ours) and
/// the downloaded CLI.
pub fn uninstall_cleanup() {
    crate::cli_context::forget();
    let Some(dir) = dir() else { return };
    #[cfg(windows)]
    if let Err(e) = imp::change_path(|p| path_without(p, &dir.to_string_lossy())) {
        eprintln!("PATH: {e}");
    }
    if let Some(file) = crate::cli_context::config_dir().map(|d| d.join("config.json")) {
        if let Err(e) = change_config(&file, |text| config_with_plugins_dir(text, &dir.join("cli-plugins").to_string_lossy(), false)) {
            eprintln!("docker config.json: {e}");
        }
    }
    let _ = std::fs::remove_dir_all(&dir);
    if let Some(f) = record_file() {
        let _ = std::fs::remove_file(f);
    }
}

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
    fn a_failed_swap_puts_the_old_cli_back() {
        let base = std::env::temp_dir().join(format!("pierside-swap-{}", std::process::id()));
        let (fresh, target, old) = (base.join("new"), base.join("cli"), base.join("old"));
        for (d, v) in [(&fresh, "2"), (&old, "1")] {
            std::fs::create_dir_all(d).unwrap();
            std::fs::write(d.join("docker.exe"), v).unwrap();
        }
        // The new one can't be moved (here: it is gone): the one before works on.
        std::fs::remove_dir_all(&fresh).unwrap();
        assert!(put_in_place(&fresh, &target, &old).is_err());
        assert_eq!(std::fs::read_to_string(target.join("docker.exe")).unwrap(), "1");
        // And a swap that works.
        std::fs::rename(&target, &old).unwrap();
        std::fs::create_dir_all(&fresh).unwrap();
        std::fs::write(fresh.join("docker.exe"), "2").unwrap();
        put_in_place(&fresh, &target, &old).unwrap();
        assert_eq!(std::fs::read_to_string(target.join("docker.exe")).unwrap(), "2");
        assert!(!old.exists() && !fresh.exists());
        std::fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn path_append_and_remove() {
        assert_eq!(path_with("", DIR).as_deref(), Some(DIR));
        assert_eq!(path_with(r"C:\a;C:\b", DIR), Some(format!(r"C:\a;C:\b;{DIR}")));
        assert_eq!(path_with(r"C:\a;", DIR), Some(format!(r"C:\a;{DIR}")), "trailing ;");
        assert_eq!(path_with(&format!(r"C:\a;{}\", DIR.to_uppercase()), DIR), None, "there already (case, trailing \\)");
        assert_eq!(path_without(&format!(r"C:\a;{DIR};C:\b"), DIR).as_deref(), Some(r"C:\a;C:\b"));
        assert_eq!(path_without(&format!("{DIR};"), DIR).as_deref(), Some(""));
        assert_eq!(path_without(r"C:\a;C:\b", DIR), None);
        assert!(same_dir(Path::new(r"c:/users/u/appdata/local/dev.pierside.desktop/docker-cli/"), Path::new(DIR)));
    }

    #[test]
    fn plugin_folder_in_config() {
        let plugins = r"C:\P\docker-cli\cli-plugins";
        let rd = r"C:\Program Files\Rancher Desktop\resources\resources\win32\docker-cli-plugins";
        let cfg = format!(r#"{{"auths":{{}},"credsStore":"wincred","cliPluginsExtraDirs":[{}]}}"#, serde_json::json!(rd));
        let added = config_with_plugins_dir(Some(cfg.as_bytes()), plugins, true).unwrap().unwrap();
        let v: serde_json::Value = serde_json::from_str(&added).unwrap();
        assert_eq!(v["credsStore"], "wincred", "other fields kept");
        assert_eq!(v["cliPluginsExtraDirs"], serde_json::json!([rd, plugins]), "appended after the others");
        assert!(added.contains("\n\t\""), "tabs, as the CLI writes it");
        assert_eq!(config_with_plugins_dir(Some(added.as_bytes()), &plugins.to_lowercase(), true).unwrap(), None, "there already");
        let removed = config_with_plugins_dir(Some(added.as_bytes()), plugins, false).unwrap().unwrap();
        let v: serde_json::Value = serde_json::from_str(&removed).unwrap();
        assert_eq!(v["cliPluginsExtraDirs"], serde_json::json!([rd]));
        // Only ours: the key goes with it.
        let only = config_with_plugins_dir(None, plugins, true).unwrap().unwrap();
        let gone = config_with_plugins_dir(Some(only.as_bytes()), plugins, false).unwrap().unwrap();
        assert_eq!(serde_json::from_str::<serde_json::Value>(&gone).unwrap(), serde_json::json!({}));
        assert_eq!(config_with_plugins_dir(Some(b"  "), plugins, false).unwrap(), None, "empty file, nothing to take out");
        assert!(config_with_plugins_dir(Some(b"[1]"), plugins, true).is_err());
        assert!(config_with_plugins_dir(Some(br#"{"cliPluginsExtraDirs":"x"}"#), plugins, true).is_err());
    }

    #[test]
    fn config_that_cannot_be_read_stays() {
        let d = std::env::temp_dir().join(format!("pierside-config-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        let file = d.join("config.json");
        let add = |t: Option<&[u8]>| config_with_plugins_dir(t, r"C:\P\cli-plugins", true);
        // Not there: a new one.
        change_config(&file, add).unwrap();
        assert!(std::fs::read_to_string(&file).unwrap().contains("cli-plugins"));
        // A read that fails for another reason (here: a folder of that name) is no missing file.
        let odd = d.join("odd.json");
        std::fs::create_dir(&odd).unwrap();
        assert!(change_config(&odd, add).unwrap_err().contains("stays as it is"));
        let full = r#"{"auths":{"r.example":{"auth":"eDp5"}},"credsStore":"wincred"}"#;
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            std::fs::write(&file, full).unwrap();
            let held = std::fs::OpenOptions::new().read(true).share_mode(0).open(&file).unwrap(); // as a backup tool may
            assert!(change_config(&file, add).unwrap_err().contains("stays as it is"));
            drop(held);
            assert_eq!(std::fs::read_to_string(&file).unwrap(), full);
        }
        // Empty while another program writes it anew: waited for.
        std::fs::write(&file, "").unwrap();
        let (f, t) = (file.clone(), full.to_string());
        let writer = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(150));
            std::fs::write(f, t).unwrap();
        });
        change_config(&file, add).unwrap();
        writer.join().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap();
        assert_eq!((v["credsStore"].as_str(), v["cliPluginsExtraDirs"].as_array().map(Vec::len)), (Some("wincred"), Some(1)));
        // Changed by another program between the read and the write: both changes are there.
        std::fs::write(&file, full).unwrap();
        let first = std::cell::Cell::new(true);
        change_config(&file, |t| {
            if first.replace(false) {
                std::fs::write(&file, r#"{"currentContext":"new"}"#).unwrap();
            }
            add(t)
        })
        .unwrap();
        let v: serde_json::Value = serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap();
        assert_eq!((v["currentContext"].as_str(), v.get("auths")), (Some("new"), None));
        assert!(!d.join("config.json.pierside-part").exists());
        let _ = std::fs::remove_dir_all(&d);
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

    /// Live, Windows: the archive from make.ps1 engine-cli unpacked into a temp LOCALAPPDATA, twice (the
    /// second replaces the first), and the old one kept while its docker.exe runs. The PATH and
    /// config.json aren't touched (fetch, not ensure).
    /// `PIERSIDE_TEST_CLI_ARCHIVE=<…tar.gz> cargo test live_cli_fetch -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn live_cli_fetch() {
        let file = PathBuf::from(std::env::var("PIERSIDE_TEST_CLI_ARCHIVE").expect("PIERSIDE_TEST_CLI_ARCHIVE"));
        let tmp = std::env::temp_dir().join(format!("pierside-cli-fetch-{}", std::process::id()));
        std::env::set_var("LOCALAPPDATA", &tmp);
        let a = Archive { version: "t".into(), sha256: own_engine::sha256_file(&file).unwrap(), bytes: None, source: Source::File(file) };
        fetch(&a).unwrap();
        let docker = installed_docker().expect("docker.exe");
        assert!(dir().unwrap().join(r"cli-plugins\docker-compose.exe").is_file());
        assert!(dir().unwrap().join("LICENSES.txt").is_file());
        assert_eq!(read_installed().unwrap().version, "t");
        let v = crate::docker::run_program(
            {
                let mut c = std::process::Command::new(&docker);
                c.args(["version", "--format", "{{.Client.Version}}"]);
                c
            },
            std::time::Duration::from_secs(30),
        );
        println!("client {}", v.stdout.trim());
        assert!(!v.stdout.trim().is_empty());
        // In use (waits for its stdin): the folder is renamed anyway, the old one stays as docker-cli.old.
        let mut busy = std::process::Command::new(&docker).args(["login", "-u", "x", "--password-stdin", "pierside.invalid"]).stdin(std::process::Stdio::piped()).spawn().unwrap();
        std::thread::sleep(std::time::Duration::from_millis(300));
        let held = busy.try_wait().unwrap().is_none();
        let r = fetch(&a);
        let _ = busy.kill();
        let _ = busy.wait();
        assert!(held);
        r.unwrap();
        assert!(installed_docker().is_some());
        fetch(&a).unwrap();
        assert!(installed_docker().is_some(), "replaced");
        assert!(!tmp.join(IDENTIFIER).join("docker-cli.new").exists() && !tmp.join(IDENTIFIER).join("docker-cli.old").exists());
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn versions() {
        let a = Archive { version: "abc".into(), sha256: "1".repeat(64), bytes: None, source: Source::Url("u".into()) };
        assert!(up_to_date(&Installed { version: "abc".into(), sha256: "2".repeat(64) }, &a), "a release: by version");
        assert!(!up_to_date(&Installed { version: "abd".into(), sha256: "1".repeat(64) }, &a));
        let f = Archive { source: Source::File(PathBuf::from("x")), ..a };
        assert!(!up_to_date(&Installed { version: "abc".into(), sha256: "2".repeat(64) }, &f), "a local file: by content");
    }
}
