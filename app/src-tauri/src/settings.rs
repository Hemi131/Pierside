//! The app's own settings (app config folder, settings.json): for now, the docker context it uses.
//! Choosing one here never changes the CLI's current context (`docker context use`).

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::time::Duration;

use crate::docker;

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct Settings {
    /// None: whatever the docker CLI uses.
    #[serde(default)]
    pub context: Option<String>,
}

pub fn file(config_dir: &Path) -> PathBuf {
    config_dir.join("settings.json")
}

pub fn load(config_dir: &Path) -> Settings {
    std::fs::read(file(config_dir)).ok().and_then(|b| serde_json::from_slice(&b).ok()).unwrap_or_default()
}

pub fn save(config_dir: &Path, s: &Settings) -> Result<(), String> {
    std::fs::create_dir_all(config_dir).map_err(|e| e.to_string())?;
    let tmp = config_dir.join("settings.json.part");
    std::fs::write(&tmp, serde_json::to_vec_pretty(s).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, file(config_dir)).map_err(|e| e.to_string())
}

/// One line of `docker context ls --format "{{json .}}"`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Context {
    #[serde(alias = "Name")]
    pub name: String,
    #[serde(alias = "Description", default)]
    pub description: String,
    #[serde(alias = "DockerEndpoint", default)]
    pub endpoint: String,
    /// The CLI's current context (as the user's terminal has it).
    #[serde(alias = "Current", default)]
    pub current: bool,
    #[serde(alias = "Error", default)]
    pub error: String,
}

pub fn parse_contexts(out: &str) -> Vec<Context> {
    out.lines().filter_map(|l| serde_json::from_str(l.trim()).ok()).collect()
}

/// What the start screen's list shows.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Contexts {
    pub items: Vec<Context>,
    /// The app's choice; None = the CLI's current.
    pub chosen: Option<String>,
    /// Set: it wins over every context, so choosing one does nothing.
    pub docker_host: Option<String>,
    /// `docker context ls` failed: its words.
    pub error: Option<String>,
}

pub fn contexts(dk: &Path) -> Contexts {
    let out = docker::run_cli_default(dk, &["context", "ls", "--format", "{{json .}}"], Duration::from_secs(20));
    Contexts {
        items: parse_contexts(&out.stdout),
        chosen: docker::context(),
        docker_host: docker::docker_host(),
        error: (!out.ok()).then(|| out.problem()),
    }
}

/// Docker's own rule for context names; also what host/mcpsetup accepts after `--context`.
pub fn valid_name(name: &str) -> bool {
    let mut b = name.bytes();
    matches!(b.next(), Some(c) if c.is_ascii_alphanumeric()) && b.all(|c| c.is_ascii_alphanumeric() || b"_.+-".contains(&c))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_context_list() {
        // Recorded (CLI 29.9, Windows).
        let out = r#"{"Current":false,"Description":"Current DOCKER_HOST based configuration","DockerEndpoint":"npipe:////./pipe/docker_engine","Error":"","Name":"default"}
{"Current":true,"Description":"Docker Desktop","DockerEndpoint":"npipe:////./pipe/dockerDesktopLinuxEngine","Error":"","Name":"desktop-linux"}
not json"#;
        let c = parse_contexts(out);
        assert_eq!(c.len(), 2);
        assert_eq!(c[1].name, "desktop-linux");
        assert!(c[1].current && !c[0].current);
        assert_eq!(c[0].endpoint, "npipe:////./pipe/docker_engine");
    }

    #[test]
    fn context_names() {
        for ok in ["default", "desktop-linux", "rancher-desktop", "my.server+2", "a_b"] {
            assert!(valid_name(ok), "{ok}");
        }
        for bad in ["", "-x", ".x", "a b", "a/b", "a;b", "ä"] {
            assert!(!valid_name(bad), "{bad}");
        }
    }

    #[test]
    fn settings_round_trip() {
        let dir = std::env::temp_dir().join(format!("pierside-settings-test-{}", std::process::id()));
        assert_eq!(load(&dir).context, None, "missing file");
        save(&dir, &Settings { context: Some("desktop-linux".into()) }).unwrap();
        assert_eq!(load(&dir).context.as_deref(), Some("desktop-linux"));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
