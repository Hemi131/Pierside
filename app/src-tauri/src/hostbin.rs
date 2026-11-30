//! Pierside's host binary for the UI (host.runHostBinary in ui/src/host/tauri.ts): the Claude Code /
//! Devin CLI setup helper (host/mcpsetup, Go), bundled as a Tauri sidecar next to the app's exe. It
//! is the same program the Rancher extension ships as a host binary and checks the command it
//! registers itself (pierside() in main.go), so the app only picks it by name and runs it.

use serde::Serialize;
use std::path::PathBuf;
use std::time::Duration;

use crate::docker;

const SETUP: &str = "pierside-mcp-setup";
const LIMIT: Duration = Duration::from_secs(60);

#[derive(Serialize)]
pub struct Ran {
    pub stdout: String,
    pub stderr: String,
}

/// Only Pierside's own helper, under either of the names the UI uses (with or without .exe).
pub fn known(name: &str) -> bool {
    name == SETUP || name == format!("{SETUP}.exe")
}

fn path() -> Result<PathBuf, String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let dir = exe.parent().ok_or("the app's folder is unknown")?;
    let file = dir.join(format!("{SETUP}{}", std::env::consts::EXE_SUFFIX));
    if file.is_file() {
        Ok(file)
    } else {
        Err(format!("{} is missing (reinstall Pierside)", file.display()))
    }
}

/// Like Rancher's host.cli.exec: the output on exit code 0, else an error with what it printed.
pub fn run(name: &str, args: &[String]) -> Result<Ran, String> {
    if !known(name) {
        return Err(format!("{name} isn't one of Pierside's host programs"));
    }
    let bin = path()?;
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let out = docker::run_cli_default(&bin, &refs, LIMIT);
    if out.ok() {
        Ok(Ran { stdout: out.stdout, stderr: out.stderr })
    } else {
        Err(out.problem())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_setup_helper() {
        assert!(known("pierside-mcp-setup"));
        assert!(known("pierside-mcp-setup.exe"));
        assert!(!known("docker"));
        assert!(!known("../pierside-mcp-setup"));
        assert!(!known("pierside-mcp-setup.exe.bat"));
        assert!(run("cmd.exe", &[]).is_err());
    }
}
