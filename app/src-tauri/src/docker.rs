//! The user's own docker CLI: found once, run without a console window. Going through the CLI (not
//! the Docker API) means the app uses whatever engine the CLI uses: DOCKER_HOST, then the current
//! docker context (Rancher Desktop, Docker Desktop, a remote context, ...).

use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

/// CREATE_NO_WINDOW: docker.exe is a console program; without this every call flashes a window.
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

static SESSION_ENDS: AtomicBool = AtomicBool::new(false);

/// Windows told the app that the session ends (lib.rs, `RunEvent::Exit` without a quit).
pub fn session_ends() {
    SESSION_ENDS.store(true, Ordering::SeqCst);
}

/// Windows is shutting down, restarting or signing the user out. A program started now can fail with
/// an error box of its own ("wsl.exe - Application Error", 0xc0000142), so nothing is started any more.
pub fn session_ending() -> bool {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_SHUTTINGDOWN};
        if unsafe { GetSystemMetrics(SM_SHUTTINGDOWN) } != 0 {
            return true;
        }
    }
    SESSION_ENDS.load(Ordering::SeqCst)
}

/// What a command answers instead of running then.
pub const SESSION_ENDING: &str = "Windows is shutting down";

#[derive(Debug, Clone)]
pub struct Output {
    /// None: killed at the timeout.
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

impl Output {
    pub fn ok(&self) -> bool {
        self.code == Some(0)
    }
    /// What went wrong, in the CLI's own words.
    pub fn problem(&self) -> String {
        let text = if self.stderr.trim().is_empty() { self.stdout.trim() } else { self.stderr.trim() };
        match self.code {
            None => format!("timed out{}", if text.is_empty() { String::new() } else { format!(": {text}") }),
            Some(c) if text.is_empty() => format!("exit code {c}"),
            Some(_) => text.to_string(),
        }
    }
}

/// The docker CLI the app runs: the user's own (`find_own`), else the one Pierside downloaded for
/// its own engine (cli_download.rs), so Compose, builds and the console work with only Pierside.
pub fn find() -> Option<PathBuf> {
    find_own().or_else(crate::cli_download::installed_docker)
}

/// `docker.exe` on PATH, else where Rancher Desktop and Docker Desktop install it; never the one
/// Pierside downloaded (its folder is on the user's PATH too, after the others).
pub fn find_own() -> Option<PathBuf> {
    let exe = if cfg!(windows) { "docker.exe" } else { "docker" };
    let bundled = crate::cli_download::dir();
    if let Some(path) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path) {
            if bundled.as_deref().is_some_and(|b| crate::cli_download::same_dir(&dir, b)) {
                continue;
            }
            let p = dir.join(exe);
            if p.is_file() {
                return Some(p);
            }
        }
    }
    let mut known: Vec<PathBuf> = Vec::new();
    // Linux: Rancher Desktop's own CLI folder, then the usual places (a desktop launch may have a short PATH).
    if let Some(home) = std::env::var_os("HOME") {
        known.push(Path::new(&home).join(".rd/bin").join(exe));
    }
    known.push(PathBuf::from("/usr/local/bin").join(exe));
    known.push(PathBuf::from("/usr/bin").join(exe));
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        known.push(Path::new(&local).join(r"Programs\Rancher Desktop\resources\resources\win32\bin").join(exe));
    }
    if let Some(pf) = std::env::var_os("ProgramFiles") {
        known.push(Path::new(&pf).join(r"Docker\Docker\resources\bin").join(exe));
        known.push(Path::new(&pf).join(r"Rancher Desktop\resources\resources\win32\bin").join(exe));
    }
    known.into_iter().find(|p| p.is_file())
}

/// The docker CLI the app runs: the one on this computer, or the one inside a WSL distro (Docker
/// Engine installed in WSL2 without a desktop program), reached through `wsl.exe -d <distro> --exec`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Cli {
    Native(PathBuf),
    Wsl { wsl: PathBuf, distro: String },
}

impl Cli {
    /// For messages: what is run.
    pub fn display(&self) -> String {
        match self {
            Cli::Native(p) => p.display().to_string(),
            Cli::Wsl { distro, .. } => format!("docker in the WSL distro {distro}"),
        }
    }
    pub fn wsl_distro(&self) -> Option<&str> {
        match self {
            Cli::Wsl { distro, .. } => Some(distro),
            Cli::Native(_) => None,
        }
    }
}

/// What the app was told to use (settings.rs): a docker context (None = the CLI's own: DOCKER_CONTEXT,
/// then `docker context use`), or the docker inside a WSL distro. Never written to the CLI's config:
/// the user's terminal stays as it was.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Choice {
    Context(Option<String>),
    Wsl(String),
}

static CHOICE: Mutex<Choice> = Mutex::new(Choice::Context(None));

pub fn set_choice(c: Choice) {
    *CHOICE.lock().unwrap() = c;
}

pub fn choice() -> Choice {
    CHOICE.lock().unwrap().clone()
}

/// The docker context the app chose (None: the CLI's own, or a WSL distro is used).
pub fn context() -> Option<String> {
    match choice() {
        Choice::Context(c) => c,
        Choice::Wsl(_) => None,
    }
}

/// The CLI to run for the app's choice: None when it isn't there (no docker.exe found, or no wsl.exe).
pub fn cli(native: Option<&Path>) -> Option<Cli> {
    match choice() {
        Choice::Context(_) => native.map(|p| Cli::Native(p.to_path_buf())),
        Choice::Wsl(distro) => crate::wsl::exe().map(|wsl| Cli::Wsl { wsl, distro }),
    }
}

/// DOCKER_HOST, when set: it wins over every context, as it does for the CLI. Not for a WSL distro:
/// Windows' environment isn't passed into it.
pub fn docker_host() -> Option<String> {
    if matches!(choice(), Choice::Wsl(_)) {
        return None;
    }
    std::env::var("DOCKER_HOST").ok().filter(|h| !h.trim().is_empty())
}

/// A docker command on the app's engine: every call the app makes (the start, the UI's console and
/// Compose runs) goes through here, so they all reach the same engine as the backend.
pub fn command(docker: &Cli, args: &[&str]) -> Command {
    build(docker, args, None, false)
}

/// `command` for the UI's runs (Compose, the console), in `cwd`: a folder on this computer, or (WSL)
/// one the distro knows, Windows or Linux path (`wsl --cd` takes both). In WSL the run first prints
/// `WSL_PGID` + its process group on stderr: killing wsl.exe leaves the docker inside running
/// (verified), so `kill_wsl` ends that group instead.
pub fn command_in(docker: &Cli, args: &[&str], cwd: Option<&str>) -> Command {
    build(docker, args, cwd, true)
}

/// The first stderr line of a tracked WSL run: this, then the process group to kill.
pub const WSL_PGID: &str = "\u{1}pierside-pgid:";

fn build(docker: &Cli, args: &[&str], cwd: Option<&str>, tracked: bool) -> Command {
    match docker {
        Cli::Native(p) => {
            let mut c = cli_default_command(p, args);
            if let (Some(name), None) = (context(), docker_host()) {
                c.env("DOCKER_CONTEXT", name);
            }
            if let Some(dir) = cwd.filter(|d| Path::new(d).is_dir()) {
                c.current_dir(dir);
            }
            c
        }
        Cli::Wsl { wsl, distro } => {
            let mut c = Command::new(wsl);
            c.args(wsl_args(distro, cwd, args, tracked));
            // UTF-8 for wsl.exe's own messages (a distro that doesn't start, ...).
            c.env("WSL_UTF8", "1");
            #[cfg(windows)]
            c.creation_flags(CREATE_NO_WINDOW);
            c
        }
    }
}

/// `wsl.exe` arguments that run `docker <args>` in the distro: `--exec`, so no shell reads them (a
/// tracked run goes through a fixed `sh -c` that takes them as "$@"). Under `--exec` the program is
/// its own session and process group leader (verified), so after `exec` its pid names the group that
/// docker and its plugins (compose) are in.
pub fn wsl_args(distro: &str, cwd: Option<&str>, args: &[&str], tracked: bool) -> Vec<String> {
    let mut v: Vec<String> = vec!["-d".into(), distro.into()];
    if let Some(dir) = cwd.filter(|d| !d.is_empty()) {
        v.extend(["--cd".into(), dir.into()]);
    }
    v.push("--exec".into());
    if tracked {
        v.extend(["sh".into(), "-c".into(), r#"printf '\001pierside-pgid:%s\n' "$$" >&2; exec docker "$@""#.into(), "sh".into()]);
    } else {
        v.push("docker".into());
    }
    v.extend(args.iter().map(|a| a.to_string()));
    v
}

/// End a tracked WSL run's process group inside the distro: TERM, then KILL after 2 s (off this
/// thread). KILL matters: `docker run` passes TERM on to its container, where a PID 1 without a
/// handler ignores it. Without `--`: dash's kill refuses `-- -<pgid>` (exit 2; verified on Ubuntu).
pub fn kill_wsl(docker: &Cli, pgid: u32) {
    let Cli::Wsl { wsl, distro } = docker else { return };
    let mut c = Command::new(wsl);
    c.args(["-d", distro, "--exec", "sh", "-c", r#"kill -TERM "-$1" 2>/dev/null; sleep 2; kill -KILL "-$1" 2>/dev/null; true"#, "sh"]);
    c.arg(pgid.to_string());
    thread::spawn(move || run_program(c, Duration::from_secs(20)));
}

/// The CLI as the user's terminal has it (listing contexts and which one is the CLI's current).
pub fn cli_default_command(docker: &Path, args: &[&str]) -> Command {
    let mut c = Command::new(docker);
    c.args(args);
    #[cfg(windows)]
    c.creation_flags(CREATE_NO_WINDOW);
    // Its own process group, so kill_tree can end what it started (compose runs as a child).
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut c, 0);
    c
}

/// Run to completion (or `timeout`), collecting the output.
pub fn run(docker: &Cli, args: &[&str], timeout: Duration) -> Output {
    run_c(docker, args, timeout, &|| false)
}

/// `run` that ends early when `cancel` says so (the start screen's Change while a read waits on a
/// slow engine). Only for reads: a write cut in the middle may have half happened. A cancelled run
/// looks like a timeout (code None).
pub fn run_c(docker: &Cli, args: &[&str], timeout: Duration, cancel: &dyn Fn() -> bool) -> Output {
    let started = Instant::now();
    let out = run_untimed(command(docker, args), &docker.display(), timeout, cancel);
    // PIERSIDE_TIMING=1 (development): how long each call of the start took.
    if std::env::var_os("PIERSIDE_TIMING").is_some() {
        eprintln!("{:>6} ms  docker {}", started.elapsed().as_millis(), shown_args(args));
    }
    out
}

/// The arguments as the timing lines show them: never the backend's session token (`docker run -e`).
pub fn shown_args(args: &[&str]) -> String {
    let secret = format!("{}=", crate::backend::TOKEN_ENV);
    args.iter().map(|a| if a.starts_with(&secret) { format!("{secret}***") } else { a.to_string() }).collect::<Vec<_>>().join(" ")
}

/// `run` without the app's chosen context: the CLI as the user's terminal has it.
pub fn run_cli_default(docker: &Path, args: &[&str], timeout: Duration) -> Output {
    run_untimed(cli_default_command(docker, args), &docker.display().to_string(), timeout, &|| false)
}

/// `run_cli_default` against one named context (the start screen's check of each context in the list).
pub fn probe_context(docker: &Path, context: &str, timeout: Duration) -> Output {
    run_cli_default(docker, &["--context", context, "version", "--format", "{{.Server.Version}}"], timeout)
}

/// Any program, without a console window (wsl.exe for the list of distros).
pub fn run_program(mut cmd: Command, timeout: Duration) -> Output {
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let what = cmd.get_program().to_string_lossy().into_owned();
    run_untimed(cmd, &what, timeout, &|| false)
}

fn run_untimed(mut cmd: Command, what: &str, timeout: Duration, cancel: &dyn Fn() -> bool) -> Output {
    if session_ending() {
        return Output { code: Some(-1), stdout: String::new(), stderr: SESSION_ENDING.into() };
    }
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return Output { code: Some(-1), stdout: String::new(), stderr: format!("can't run {what}: {e}") },
    };
    let out = reader(child.stdout.take());
    let err = reader(child.stderr.take());
    let code = wait(&mut child, timeout, cancel);
    Output { code, stdout: out.join().unwrap_or_default(), stderr: err.join().unwrap_or_default() }
}

/// Like `run`, with each stdout line handed to `on_line` as it comes (on this thread).
pub fn run_lines(docker: &Cli, args: &[&str], timeout: Duration, cancel: &dyn Fn() -> bool, on_line: &mut dyn FnMut(&str)) -> Output {
    if session_ending() {
        return Output { code: Some(-1), stdout: String::new(), stderr: SESSION_ENDING.into() };
    }
    let mut cmd = command(docker, args);
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return Output { code: Some(-1), stdout: String::new(), stderr: format!("can't run {}: {e}", docker.display()) },
    };
    let (tx, rx) = mpsc::channel::<String>();
    let stdout = child.stdout.take();
    let out = thread::spawn(move || {
        let mut all = String::new();
        if let Some(p) = stdout {
            for line in BufReader::new(p).lines() {
                let Ok(line) = line else { break };
                all.push_str(&line);
                all.push('\n');
                let _ = tx.send(line);
            }
        }
        all
    });
    let err = reader(child.stderr.take());
    let deadline = Instant::now() + timeout;
    loop {
        if cancel() {
            break; // wait ends it
        }
        match rx.recv_timeout(Duration::from_millis(100)) {
            Ok(line) if Instant::now() < deadline => on_line(&line),
            Err(mpsc::RecvTimeoutError::Timeout) if Instant::now() < deadline => {}
            // Output closed, or the time is up (wait then ends it).
            Ok(_) | Err(_) => break,
        }
    }
    let code = wait(&mut child, deadline.saturating_duration_since(Instant::now()), cancel);
    Output { code, stdout: out.join().unwrap_or_default(), stderr: err.join().unwrap_or_default() }
}

/// The engine isn't there (yet): not started, still starting, or stopped. Waiting for it makes sense;
/// any other failure (no such context, TLS, an API version clash) won't go away by itself.
pub fn engine_down(out: &Output) -> bool {
    if out.code.is_none() {
        return true; // timed out
    }
    let e = out.stderr.to_lowercase();
    if e.contains("context not found") || e.contains("permission denied") {
        return false;
    }
    [
        "cannot find the file specified",    // Windows: no such named pipe
        "if the daemon is running",          // CLI 29: "failed to connect to the docker API at …"
        "is the docker daemon running",      // older CLIs
        "cannot connect to the docker daemon",
        "connection refused",
        "actively refused",                  // Windows' "connection refused"
        "no such file or directory",         // a unix socket that isn't there
        "500 internal server error",         // Docker Desktop while it starts
        "all pipe instances are busy",
        "the pipe is being closed",
    ]
    .iter()
    .any(|m| e.contains(m))
}

fn reader<R: Read + Send + 'static>(pipe: Option<R>) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut p) = pipe {
            let _ = p.read_to_end(&mut buf);
        }
        String::from_utf8_lossy(&buf).into_owned()
    })
}

fn wait(child: &mut Child, timeout: Duration, cancel: &dyn Fn() -> bool) -> Option<i32> {
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status.code().unwrap_or(-1)),
            Ok(None) if Instant::now() < deadline && !cancel() => thread::sleep(Duration::from_millis(50)),
            _ => {
                kill_tree(child.id());
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}

/// End a docker process and everything it started (compose runs as a child of docker.exe).
pub fn kill_tree(pid: u32) {
    if session_ending() {
        return; // Windows ends it
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/T", "/F", "/PID", &pid.to_string()])
            .creation_flags(CREATE_NO_WINDOW)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        // The process group command() gave it: TERM first, KILL if it is still there after 2 s.
        let group = format!("-{pid}");
        let _ = Command::new("kill").args(["-TERM", "--", &group]).stdout(Stdio::null()).stderr(Stdio::null()).status();
        thread::spawn(move || {
            thread::sleep(Duration::from_secs(2));
            let _ = Command::new("kill").args(["-KILL", "--", &group]).stdout(Stdio::null()).stderr(Stdio::null()).status();
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn failed(stderr: &str) -> Output {
        Output { code: Some(1), stdout: String::new(), stderr: stderr.into() }
    }

    #[test]
    fn wsl_command() {
        assert_eq!(wsl_args("Ubuntu", None, &["version"], false).join(" "), "-d Ubuntu --exec docker version");
        assert_eq!(wsl_args("Ubuntu", Some(""), &["ps"], false).join(" "), "-d Ubuntu --exec docker ps");
        // Arguments stay one each: --exec, no shell in between.
        assert_eq!(wsl_args("U", None, &["run", "a b; rm -rf /"], false).last().map(String::as_str), Some("a b; rm -rf /"));
        // A tracked run: a fixed script, the arguments after it as "$@".
        let t = wsl_args("Ubuntu", Some("/home/me/app"), &["compose", "up", "-d"], true);
        assert_eq!(&t[..6], ["-d", "Ubuntu", "--cd", "/home/me/app", "--exec", "sh"]);
        assert!(t[7].contains("pierside-pgid") && t[7].ends_with(r#"exec docker "$@""#), "{}", t[7]);
        assert_eq!(&t[8..], ["sh", "compose", "up", "-d"]);
    }

    #[test]
    fn tells_a_missing_engine_from_other_failures() {
        // Recorded (CLI 29.9, Windows): a pipe nobody listens on, an unknown context.
        assert!(engine_down(&failed("failed to connect to the docker API at npipe:////./pipe/nope; check if the path is correct and if the daemon is running: open //./pipe/nope: The system cannot find the file specified.")));
        assert!(engine_down(&failed(r#"error during connect: Get "http://127.0.0.1:23755/v1.56/version": dial tcp 127.0.0.1:23755: connectex: No connection could be made because the target machine actively refused it."#)));
        assert!(!engine_down(&failed(r#"Failed to initialize: unable to resolve docker endpoint: context "nosuch": context not found: open C:\Users\me\.docker\contexts\meta\9e62\meta.json: The system cannot find the path specified."#)));
        // Older CLIs and Linux.
        assert!(engine_down(&failed("error during connect: Get \"http://%2F%2F.%2Fpipe%2FdockerDesktopLinuxEngine/v1.47/version\": open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.")));
        assert!(engine_down(&failed("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")));
        assert!(engine_down(&failed("request returned 500 Internal Server Error for API route and version http://%2F%2F.%2Fpipe%2FdockerDesktopLinuxEngine/v1.47/version, check if the server supports the requested API version")));
        assert!(engine_down(&Output { code: None, stdout: String::new(), stderr: String::new() }), "timed out");
        assert!(!engine_down(&failed("permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock: Get \"http://%2Fvar%2Frun%2Fdocker.sock/v1.47/version\": dial unix /var/run/docker.sock: connect: permission denied")));
        assert!(!engine_down(&failed("Error response from daemon: client version 1.52 is too new. Maximum supported API version is 1.41")));
        assert!(!engine_down(&failed("error during connect: tls: failed to verify certificate: x509: certificate signed by unknown authority")));
    }
}
