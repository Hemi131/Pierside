//! The docker context `pierside` (the endpoint is cli_pipe's named pipe), so the user's terminal can
//! use Pierside's own engine: `docker --context pierside ps`. Made by default once the own engine has
//! started (settings.json `cliContext`, About → Pierside's engine → Settings), never made the CLI's
//! current context unless the user presses for it (`use_ours`). A context of that name that points
//! elsewhere isn't ours: it is never changed or removed.
//!
//! It points at the pipe only while Pierside serves it (`follow`). The pipe's name is free the rest of
//! the time, another user of the computer could take it, and the CLI would send them registry logins and
//! build contexts. Then it points at a name of its own (`off_endpoint`): random, never served and written
//! only in the user's own file, so nobody can know it.

use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use crate::cli_pipe::{self, ENDPOINT};
use crate::docker::{self, Output};

pub const NAME: &str = "pierside";

const CLI: Duration = Duration::from_secs(20);

/// settings.json `cliContext` (default on): the pipe is served and the context kept.
static ENABLED: AtomicBool = AtomicBool::new(true);

pub fn set_enabled(on: bool) {
    ENABLED.store(on, Ordering::SeqCst);
}

pub fn enabled() -> bool {
    cfg!(windows) && ENABLED.load(Ordering::SeqCst)
}

/// What the context points at while the pipe isn't served: this and 32 random hex digits.
const OFF: &str = "npipe:////./pipe/pierside_engine_off_";

fn off_endpoint() -> String {
    let mut b = [0u8; 16];
    getrandom::fill(&mut b).expect("the system's random source");
    format!("{OFF}{}", b.iter().map(|x| format!("{x:02x}")).collect::<String>())
}

fn is_off(endpoint: &str) -> bool {
    let e = endpoint.trim().to_ascii_lowercase();
    e.strip_prefix(OFF).is_some_and(|r| r.len() == 32 && r.bytes().all(|b| b.is_ascii_hexdigit()))
}

pub fn is_our_endpoint(endpoint: &str) -> bool {
    endpoint.trim().eq_ignore_ascii_case(ENDPOINT) || is_off(endpoint)
}

/// The CLI's file of our context: contexts/meta/<sha256 of its name>/meta.json.
fn meta_file(config: &Path) -> PathBuf {
    use sha2::{Digest, Sha256};
    let id: String = Sha256::digest(NAME.as_bytes()).iter().map(|b| format!("{b:02x}")).collect();
    config.join("contexts").join("meta").join(id).join("meta.json")
}

/// The context's file pointing at the pipe (`served`) or at a name nobody has; None: it is that way
/// already, or the context isn't ours.
fn pointed(text: &[u8], served: bool) -> Option<String> {
    let mut v: serde_json::Value = serde_json::from_slice(text).ok()?;
    if v.get("Name")?.as_str()? != NAME {
        return None;
    }
    let host = v.get_mut("Endpoints")?.get_mut("docker")?.get_mut("Host")?;
    let now = host.as_str()?;
    if !is_our_endpoint(now) || is_off(now) != served {
        return None;
    }
    *host = if served { ENDPOINT.into() } else { off_endpoint().into() };
    Some(v.to_string())
}

fn follow_in(config: &Path, served: bool) -> Result<(), String> {
    crate::cli_download::change_config(&meta_file(config), |text| Ok(text.and_then(|t| pointed(t, served))))
}

/// The context points at the pipe while Pierside serves it, and nowhere otherwise. Writes the CLI's file
/// itself (`docker context update` does the same): it also has to work while Windows signs the user out,
/// when no new program starts.
pub fn follow(served: bool) {
    let Some(config) = config_dir() else { return };
    if let Err(e) = follow_in(&config, served && enabled()) {
        eprintln!("docker context {NAME}: {e}");
    }
}

/// The context of that name, as the CLI has it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Found {
    Missing,
    Ours,
    /// Someone else's context of the same name: its endpoint.
    Other(String),
}

pub fn found_from(out: &Output) -> Result<Found, String> {
    if out.ok() {
        let host = out.stdout.trim();
        return Ok(if is_our_endpoint(host) { Found::Ours } else { Found::Other(host.to_string()) });
    }
    let e = out.stderr.to_lowercase();
    if e.contains("not found") || e.contains("does not exist") {
        return Ok(Found::Missing);
    }
    Err(out.problem())
}

pub fn found(dk: &Path) -> Result<Found, String> {
    found_from(&docker::run_cli_default(dk, &["context", "inspect", NAME, "--format", "{{.Endpoints.docker.Host}}"], CLI))
}

fn taken(host: &str) -> String {
    format!("A docker context named \"{NAME}\" already exists and points to {host}; Pierside leaves it alone.")
}

/// Make the context unless it is there. Err: someone else's has the name, or the CLI failed.
pub fn ensure(dk: &Path) -> Result<(), String> {
    match found(dk)? {
        Found::Ours => {
            follow(cli_pipe::state() == cli_pipe::PipeState::Serving);
            Ok(())
        }
        Found::Other(host) => Err(taken(&host)),
        Found::Missing => {
            // Pointing nowhere first, then at the pipe if it is (still) served.
            let host = format!("host={}", off_endpoint());
            let out = docker::run_cli_default(dk, &["context", "create", NAME, "--description", "Pierside's own engine", "--docker", &host], CLI);
            if out.ok() {
                follow(cli_pipe::state() == cli_pipe::PipeState::Serving);
                Ok(())
            } else {
                Err(out.problem())
            }
        }
    }
}

/// Remove the context when it is ours (`-f`: also when it is the CLI's current, which then goes back
/// to `default`).
pub fn remove(dk: &Path) -> Result<(), String> {
    if found(dk)? != Found::Ours {
        return Ok(());
    }
    let out = docker::run_cli_default(dk, &["context", "rm", "-f", NAME], CLI);
    if out.ok() {
        Ok(())
    } else {
        Err(out.problem())
    }
}

/// `remove` with whichever docker CLI there is (the own engine removed, Pierside uninstalled).
pub fn forget() {
    let done = match docker::find() {
        Some(dk) => remove(&dk),
        None => config_dir().map_or(Ok(()), |c| remove_files(&c)),
    };
    if let Err(e) = done {
        eprintln!("docker context {NAME}: {e}");
    }
}

/// What `docker context rm -f` does to our context, without a docker CLI: its two folders, and no longer
/// the CLI's current one.
fn remove_files(config: &Path) -> Result<(), String> {
    let meta = meta_file(config);
    let Ok(text) = std::fs::read(&meta) else { return Ok(()) };
    let ours = serde_json::from_slice::<serde_json::Value>(&text).is_ok_and(|v| {
        v["Name"] == NAME && v["Endpoints"]["docker"]["Host"].as_str().is_some_and(is_our_endpoint)
    });
    let Some(dir) = meta.parent().filter(|_| ours) else { return Ok(()) };
    std::fs::remove_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    if let Some(id) = dir.file_name() {
        let _ = std::fs::remove_dir_all(config.join("contexts").join("tls").join(id));
    }
    crate::cli_download::change_config(&config.join("config.json"), |text| {
        let Some(mut v) = text.and_then(|t| serde_json::from_slice::<serde_json::Value>(t).ok()) else { return Ok(None) };
        if v["currentContext"] != NAME {
            return Ok(None);
        }
        v.as_object_mut().map(|o| o.remove("currentContext"));
        crate::cli_download::config_text(&v).map(Some)
    })
}

/// Make ours the CLI's current context (`docker context use`): only when the user asks.
pub fn use_ours(dk: &Path) -> Result<(), String> {
    ensure(dk)?;
    let out = docker::run_cli_default(dk, &["context", "use", NAME], CLI);
    if out.ok() {
        Ok(())
    } else {
        Err(out.problem())
    }
}

/// The CLI's config folder: DOCKER_CONFIG, else ~/.docker.
pub fn config_dir() -> Option<PathBuf> {
    if let Some(d) = std::env::var_os("DOCKER_CONFIG").filter(|d| !d.is_empty()) {
        return Some(PathBuf::from(d));
    }
    std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")).map(|h| Path::new(&h).join(".docker"))
}

/// The context the CLI uses as the user's terminal has it, read without running it: DOCKER_CONTEXT,
/// else config.json's `currentContext` (None: `default`). DOCKER_HOST wins over both: None then.
pub fn current_name() -> Option<String> {
    if std::env::var("DOCKER_HOST").is_ok_and(|h| !h.trim().is_empty()) {
        return None;
    }
    if let Ok(c) = std::env::var("DOCKER_CONTEXT") {
        if !c.trim().is_empty() {
            return Some(c.trim().to_string());
        }
    }
    let text = std::fs::read(config_dir()?.join("config.json")).ok()?;
    current_in_config(&text)
}

pub fn current_in_config(text: &[u8]) -> Option<String> {
    let v: serde_json::Value = serde_json::from_slice(text).ok()?;
    v.get("currentContext")?.as_str().map(str::trim).filter(|s| !s.is_empty()).map(String::from)
}

pub fn is_current() -> bool {
    current_name().as_deref() == Some(NAME)
}

/// Whether the one-time prompt comes once more for a context that was gone: `was` = it was the terminal's
/// current one when last seen (None: never kept, so it may have been), `now` = what the terminal uses instead.
/// Not for who chose another context meanwhile: `docker context rm -f` leaves none (`default`).
pub fn offer_again(offered: bool, was: Option<bool>, now: Option<&str>) -> bool {
    offered && was.unwrap_or(true) && now.is_none_or(|n| n == "default")
}

/// The app is about to use the CLI's context (or one named `pierside`) and it is ours: it would reach
/// its own engine through its own pipe, which goes away while the app restarts it. The start uses the
/// own engine directly instead.
pub fn app_would_use_ours(dk: &Path, choice: &docker::Choice) -> bool {
    let name = match choice {
        docker::Choice::Context(Some(n)) => Some(n.clone()),
        docker::Choice::Context(None) => current_name(),
        docker::Choice::Wsl(_) => None,
    };
    name.as_deref() == Some(NAME) && found(dk) == Ok(Found::Ours)
}

/// What the settings dialog and the one-time prompt show.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Status {
    /// The switch (settings.json `cliContext`).
    pub enabled: bool,
    /// "ready" | "missing" | "taken" | "error" | "noCli"
    pub context: String,
    /// What is wrong, in words (taken, error).
    pub detail: Option<String>,
    /// It is the CLI's current context.
    pub current: bool,
    pub pipe: cli_pipe::PipeState,
    /// The docker CLI terminals get (None: none).
    pub cli: Option<String>,
    /// The user has a docker CLI of their own (the downloaded one comes after it on PATH).
    pub own_cli: bool,
    /// The docker CLI Pierside downloads (cli_download.rs).
    pub download: crate::cli_download::State,
    /// DOCKER_HOST is set: it wins over every context.
    pub docker_host: bool,
    /// The one-time prompt was answered (settings.json `cliContextOffered`).
    pub offered: bool,
}

pub fn status(offered: bool) -> Status {
    let dk = docker::find();
    let (context, detail) = match dk.as_deref().map(found) {
        None => ("noCli", None),
        Some(Ok(Found::Ours)) => ("ready", None),
        Some(Ok(Found::Missing)) => ("missing", None),
        Some(Ok(Found::Other(host))) => ("taken", Some(taken(&host))),
        Some(Err(e)) => ("error", Some(e)),
    };
    Status {
        enabled: enabled(),
        context: context.into(),
        detail,
        current: is_current(),
        pipe: cli_pipe::state(),
        cli: dk.map(|p| p.display().to_string()),
        own_cli: docker::find_own().is_some(),
        download: crate::cli_download::state(),
        docker_host: std::env::var("DOCKER_HOST").is_ok_and(|h| !h.trim().is_empty()),
        offered,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn out(code: i32, stdout: &str, stderr: &str) -> Output {
        Output { code: Some(code), stdout: stdout.into(), stderr: stderr.into() }
    }

    #[test]
    fn offers_a_lost_context_again() {
        // Installed over by hand: it was the current one, the uninstaller left `default`.
        assert!(offer_again(true, Some(true), None));
        assert!(offer_again(true, Some(true), Some("default")));
        assert!(offer_again(true, None, None), "never kept: once");
        assert!(!offer_again(true, Some(false), None), "\"Not now\", or another one was in use");
        assert!(!offer_again(true, Some(true), Some("rancher-desktop")), "another one was chosen meanwhile");
        assert!(!offer_again(true, Some(true), Some(NAME)), "still selected: nothing to ask");
        assert!(!offer_again(false, Some(true), None), "the prompt is still to come anyway");
    }

    #[test]
    fn whose_context() {
        assert_eq!(found_from(&out(0, &format!("{ENDPOINT}\n"), "")), Ok(Found::Ours));
        assert_eq!(found_from(&out(0, &ENDPOINT.to_uppercase(), "")), Ok(Found::Ours));
        let off = off_endpoint();
        assert_ne!(off, off_endpoint(), "random");
        assert_eq!(found_from(&out(0, &off, "")), Ok(Found::Ours));
        for other in ["npipe:////./pipe/pierside_engine_off_", "npipe:////./pipe/pierside_engine_off_0123", "npipe:////./pipe/pierside_engine2", "npipe:////./pipe/docker_engine"] {
            assert_eq!(found_from(&out(0, other, "")), Ok(Found::Other(other.into())));
        }
        assert_eq!(found_from(&out(0, "tcp://10.0.0.5:2376\n", "")), Ok(Found::Other("tcp://10.0.0.5:2376".into())));
        assert_eq!(found_from(&out(1, "", "context \"pierside\": context not found: open …: The system cannot find the path specified.")), Ok(Found::Missing));
        assert_eq!(found_from(&out(1, "", "context \"pierside\" does not exist")), Ok(Found::Missing));
        assert!(found_from(&out(1, "", "permission denied")).is_err());
    }

    #[test]
    fn points_at_the_pipe_only_while_it_is_served() {
        let dir = std::env::temp_dir().join(format!("pierside-context-test-{}", std::process::id()));
        let file = meta_file(&dir);
        assert!(file.ends_with("9e5ae3220ffc6869e4f0664cbdfbccd02e16d1480975ab543a0e6a09656c36bf/meta.json"), "as the CLI names it");
        let host = || {
            let v: serde_json::Value = serde_json::from_slice(&std::fs::read(&file).unwrap()).unwrap();
            assert_eq!(v["Metadata"]["Description"], "Pierside's own engine");
            v["Endpoints"]["docker"]["Host"].as_str().unwrap().to_string()
        };
        // No context: none is made.
        follow_in(&dir, true).unwrap();
        follow_in(&dir, false).unwrap();
        assert!(!file.exists());
        // As the CLI (and Pierside up to 2.7.2) wrote it.
        let write = |host: &str| {
            std::fs::create_dir_all(file.parent().unwrap()).unwrap();
            std::fs::write(&file, format!(r#"{{"Name":"pierside","Metadata":{{"Description":"Pierside's own engine"}},"Endpoints":{{"docker":{{"Host":"{host}","SkipTLSVerify":false}}}}}}"#)).unwrap();
        };
        write(ENDPOINT);
        follow_in(&dir, false).unwrap();
        let off = host();
        assert!(is_off(&off), "{off}");
        follow_in(&dir, false).unwrap();
        assert_eq!(host(), off, "left as it is");
        follow_in(&dir, true).unwrap();
        assert_eq!(host(), ENDPOINT);
        // Someone else's context of that name is never changed.
        write("tcp://10.0.0.5:2376");
        for served in [true, false] {
            follow_in(&dir, served).unwrap();
            assert_eq!(host(), "tcp://10.0.0.5:2376");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn removed_without_a_docker_cli() {
        let dir = std::env::temp_dir().join(format!("pierside-forget-test-{}", std::process::id()));
        let (meta, config) = (meta_file(&dir), dir.join("config.json"));
        let write = |host: &str, current: &str| {
            std::fs::create_dir_all(meta.parent().unwrap()).unwrap();
            std::fs::write(&meta, format!(r#"{{"Name":"pierside","Metadata":{{}},"Endpoints":{{"docker":{{"Host":"{host}"}}}}}}"#)).unwrap();
            std::fs::write(&config, format!(r#"{{"credsStore":"wincred","currentContext":"{current}"}}"#)).unwrap();
        };
        write("tcp://10.0.0.5:2376", "pierside"); // someone else's
        remove_files(&dir).unwrap();
        assert!(meta.exists());
        assert_eq!(current_in_config(&std::fs::read(&config).unwrap()).as_deref(), Some("pierside"));
        write(&off_endpoint(), "other");
        remove_files(&dir).unwrap();
        assert!(!meta.parent().unwrap().exists());
        assert_eq!(current_in_config(&std::fs::read(&config).unwrap()).as_deref(), Some("other"));
        write(ENDPOINT, "pierside");
        remove_files(&dir).unwrap();
        let left = std::fs::read(&config).unwrap();
        assert_eq!(current_in_config(&left), None);
        assert!(String::from_utf8_lossy(&left).contains("wincred"));
        remove_files(&dir).unwrap(); // nothing there
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// Live, Windows: a real docker CLI (the one on PATH) reads what `follow` writes, and the context
    /// follows the pipe: served, stopped, and taken by another program. Needs no engine; the CLI's
    /// config is a temp folder. `cargo test live_context_follows_the_pipe -- --ignored`
    #[cfg(windows)]
    #[test]
    #[ignore]
    fn live_context_follows_the_pipe() {
        let dir = std::env::temp_dir().join(format!("pierside-follow-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::env::set_var("DOCKER_CONFIG", &dir);
        std::env::remove_var("DOCKER_HOST");
        std::env::remove_var("DOCKER_CONTEXT");
        let dk = docker::find().unwrap();
        let points_at = || docker::run_cli_default(&dk, &["context", "inspect", NAME, "--format", "{{.Endpoints.docker.Host}} {{.Metadata.Description}}"], CLI).stdout.trim().to_string();
        let becomes = |want: fn(&cli_pipe::PipeState) -> bool| {
            for _ in 0..50 {
                if want(&cli_pipe::state()) {
                    std::thread::sleep(Duration::from_millis(100));
                    return;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            panic!("{:?}", cli_pipe::state());
        };
        let off = |s: String| assert!(is_off(s.split(' ').next().unwrap()) && s.ends_with(" Pierside's own engine"), "{s}");
        ensure(&dk).unwrap();
        off(points_at());
        for _ in 0..2 {
            cli_pipe::serve();
            becomes(|s| *s == cli_pipe::PipeState::Serving);
            assert_eq!(points_at(), format!("{ENDPOINT} Pierside's own engine"));
            cli_pipe::stop();
            off(points_at());
            becomes(|s| *s == cli_pipe::PipeState::NotServing);
        }
        std::thread::sleep(Duration::from_millis(500));
        // Left pointing at the pipe (the app was killed), and another program took the name.
        let squatter = tauri::async_runtime::block_on(async {
            tokio::net::windows::named_pipe::ServerOptions::new().first_pipe_instance(true).create(cli_pipe::PIPE)
        })
        .unwrap();
        follow(true);
        assert!(points_at().starts_with(ENDPOINT));
        cli_pipe::serve();
        becomes(|s| matches!(s, cli_pipe::PipeState::Failed { .. }));
        off(points_at());
        ensure(&dk).unwrap();
        off(points_at());
        drop(squatter);
        remove(&dk).unwrap();
        assert_eq!(found(&dk), Ok(Found::Missing));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn current_context_from_config() {
        assert_eq!(current_in_config(br#"{"auths":{},"currentContext":"pierside"}"#).as_deref(), Some("pierside"));
        assert_eq!(current_in_config(br#"{"auths":{}}"#), None);
        assert_eq!(current_in_config(br#"{"currentContext":""}"#), None);
        assert_eq!(current_in_config(b"not json"), None);
    }
}
