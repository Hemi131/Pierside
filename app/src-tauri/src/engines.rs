//! Starting the engine for the user when it isn't running: Rancher Desktop (`rdctl start`) or Docker
//! Desktop (`docker desktop start`, else its program), offered only when installed and when the
//! current context is one that program serves; and the Docker Engine inside a WSL distro.

use serde::Serialize;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use crate::docker::{self, Cli};

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Starter {
    /// "rancher" | "docker-desktop" | "wsl" | "pierside": what the start screen sends back (never a path).
    pub id: &'static str,
    pub label: String,
}

fn starter(id: &'static str, label: &str) -> Starter {
    Starter { id, label: label.to_string() }
}

/// Which programs could be behind this engine: (Rancher Desktop, Docker Desktop). `docker_host` is
/// DOCKER_HOST when it is set (it wins over the context, so the context's name says nothing then).
pub fn serves(context: &str, docker_host: Option<&str>) -> (bool, bool) {
    if let Some(h) = docker_host {
        let h = h.to_lowercase();
        return if h.contains("dockerdesktoplinuxengine") || h.contains(".docker/desktop/") {
            (false, true)
        } else if h.contains(".rd/docker.sock") {
            (true, false)
        } else if h.contains("pipe/docker_engine") || h == "unix:///var/run/docker.sock" {
            (true, true)
        } else {
            (false, false)
        };
    }
    match context {
        "rancher-desktop" => (true, false),
        "desktop-linux" => (false, true),
        // Windows' docker_engine pipe and Linux's /var/run/docker.sock: either may hold it.
        "default" => (true, true),
        _ => (false, false), // ssh://, tcp://, a context of the user's own
    }
}

fn rdctl() -> Option<PathBuf> {
    let exe = if cfg!(windows) { "rdctl.exe" } else { "rdctl" };
    let mut known: Vec<PathBuf> = Vec::new();
    if let Some(path) = std::env::var_os("PATH") {
        known.extend(std::env::split_paths(&path).map(|d| d.join(exe)));
    }
    if let Some(home) = std::env::var_os("HOME") {
        known.push(Path::new(&home).join(".rd/bin").join(exe));
    }
    known.push(PathBuf::from("/opt/rancher-desktop/resources/resources/linux/bin").join(exe));
    if let Some(pf) = std::env::var_os("ProgramFiles") {
        known.push(Path::new(&pf).join(r"Rancher Desktop\resources\resources\win32\bin").join(exe));
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        known.push(Path::new(&local).join(r"Programs\Rancher Desktop\resources\resources\win32\bin").join(exe));
    }
    known.into_iter().find(|p| p.is_file())
}

/// `rdctl extension ls`: the images of Rancher Desktop's installed extensions, as it prints them
/// (None: no rdctl, or Rancher isn't running).
pub fn rdctl_extensions() -> Option<String> {
    let out = docker::run_cli_default(&rdctl()?, &["extension", "ls"], Duration::from_secs(15));
    out.ok().then_some(out.stdout)
}

/// Docker Desktop's own program, for when its CLI plugin isn't there (Rancher's docker CLI on PATH).
fn docker_desktop_program() -> Option<PathBuf> {
    let mut known: Vec<PathBuf> = Vec::new();
    if let Some(pf) = std::env::var_os("ProgramFiles") {
        known.push(Path::new(&pf).join(r"Docker\Docker\Docker Desktop.exe"));
    }
    known.push(PathBuf::from("/opt/docker-desktop/bin/com.docker.backend")); // Linux: started through systemd
    known.into_iter().find(|p| p.is_file())
}

fn has_desktop_plugin(dk: &Path) -> bool {
    docker::run(&Cli::Native(dk.to_path_buf()), &["desktop", "version"], Duration::from_secs(10)).ok()
}

/// What the start screen may offer for this context (or WSL distro).
pub fn starters(dk: Option<&Cli>, context: &str) -> Vec<Starter> {
    let native = match dk {
        Some(c) if crate::own_engine::is_own_cli(c) => return vec![starter("pierside", "Pierside's engine")],
        Some(Cli::Wsl { distro, .. }) => return vec![starter("wsl", &format!("Docker in {distro}"))],
        Some(Cli::Native(p)) => Some(p.as_path()),
        None => None,
    };
    let host = std::env::var("DOCKER_HOST").ok().filter(|h| !h.is_empty());
    let (rancher, desktop) = serves(context, host.as_deref());
    let mut out = Vec::new();
    if rancher && rdctl().is_some() {
        out.push(starter("rancher", "Rancher Desktop"));
    }
    if desktop && (docker_desktop_program().is_some() || native.is_some_and(has_desktop_plugin)) {
        out.push(starter("docker-desktop", "Docker Desktop"));
    }
    out
}

/// Ask the program to start; returns once it has been asked (the engine comes up later, which the
/// start screen's wait notices).
pub fn start(dk: Option<&Cli>, id: &str) -> Result<(), String> {
    match id {
        "pierside" => crate::own_engine::start().map_err(|p| format!("{}: {}", p.title, p.detail)),
        "wsl" => {
            let Some(Cli::Wsl { wsl, distro }) = dk else { return Err("no WSL distro is chosen".into()) };
            // As root (wsl -u root asks for no password); systemd's service, else the init script.
            let mut cmd = Command::new(wsl);
            cmd.args(["-d", distro, "-u", "root", "--exec", "sh", "-c", "systemctl start docker 2>/dev/null || service docker start"]);
            launcher(cmd, "starting Docker in WSL")
        }
        "rancher" => {
            let rd = rdctl().ok_or("Rancher Desktop's rdctl wasn't found")?;
            // Launches the app and returns; the engine follows a minute or so later.
            let mut cmd = Command::new(&rd);
            cmd.arg("start");
            launcher(cmd, "rdctl start")
        }
        "docker-desktop" => {
            if let Some(dk) = dk.filter(|d| matches!(d, Cli::Native(p) if has_desktop_plugin(p))) {
                launcher(docker::command(dk, &["desktop", "start", "--detach"]), "docker desktop start")
            } else {
                launch_docker_desktop()
            }
        }
        _ => Err(format!("unknown engine {id}")),
    }
}

/// Run a command that launches the engine's program, without pipes: rdctl hands its own stdout /
/// stderr on to Rancher Desktop, which would then log into a pipe of ours for as long as it runs
/// (reading it to the end never finished, and once the reading end was gone every console write
/// of Rancher's main process failed with EPIPE, one error dialog each). So nothing is captured,
/// the exit code decides, and a launcher still running after a minute is left alone (never its
/// process tree: that would be the engine's program).
fn launcher(mut cmd: Command, what: &str) -> Result<(), String> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("can't run {what}: {e}"))?;
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => {
                return Err(match status.code() {
                    Some(code) => format!("{what} failed (exit code {code})"),
                    None => format!("{what} failed"),
                })
            }
            Ok(None) if std::time::Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
            Ok(None) => {
                std::thread::spawn(move || {
                    let _ = child.wait();
                });
                return Ok(());
            }
            Err(e) => return Err(format!("{what}: {e}")),
        }
    }
}

fn launch_docker_desktop() -> Result<(), String> {
    let program = docker_desktop_program().ok_or("Docker Desktop wasn't found")?;
    let mut cmd = if cfg!(windows) {
        Command::new(&program)
    } else {
        let mut c = Command::new("systemctl");
        c.args(["--user", "start", "docker-desktop"]);
        c
    };
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("can't start {}: {e}", program.display()))?;
    // Docker Desktop keeps running after the app closes; only reap it here.
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn offers_what_serves_the_context() {
        assert_eq!(serves("rancher-desktop", None), (true, false));
        assert_eq!(serves("desktop-linux", None), (false, true));
        assert_eq!(serves("default", None), (true, true));
        assert_eq!(serves("my-server", None), (false, false));
        // DOCKER_HOST wins over the context's name.
        assert_eq!(serves("default", Some("ssh://me@box")), (false, false));
        assert_eq!(serves("default", Some("npipe:////./pipe/dockerDesktopLinuxEngine")), (false, true));
        assert_eq!(serves("default", Some("unix:///home/me/.rd/docker.sock")), (true, false));
        assert_eq!(serves("desktop-linux", Some("npipe:////./pipe/docker_engine")), (true, true));
    }
}
