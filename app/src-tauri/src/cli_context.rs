//! The docker context `pierside` (the endpoint is cli_pipe's named pipe), so the user's terminal can
//! use Pierside's own engine: `docker --context pierside ps`. Made by default once the own engine has
//! started (settings.json `cliContext`, About → Pierside's engine → Settings), never made the CLI's
//! current context unless the user presses for it (`use_ours`). A context of that name that points
//! elsewhere isn't ours: it is never changed or removed.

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

pub fn is_our_endpoint(endpoint: &str) -> bool {
    endpoint.trim().eq_ignore_ascii_case(ENDPOINT)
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
        Found::Ours => Ok(()),
        Found::Other(host) => Err(taken(&host)),
        Found::Missing => {
            let host = format!("host={ENDPOINT}");
            let out = docker::run_cli_default(dk, &["context", "create", NAME, "--description", "Pierside's own engine", "--docker", &host], CLI);
            if out.ok() {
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
    if let Some(dk) = docker::find() {
        if let Err(e) = remove(&dk) {
            eprintln!("docker context {NAME}: {e}");
        }
    }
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
        current: current_name().as_deref() == Some(NAME),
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
    fn whose_context() {
        assert_eq!(found_from(&out(0, "npipe:////./pipe/pierside_engine\n", "")), Ok(Found::Ours));
        assert_eq!(found_from(&out(0, "NPIPE:////./pipe/Pierside_Engine", "")), Ok(Found::Ours));
        assert_eq!(found_from(&out(0, "tcp://10.0.0.5:2376\n", "")), Ok(Found::Other("tcp://10.0.0.5:2376".into())));
        assert_eq!(found_from(&out(1, "", "context \"pierside\": context not found: open …: The system cannot find the path specified.")), Ok(Found::Missing));
        assert_eq!(found_from(&out(1, "", "context \"pierside\" does not exist")), Ok(Found::Missing));
        assert!(found_from(&out(1, "", "permission denied")).is_err());
    }

    #[test]
    fn current_context_from_config() {
        assert_eq!(current_in_config(br#"{"auths":{},"currentContext":"pierside"}"#).as_deref(), Some("pierside"));
        assert_eq!(current_in_config(br#"{"auths":{}}"#), None);
        assert_eq!(current_in_config(br#"{"currentContext":""}"#), None);
        assert_eq!(current_in_config(b"not json"), None);
    }
}
