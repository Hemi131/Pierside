//! Pierside's own engine (Windows): a WSL2 distro of its own, `pierside-engine` (Alpine + dockerd,
//! built from app/engine/), so a computer with WSL2 needs neither Docker Desktop nor Rancher
//! Desktop. Its rootfs is downloaded on first use from the release (URL and sha256 baked into this
//! build), imported with `wsl --import`, and then used like any WSL engine (docker::Cli::Wsl): the
//! app's choice is `Choice::Wsl(DISTRO)`, kept running by `Shell::keep_distro`.
//!
//! Inside the distro its script (`pierside-engine`, app/engine/pierside-engine.sh) starts dockerd
//! without Docker's own iptables rules (all WSL2 distros share one network namespace, where a
//! second dockerd breaks the first one's rules) and keeps rules of its own for its address pool.
//! An update unpacks the new rootfs over the old one (`apply-update`), keeping /var/lib/docker.
//! The engine stops with the app: dockerd gets a clean stop first (`stop`), else the distro's end
//! kills every container (Exited (255)).

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::io::Write;
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use crate::backend::{Problem, Step};
use crate::docker::{self, Choice, Cli, Output};
use crate::{wsl, wslconfig};

/// The distro's name (`wsl -l`); never offered among the user's own distros (wsl::parse_list).
pub const DISTRO: &str = "pierside-engine";
/// The script inside it (`wsl --exec` doesn't search /usr/local/sbin).
const SCRIPT: &str = "/usr/local/sbin/pierside-engine";
/// Address pools for the engine's networks, the first one no Windows route overlaps. Only 10.x:
/// WSL's own NAT network moves around 172.16/12 from boot to boot, and 192.168.x is home LANs'.
/// Once chosen the pool stays (the distro's /etc/pierside/network.conf), so existing networks keep
/// their subnets.
const POOLS: [&str; 4] = ["10.213.0.0/16", "10.198.0.0/16", "10.247.0.0/16", "10.181.0.0/16"];

const LONG: Duration = Duration::from_secs(600);

pub fn is_own(c: &Choice) -> bool {
    matches!(c, Choice::Wsl(d) if d == DISTRO)
}

pub fn is_own_cli(c: &Cli) -> bool {
    c.wsl_distro() == Some(DISTRO)
}

/// The engine this build installs: from the release (baked in by CI: PIERSIDE_ENGINE_URL / _SHA256 /
/// _VERSION / _SIZE), or a local file in development (PIERSIDE_ENGINE_ROOTFS at run time, set by
/// `make.ps1 app-dev` after `make.ps1 engine-rootfs`). None: this build has none.
#[derive(Debug, Clone)]
pub struct Rootfs {
    pub version: String,
    pub sha256: String,
    /// The download's size, when known.
    pub bytes: Option<u64>,
    pub source: Source,
}

#[derive(Debug, Clone)]
pub enum Source {
    Url(String),
    File(PathBuf),
}

pub fn rootfs() -> Option<Rootfs> {
    static R: OnceLock<Option<Rootfs>> = OnceLock::new();
    R.get_or_init(|| {
        if let Some(p) = std::env::var_os("PIERSIDE_ENGINE_ROOTFS").map(PathBuf::from).filter(|p| p.is_file()) {
            let name = p.file_name().unwrap_or_default().to_string_lossy().into_owned();
            let version = name.strip_prefix("pierside-engine-").and_then(|n| n.strip_suffix("-x86_64.tar.gz")).unwrap_or("dev").to_string();
            return Some(Rootfs { version, sha256: sha256_file(&p).ok()?, bytes: std::fs::metadata(&p).ok().map(|m| m.len()), source: Source::File(p) });
        }
        let url = option_env!("PIERSIDE_ENGINE_URL").filter(|u| !u.is_empty())?;
        let sha256 = option_env!("PIERSIDE_ENGINE_SHA256").filter(|s| s.len() == 64)?;
        Some(Rootfs {
            version: option_env!("PIERSIDE_ENGINE_VERSION").unwrap_or("").to_string(),
            sha256: sha256.to_ascii_lowercase(),
            bytes: option_env!("PIERSIDE_ENGINE_SIZE").and_then(|s| s.parse().ok()),
            source: Source::Url(url.to_string()),
        })
    })
    .clone()
}

pub fn sha256_file(p: &Path) -> Result<String, String> {
    let mut f = std::fs::File::open(p).map_err(|e| format!("{}: {e}", p.display()))?;
    let mut h = Sha256::new();
    std::io::copy(&mut f, &mut h).map_err(|e| format!("{}: {e}", p.display()))?;
    Ok(hex(&h.finalize()))
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// What is installed (`<folder>/engine.json`): the rootfs it came from, so a build with another
/// one updates it.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
struct Installed {
    version: String,
    sha256: String,
}

fn installed_file(dir: &Path) -> PathBuf {
    dir.join("engine.json")
}

fn read_installed(dir: &Path) -> Option<Installed> {
    std::fs::read(installed_file(dir)).ok().and_then(|b| serde_json::from_slice(&b).ok())
}

fn write_installed(dir: &Path, i: &Installed) -> Result<(), String> {
    let tmp = dir.join("engine.json.part");
    std::fs::write(&tmp, serde_json::to_vec_pretty(i).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, installed_file(dir)).map_err(|e| e.to_string())
}

/// Where the distro's disk (ext4.vhdx) lives.
fn distro_dir(dir: &Path) -> PathBuf {
    dir.join("distro")
}

fn wsl_command(args: &[&str]) -> Result<Command, String> {
    let mut c = Command::new(wsl::exe().ok_or("WSL isn't installed")?);
    c.args(args).env("WSL_UTF8", "1");
    Ok(c)
}

fn run_wsl(args: &[&str], timeout: Duration) -> Output {
    match wsl_command(args) {
        Ok(c) => docker::run_program(c, timeout),
        Err(e) => Output { code: Some(-1), stdout: String::new(), stderr: e },
    }
}

/// The script in the distro, as root.
fn script(args: &[&str], timeout: Duration) -> Output {
    let mut v = vec!["-d", DISTRO, "-u", "root", "--exec", SCRIPT];
    v.extend_from_slice(args);
    run_wsl(&v, timeout)
}

/// The distro as `wsl -l -v` lists it (None: not there).
fn listed() -> Result<Option<wsl::Distro>, String> {
    Ok(wsl::all_distros()?.into_iter().find(|d| d.name.eq_ignore_ascii_case(DISTRO)))
}

/// What stands between this computer and WSL 2, read from WSL's own error (its code, which isn't
/// translated; else its English words). Pierside never changes Windows itself except through
/// Microsoft's own `wsl --install` on the user's click (`install_wsl`), and never restarts it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WslBlocker {
    pub text: String,
    /// `wsl --install --no-distribution` can fix it.
    pub can_install: bool,
    /// Microsoft's page about it.
    pub link: Option<String>,
}

pub fn wsl_blocker(err: &str) -> WslBlocker {
    let code = wsl::error_code(err).unwrap_or("");
    let lower = err.to_lowercase();
    let b = |text: &str, can_install: bool, link: Option<&str>| WslBlocker { text: text.into(), can_install, link: link.map(Into::into) };
    if code.contains("POLICY") || lower.contains("policy") {
        b("WSL is switched off on this computer by your organization's policy. Ask your IT department, or choose another engine.", false, None)
    } else if code == "HCS_E_HYPERV_NOT_INSTALLED" || code.contains("VIRTUALIZATION") || lower.contains("virtualization") {
        b(
            "WSL 2 needs Windows' Virtual Machine Platform, and virtualization switched on in the computer's firmware (BIOS / UEFI). Install WSL switches on the Virtual Machine Platform; if the problem stays after a restart, virtualization is off in the firmware.",
            true,
            Some("https://aka.ms/enablevirtualization"),
        )
    } else if code.contains("OPTIONAL_COMPONENT") || code.contains("NOT_INSTALLED") || lower.contains("is not installed") || lower.contains("optional component") {
        b("WSL isn't installed on this computer.", true, Some("https://aka.ms/wslinstall"))
    } else {
        b(&format!("WSL doesn't work on this computer: {}", err.trim()), false, Some("https://aka.ms/wsltroubleshoot"))
    }
}

/// What blocks WSL when even listing its distros fails. A message without WSL's error code (an
/// older WSL, in the system's language) can't be read, so Microsoft's setup, the general repair, is
/// offered too. Only here: a failure of the engine itself (its script) is never a reason to install WSL.
pub fn listing_blocker(err: &str) -> WslBlocker {
    let mut b = wsl_blocker(err);
    if !b.can_install && !b.text.contains("policy") && wsl::error_code(err).is_none() {
        b.can_install = true;
        b.text.push_str(" Install WSL may fix it.");
    }
    b
}

/// The last setup or start that failed on something only a change to Windows fixes: the start
/// screen offers the fix (Install WSL) next to Pierside's engine.
static BLOCKED: std::sync::Mutex<Option<WslBlocker>> = std::sync::Mutex::new(None);

fn blocked(err: &str) -> Option<WslBlocker> {
    let b = wsl_blocker(err);
    if b.can_install || b.text.contains("policy") {
        *BLOCKED.lock().unwrap() = Some(b.clone());
        return Some(b);
    }
    None
}

/// What the start screen offers.
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Offer {
    /// It can be chosen (installed or not).
    pub available: bool,
    pub installed: bool,
    /// The installed version, else the one this build would install.
    pub version: Option<String>,
    /// The download's size in MB when it isn't installed yet.
    pub download_mb: Option<u64>,
    /// Why it can't be chosen, or why it failed last time.
    pub problem: Option<String>,
    /// Offer "Install WSL" (Microsoft's `wsl --install --no-distribution`, elevated).
    pub can_install_wsl: bool,
    /// Microsoft's page about the problem.
    pub link: Option<String>,
}

/// None: not on Windows (Linux has its own engines).
pub fn offer() -> Option<Offer> {
    if !cfg!(windows) {
        return None;
    }
    let rf = rootfs();
    let unavailable = |p: &str, b: Option<&WslBlocker>| Offer {
        available: false,
        installed: false,
        version: None,
        download_mb: None,
        problem: Some(p.into()),
        can_install_wsl: b.is_some_and(|b| b.can_install),
        link: b.and_then(|b| b.link.clone()),
    };
    if wsl::exe().is_none() {
        return Some(unavailable("This Windows has no WSL: Pierside's engine needs Windows 10 version 2004 or newer, or Windows 11.", None));
    }
    let found = match listed() {
        Ok(f) => f,
        Err(e) => {
            let b = listing_blocker(&e);
            return Some(unavailable(&b.text, Some(&b)));
        }
    };
    let installed = found.is_some();
    if !installed && rf.is_none() {
        return Some(unavailable("This build of Pierside has no engine of its own (a development build: make.ps1 engine-rootfs, then app-dev).", None));
    }
    let last = BLOCKED.lock().unwrap().clone();
    Some(Offer {
        available: true,
        installed,
        version: if installed { read_installed(&dir_hint()).map(|i| i.version) } else { rf.as_ref().map(|r| r.version.clone()) },
        download_mb: (!installed).then(|| rf.and_then(|r| r.bytes)).flatten().map(|b| b.div_ceil(1_000_000)),
        problem: last.as_ref().map(|b| b.text.clone()),
        can_install_wsl: last.as_ref().is_some_and(|b| b.can_install),
        link: last.and_then(|b| b.link),
    })
}

/// Microsoft's own WSL setup (`wsl --install --no-distribution`), elevated: Windows asks the user
/// (UAC), which is the consent. Waits for it; Ok(true) when Windows has to restart before WSL works.
/// Never restarts Windows itself.
pub fn install_wsl() -> Result<bool, String> {
    if !cfg!(windows) {
        return Err("WSL is part of Windows".into());
    }
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let ps = PathBuf::from(&root).join(r"System32\WindowsPowerShell\v1.0\powershell.exe");
    let mut c = Command::new(ps);
    c.args([
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        r#"$p = Start-Process -FilePath "$env:SystemRoot\System32\wsl.exe" -ArgumentList '--install','--no-distribution' -Verb RunAs -Wait -PassThru; exit $p.ExitCode"#,
    ]);
    let out = docker::run_program(c, Duration::from_secs(3600));
    // 3010: ERROR_SUCCESS_REBOOT_REQUIRED.
    let reboot = out.code == Some(3010);
    if !out.ok() && !reboot {
        return Err(out.problem());
    }
    *BLOCKED.lock().unwrap() = None;
    if reboot {
        return Ok(true);
    }
    // Enabling Windows features takes a restart; a WSL that answers now doesn't need one.
    let status = run_wsl(&["--status"], Duration::from_secs(30));
    Ok(!(status.ok() && listed().is_ok()))
}

/// The engine's folder, set once the app knows its data folder (`set_dir`).
static DIR: OnceLock<PathBuf> = OnceLock::new();

pub fn set_dir(dir: PathBuf) {
    let _ = DIR.set(dir);
}

pub fn dir_hint() -> PathBuf {
    DIR.get().cloned().unwrap_or_default()
}

fn fail(title: &str, detail: String, hint: Option<&str>) -> Problem {
    Problem { title: title.into(), detail, hint: hint.map(Into::into), installed: None, retry: false }
}

/// A WSL failure: when only a change to Windows fixes it, say that (the start screen then offers
/// Install WSL next to Pierside's engine), else the usual hint.
fn wsl_fail(title: &str, detail: String, hint: &str) -> Problem {
    match blocked(&detail) {
        Some(b) if b.can_install => fail(title, detail, Some(&format!("{} Choose another engine: Install WSL is offered there, under Pierside's own engine.", b.text))),
        Some(b) => fail(title, detail, Some(&b.text)),
        None => fail(title, detail, Some(hint)),
    }
}

/// Install, update and start the engine; `keep` holds the distro running (Shell::keep_distro),
/// called once it exists. Steps go to the start screen.
pub fn ensure(report: &dyn Fn(Step), cancelled: &dyn Fn() -> bool, keep: &dyn Fn()) -> Result<(), Problem> {
    let dir = dir_hint();
    let step = |text: &str| report(Step::new(text));
    let slow = "Setting up and starting Pierside's engine usually takes under a minute. A busy disk, or antivirus software scanning the engine's files, can slow it down.";
    let there = listed().map_err(|e| wsl_fail("WSL doesn't answer", e, "Check that WSL works (wsl --status in a terminal), then try again."))?;
    let rf = rootfs();
    let current = read_installed(&dir);
    match (&there, &rf) {
        (None, None) => {
            return Err(fail(
                "Pierside's engine isn't installed",
                "This build of Pierside has no engine of its own to install.".into(),
                Some("Choose another engine."),
            ))
        }
        (None, Some(rf)) => {
            let (tar, downloaded) = fetch(rf, &dir, "Downloading Pierside's engine", report, cancelled)?;
            report(Step::new("Setting up Pierside's engine").slow(60, slow, false));
            let done = import(&dir, &tar);
            if downloaded {
                let _ = std::fs::remove_file(&tar);
            }
            done?;
            write_installed(&dir, &Installed { version: rf.version.clone(), sha256: rf.sha256.clone() })
                .map_err(|e| fail("Pierside's engine couldn't be recorded", e, None))?;
        }
        // Another engine version than this build's (or its record is gone): unpack this one over it.
        (Some(_), Some(rf)) if needs_update(current.as_ref(), rf) => {
            let (tar, downloaded) = fetch(rf, &dir, "Downloading the new version of Pierside's engine", report, cancelled)?;
            keep();
            step("Updating Pierside's engine");
            let done = stop().and_then(|_| apply_update(&tar));
            if downloaded {
                let _ = std::fs::remove_file(&tar);
            }
            done.map_err(|e| fail("Pierside's engine couldn't be updated", e, Some("Its containers, images and volumes are as they were. Try again; if it keeps failing, see Troubleshooting.")))?;
            write_installed(&dir, &Installed { version: rf.version.clone(), sha256: rf.sha256.clone() })
                .map_err(|e| fail("Pierside's engine couldn't be recorded", e, None))?;
        }
        (Some(_), _) => {}
    }
    keep();
    report(Step::new("Starting Pierside's engine").slow(30, slow, false));
    start()
}

/// The engine's version is the content of app/engine/ (its git tree, make.ps1 engine-rootfs / CI), so
/// a release whose engine didn't change downloads nothing for those who have it, though each release
/// builds the rootfs again (another sha256). A development build's local file: whenever it changed.
fn needs_update(current: Option<&Installed>, rf: &Rootfs) -> bool {
    match (current, &rf.source) {
        (None, _) => true,
        (Some(c), Source::File(_)) => c.sha256 != rf.sha256,
        (Some(c), Source::Url(_)) => c.version != rf.version,
    }
}

/// The rootfs on this computer: a development build's file as it is, else a download into the
/// engine's folder (checked against the sha256 this build carries). true: delete it afterwards.
fn fetch(rf: &Rootfs, dir: &Path, text: &str, report: &dyn Fn(Step), cancelled: &dyn Fn() -> bool) -> Result<(PathBuf, bool), Problem> {
    match &rf.source {
        Source::File(p) => Ok((p.clone(), false)),
        Source::Url(url) => download(url, &rf.sha256, dir, "rootfs.tar.gz", text, report, cancelled)
            .map(|p| (p, true))
            .map_err(|e| fail("Pierside's engine couldn't be downloaded", e, Some("Check the internet connection and try again, or choose another engine."))),
    }
}

fn megabytes(b: u64) -> u64 {
    b / 1_000_000
}

pub fn progress(got: u64, total: Option<u64>) -> String {
    match total {
        Some(t) if t > 0 => format!("{} of {} MB", megabytes(got), megabytes(t).max(1)),
        _ => format!("{} MB", megabytes(got)),
    }
}

/// `progress` with the speed (bytes a second, None until it is known) and, with a total, the time left.
pub fn progress_line(got: u64, total: Option<u64>, rate: Option<f64>) -> String {
    let mut s = progress(got, total);
    let Some(r) = rate.filter(|r| *r >= 1.0) else { return s };
    s.push_str(&format!(" · {:.1} MB/s", r / 1_000_000.0));
    if let Some(t) = total.filter(|t| *t > got) {
        let left = ((t - got) as f64 / r).ceil() as u64;
        s.push_str(&match left {
            0..=59 => format!(" · about {left} s left"),
            _ => format!(" · about {} min left", left.div_ceil(60)),
        });
    }
    s
}

/// The download's speed over the last few seconds (a moment's stall or burst doesn't swing it).
#[derive(Default)]
pub struct Rate {
    samples: std::collections::VecDeque<(Instant, u64)>,
}

impl Rate {
    const WINDOW: Duration = Duration::from_secs(5);

    pub fn add(&mut self, at: Instant, got: u64) -> Option<f64> {
        self.samples.push_back((at, got));
        while self.samples.len() > 2 && at.duration_since(self.samples[0].0) > Self::WINDOW {
            self.samples.pop_front();
        }
        let (t0, b0) = *self.samples.front()?;
        let secs = at.duration_since(t0).as_secs_f64();
        // Under a second of samples says little.
        (secs >= 1.0).then(|| (got - b0) as f64 / secs)
    }
}

/// `url` into `dir/name` (through `name.part`), checked against `sha256`; progress as `text` steps.
/// Also the docker CLI's download (cli_download.rs).
pub fn download(url: &str, sha256: &str, dir: &Path, name: &str, text: &str, report: &dyn Fn(Step), cancelled: &dyn Fn() -> bool) -> Result<PathBuf, String> {
    // As the updater does: rustls needs a crypto provider installed once per process.
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls::crypto::ring::default_provider().install_default();
    }
    std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    let part = dir.join(format!("{name}.part"));
    let done = dir.join(name);
    tauri::async_runtime::block_on(async {
        let client = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(30))
            .read_timeout(Duration::from_secs(60))
            .build()
            .map_err(|e| e.to_string())?;
        let mut resp = client.get(url).send().await.and_then(|r| r.error_for_status()).map_err(|e| e.to_string())?;
        let total = resp.content_length();
        let mut f = std::fs::File::create(&part).map_err(|e| format!("{}: {e}", part.display()))?;
        let mut h = Sha256::new();
        let mut got = 0u64;
        let mut shown = Instant::now() - Duration::from_secs(1);
        let mut rate = Rate::default();
        let fraction = |got: u64| total.filter(|t| *t > 0).map(|t| (got as f64 / t as f64).min(1.0) as f32);
        let at = |got: u64, r: Option<f64>| Step { detail: Some(progress_line(got, total, r)), fraction: fraction(got), ..Step::new(text) };
        report(at(0, None));
        rate.add(Instant::now(), 0);
        while let Some(chunk) = resp.chunk().await.map_err(|e| e.to_string())? {
            if cancelled() {
                drop(f);
                let _ = std::fs::remove_file(&part);
                return Err("Cancelled".to_string());
            }
            f.write_all(&chunk).map_err(|e| format!("{}: {e}", part.display()))?;
            h.update(&chunk);
            got += chunk.len() as u64;
            if shown.elapsed() >= Duration::from_millis(250) {
                shown = Instant::now();
                let r = rate.add(shown, got);
                report(at(got, r));
            }
        }
        f.flush().map_err(|e| e.to_string())?;
        drop(f);
        let have = hex(&h.finalize());
        if have != sha256 {
            let _ = std::fs::remove_file(&part);
            return Err(format!("The download isn't the file this version of Pierside expects (sha256 {have}, expected {sha256})."));
        }
        std::fs::rename(&part, &done).map_err(|e| e.to_string())?;
        Ok(done)
    })
}

fn import(dir: &Path, tar: &Path) -> Result<(), Problem> {
    let target = distro_dir(dir);
    std::fs::create_dir_all(&target).map_err(|e| fail("Pierside's engine couldn't be set up", format!("{}: {e}", target.display()), None))?;
    let (t, r) = (target.to_string_lossy().into_owned(), tar.to_string_lossy().into_owned());
    let out = run_wsl(&["--import", DISTRO, &t, &r, "--version", "2"], LONG);
    if out.ok() {
        return Ok(());
    }
    Err(wsl_fail("WSL couldn't set up Pierside's engine", out.problem(), "Check that WSL 2 works (wsl --status in a terminal), then try again."))
}

fn apply_update(tar: &Path) -> Result<(), String> {
    let file = std::fs::File::open(tar).map_err(|e| format!("{}: {e}", tar.display()))?;
    let o = script_with_stdin(&["apply-update"], Stdio::from(file), None)?;
    if o.ok() {
        Ok(())
    } else {
        Err(o.problem())
    }
}

/// The script with something on its standard input: a file, or bytes written to a pipe.
fn script_with_stdin(args: &[&str], stdin: Stdio, bytes: Option<&[u8]>) -> Result<Output, String> {
    let mut v = vec!["-d", DISTRO, "-u", "root", "--exec", SCRIPT];
    v.extend_from_slice(args);
    let mut c = wsl_command(&v)?;
    c.stdin(stdin).stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        c.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    if docker::session_ending() {
        return Err(docker::SESSION_ENDING.into());
    }
    let mut child = c.spawn().map_err(|e| format!("can't run wsl.exe: {e}"))?;
    if let (Some(b), Some(mut pipe)) = (bytes, child.stdin.take()) {
        pipe.write_all(b).map_err(|e| format!("couldn't hand the engine its input: {e}"))?;
    } // dropped: EOF
    let out = child.wait_with_output().map_err(|e| format!("can't run wsl.exe: {e}"))?;
    Ok(Output { code: out.status.code(), stdout: String::from_utf8_lossy(&out.stdout).into_owned(), stderr: String::from_utf8_lossy(&out.stderr).into_owned() })
}

/// Start dockerd in the distro (it does nothing when it already runs). The pool is used only the
/// first time.
pub fn start() -> Result<(), Problem> {
    let pool = pick_pool(&windows_routes());
    // A stop of the session before (the app crashed and was started again) ends first. The lock isn't
    // kept: dockerd would inherit it.
    let run = format!(r#"flock {STOP_LOCK} true; exec {SCRIPT} "$@""#);
    let out = run_wsl(&["-d", DISTRO, "-u", "root", "--exec", "sh", "-c", &run, "sh", "start", "--pool", pool], Duration::from_secs(160));
    if out.ok() {
        return Ok(());
    }
    Err(wsl_fail(
        "Pierside's engine didn't start",
        out.problem(),
        "Try again. If it keeps failing, its log is in the distro: wsl -d pierside-engine cat /var/log/pierside-engine.log",
    ))
}

/// In the distro: held while the holding session stops dockerd.
const STOP_LOCK: &str = "/run/pierside-stop.lock";

/// The session that holds the distro (lib.rs `hold_distro`): it waits for a line on its stdin. `stop`
/// stops dockerd cleanly from inside, without a new wsl.exe, which Windows refuses while it shuts
/// down. The end of the input alone (the app or its wsl.exe is gone) stops it too: WSL ends the distro
/// seconds later anyway, with every container in it. `start` waits for a stop under way (STOP_LOCK).
pub fn hold_args() -> Vec<String> {
    let wait = format!(
        r#"trap '' HUP; l=gone; read -r l; echo "$(date -u +%FT%TZ) hold: ${{l:-input ended}}" >>/var/log/pierside-engine.log; flock {STOP_LOCK} {SCRIPT} stop; r=$?; sync; exit $r"#
    );
    ["-d", DISTRO, "-u", "root", "--exec", "sh", "-c", &wait].map(String::from).to_vec()
}

/// How long `stop_held` waits: the script's own 30 s and some. While Windows shuts down, a
/// little more than dockerd gives its containers (--shutdown-timeout 15); Windows shows why it waits
/// (sessionend.rs) and lets the user shut down anyway.
const STOP_WAIT: Duration = Duration::from_secs(45);
const STOP_WAIT_SESSION_END: Duration = Duration::from_secs(20);

/// Ask the holding session to stop dockerd. false: it is gone, or it didn't finish in time.
pub fn stop_held(child: &mut std::process::Child) -> bool {
    let Some(mut pipe) = child.stdin.take() else { return false };
    crate::sessionend::note(&format!("holding session: {}", if matches!(child.try_wait(), Ok(None)) { "alive" } else { "gone" }));
    if pipe.write_all(b"stop\n").is_err() {
        return false;
    }
    drop(pipe);
    let asked = std::time::Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(s)) => return s.success(),
            Err(_) => return false,
            Ok(None) => {}
        }
        // Asked each time: the shutdown may begin during a quit.
        let limit = if docker::session_ending() { STOP_WAIT_SESSION_END } else { STOP_WAIT };
        if asked.elapsed() >= limit {
            return false;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// A clean stop of dockerd, so containers end as on `docker stop` (restart policies bring them back
/// at the next start). Only when the distro runs: never starts it.
pub fn stop() -> Result<(), String> {
    if !matches!(listed(), Ok(Some(d)) if d.running) {
        return Ok(());
    }
    let out = script(&["stop"], Duration::from_secs(45));
    if out.ok() {
        Ok(())
    } else {
        Err(out.problem())
    }
}

/// About: the engine as it is now.
#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Status {
    pub installed: bool,
    pub running: bool,
    pub version: Option<String>,
    /// The disk the distro lives on (it grows, never shrinks by itself).
    pub disk_bytes: Option<u64>,
    pub pool: Option<String>,
    /// When the keeper last found its network rules removed by something else and set them again.
    pub rules_restored: Option<String>,
    pub rules_ok: Option<bool>,
    /// The user's daemon.json has settings in it (None: not running, unknown).
    pub config_custom: Option<bool>,
}

pub fn status() -> Status {
    let dir = dir_hint();
    let Ok(Some(d)) = listed() else { return Status::default() };
    let mut s = Status {
        installed: true,
        version: read_installed(&dir).map(|i| i.version),
        disk_bytes: std::fs::metadata(distro_dir(&dir).join("ext4.vhdx")).ok().map(|m| m.len()),
        ..Status::default()
    };
    if d.running {
        let out = script(&["status"], Duration::from_secs(20));
        if out.ok() {
            let kv = parse_status(&out.stdout);
            let get = |k: &str| kv.iter().find(|(a, _)| a == k).map(|(_, v)| v.clone()).filter(|v| !v.is_empty());
            s.running = get("running").as_deref() == Some("yes");
            s.version = get("version").or(s.version);
            s.pool = get("pool");
            s.rules_ok = get("rules").map(|r| r == "ok");
            s.rules_restored = get("restored");
            s.config_custom = get("config").map(|c| c == "custom");
        }
    }
    s
}

/// `key=value key=value …` (values have no spaces).
pub fn parse_status(line: &str) -> Vec<(String, String)> {
    line.split_whitespace().filter_map(|w| w.split_once('=')).map(|(k, v)| (k.to_string(), v.to_string())).collect()
}

/// Remove the engine with everything in it: stop, `wsl --unregister`, delete its folder.
pub fn remove() -> Result<(), String> {
    let dir = dir_hint();
    if listed()?.is_some() {
        let _ = stop();
        let out = run_wsl(&["--unregister", DISTRO], Duration::from_secs(180));
        if !out.ok() {
            return Err(out.problem());
        }
    }
    let _ = std::fs::remove_file(installed_file(&dir));
    let _ = std::fs::remove_file(result_file());
    let _ = std::fs::remove_file(dir.join("rootfs.tar.gz"));
    let _ = std::fs::remove_file(dir.join("rootfs.tar.gz.part"));
    let _ = std::fs::remove_dir_all(distro_dir(&dir));
    // Its docker context goes with it (the downloaded CLI stays: it may serve other contexts).
    crate::cli_context::forget();
    Ok(())
}

// ---- settings (About → Pierside's engine → Settings) ----

/// daemon.json keys Pierside sets itself as dockerd's flags (pierside-engine.sh, dockerd_flags) or
/// relies on: the network rules (bridge, pool, iptables), the engine's label, the socket the app uses.
/// dockerd refuses a flag's key in the file anyway; this says why before it gets that far.
pub const LOCKED_KEYS: [&str; 10] =
    ["iptables", "ip6tables", "bridge", "bip", "fixed-cidr", "default-address-pools", "labels", "shutdown-timeout", "hosts", "pidfile"];

/// dockerd's own log drivers. dockerd starts with any name and fails each container's start
/// instead, so a name that isn't one of these or a plugin's (name:tag) is refused here.
const LOG_DRIVERS: [&str; 12] =
    ["json-file", "local", "none", "syslog", "journald", "gelf", "fluentd", "awslogs", "splunk", "etwlogs", "gcplogs", "logentries"];

/// The checks Pierside makes before dockerd's own (`dockerd --validate` in the engine), with
/// messages that name the setting: the shape of what the settings dialog's form edits.
pub fn check_settings(v: &serde_json::Value) -> Result<(), String> {
    let obj = v.as_object().ok_or("The settings must be a JSON object: { … }.")?;
    if let Some(k) = obj.keys().find(|k| LOCKED_KEYS.contains(&k.as_str())) {
        let more = if k == "default-address-pools" { " Change the address pool instead." } else { "" };
        return Err(format!("\"{k}\" is set by Pierside itself (the engine's network rules and label depend on it) and can't be changed here.{more}"));
    }
    let texts = |key: &str| -> Result<Vec<&str>, String> {
        match obj.get(key) {
            None => Ok(Vec::new()),
            Some(serde_json::Value::Array(a)) => a.iter().map(|x| x.as_str().ok_or(format!("\"{key}\" must be a list of texts."))).collect(),
            Some(_) => Err(format!("\"{key}\" must be a list: [\"…\"].")),
        }
    };
    for m in texts("registry-mirrors")? {
        let rest = m.strip_prefix("https://").or_else(|| m.strip_prefix("http://"));
        if rest.is_none_or(|r| r.trim_end_matches('/').is_empty() || r.contains(char::is_whitespace)) {
            return Err(format!("The registry mirror \"{m}\" isn't an address: it starts with https:// (or http://)."));
        }
    }
    for r in texts("insecure-registries")? {
        if !insecure_registry_ok(r) {
            return Err(format!("The insecure registry \"{r}\" isn't a host (registry.local:5000) or a network (10.0.0.0/8)."));
        }
    }
    match obj.get("log-driver") {
        None => {}
        Some(serde_json::Value::String(d)) if LOG_DRIVERS.contains(&d.as_str()) || d.contains(['/', ':']) => {}
        Some(serde_json::Value::String(d)) => {
            return Err(format!("\"{d}\" isn't a log driver: {} (or a plugin's name:tag).", LOG_DRIVERS.join(", ")));
        }
        Some(_) => return Err("\"log-driver\" must be a text, e.g. \"local\".".into()),
    }
    if let Some(o) = obj.get("log-opts") {
        if !o.as_object().is_some_and(|m| m.values().all(|x| x.is_string())) {
            return Err("\"log-opts\" must hold texts only, e.g. {\"max-size\": \"10m\", \"max-file\": \"3\"}.".into());
        }
    }
    Ok(())
}

/// host[:port] or an IPv4 network (what dockerd takes; it adds no scheme).
fn insecure_registry_ok(s: &str) -> bool {
    if let Some((a, len)) = s.split_once('/') {
        return a.parse::<Ipv4Addr>().is_ok() && len.parse::<u8>().is_ok_and(|l| l <= 32);
    }
    let (host, port) = match s.rsplit_once(':') {
        Some((h, p)) => (h, Some(p)),
        None => (s, None),
    };
    !host.is_empty()
        && host.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'))
        && port.is_none_or(|p| p.parse::<u16>().is_ok_and(|p| p > 0))
}

/// What the settings dialog shows.
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Settings {
    /// The engine's daemon.json as it is (the dialog parses it; a file broken by hand stays editable).
    pub daemon_text: String,
    pub pool: Option<String>,
    /// dockerd runs.
    pub running: bool,
    /// The engine's networks besides bridge, host and none (None: not running, unknown).
    pub networks: Option<Vec<String>>,
    /// The disk on Windows (ext4.vhdx) and what the distro uses of it.
    pub vhdx_bytes: Option<u64>,
    pub used_bytes: Option<u64>,
    /// What WSL gives the distros now (its limits, the same for every distro).
    pub memory_bytes: Option<u64>,
    pub swap_bytes: Option<u64>,
    pub cpus: Option<u32>,
    /// .wslconfig's [wsl2] limits (None: no such file).
    pub wslconfig: Option<wslconfig::Limits>,
    pub wslconfig_path: Option<String>,
}

/// Reads the engine (starting the distro, not dockerd, when it isn't running).
pub fn settings() -> Result<Settings, String> {
    if listed()?.is_none() {
        return Err("Pierside's engine isn't installed.".into());
    }
    let got = script(&["config", "get"], Duration::from_secs(30));
    if !got.ok() {
        return Err(got.problem());
    }
    let st = script(&["status"], Duration::from_secs(20));
    let kv = parse_status(&st.stdout);
    let info = parse_status(&script(&["info"], Duration::from_secs(20)).stdout);
    let get = |kv: &[(String, String)], k: &str| kv.iter().find(|(a, _)| a == k).map(|(_, v)| v.clone()).filter(|v| !v.is_empty());
    let running = get(&kv, "running").as_deref() == Some("yes");
    Ok(Settings {
        daemon_text: got.stdout.trim().to_string(),
        pool: get(&kv, "pool"),
        running,
        networks: if running { networks().ok() } else { None },
        vhdx_bytes: std::fs::metadata(vhdx()).ok().map(|m| m.len()),
        used_bytes: get(&info, "used").and_then(|v| v.parse().ok()),
        memory_bytes: get(&info, "memory").and_then(|v| v.parse().ok()),
        swap_bytes: get(&info, "swap").and_then(|v| v.parse().ok()),
        cpus: get(&info, "cpus").and_then(|v| v.parse().ok()),
        wslconfig: wslconfig::read(),
        wslconfig_path: wslconfig::path().map(|p| p.to_string_lossy().into_owned()),
    })
}

fn networks() -> Result<Vec<String>, String> {
    let out = script(&["networks"], Duration::from_secs(30));
    if !out.ok() {
        return Err(out.problem());
    }
    Ok(out.stdout.lines().map(str::trim).filter(|l| !l.is_empty()).map(String::from).collect())
}

/// dockerd's refusal without the script's and the temporary file's names.
fn dockerd_says(problem: &str) -> String {
    let s = problem.trim().trim_start_matches("pierside-engine: ");
    let s = match s.split_once(".part: ") {
        Some((head, rest)) if head.starts_with("unable to configure the Docker daemon") => rest,
        _ => s,
    };
    let mut c = s.chars();
    c.next().map(|f| f.to_uppercase().collect::<String>() + c.as_str()).unwrap_or_default()
}

/// Why dockerd didn't start, from the script's report with its log's last lines: dockerd's own
/// "failed to start daemon: …" when it is there.
fn start_error(detail: &str) -> String {
    const SAID: &str = "failed to start daemon: ";
    match detail.rfind(SAID) {
        Some(i) => {
            let reason = detail[i + SAID.len()..].trim().trim_end_matches('"');
            format!("dockerd didn't start: {}", reason.replace("\\\"", "\""))
        }
        None => dockerd_says(detail),
    }
}

/// Checks `text` (here, then with dockerd --validate in the engine) and saves it as the engine's
/// daemon.json, keeping the one before for a revert. Used at dockerd's next start.
pub fn save_settings(text: &str) -> Result<(), String> {
    let v: serde_json::Value = serde_json::from_str(text).map_err(|e| format!("That isn't valid JSON: {e}"))?;
    check_settings(&v)?;
    let body = format!("{}\n", text.trim());
    let out = script_with_stdin(&["config", "set"], Stdio::piped(), Some(body.as_bytes()))?;
    if out.ok() {
        Ok(())
    } else {
        Err(dockerd_says(&out.problem()))
    }
}

/// Another address pool is allowed only while dockerd runs and has no networks of its own: their
/// subnets come from the old pool, which the network rules stop covering.
pub fn check_pool_change(pool: &str) -> Result<(), String> {
    check_pool(pool, &windows_routes())?;
    if !status().running {
        return Err("Start Pierside's engine to change its address pool: Pierside checks the engine's networks first.".into());
    }
    let nets = networks()?;
    if !nets.is_empty() {
        return Err(format!(
            "The engine has networks of its own ({}), with addresses from the current pool. Remove them first, then change the pool.",
            nets.join(", ")
        ));
    }
    Ok(())
}

/// The end of a settings change or a compaction that went through the start screen, for the UI to
/// say once it is back (`take_result`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "camelCase")]
pub enum Outcome {
    /// The new settings are in use (pool: the new address pool, when it changed).
    Applied { pool: Option<String> },
    /// dockerd didn't start with them: the earlier settings (and pool) are back.
    Reverted { error: String },
    /// The engine didn't start, with the new settings or the earlier ones.
    Failed { error: String },
    Compacted { before: u64, after: u64 },
    /// Windows' permission (UAC) was refused: nothing was compacted.
    CompactRefused,
    /// WSL still had the disk open after the engine stopped.
    CompactInUse,
    CompactFailed { error: String },
}

fn result_file() -> PathBuf {
    dir_hint().join("last-result.json")
}

pub fn record(o: &Outcome) {
    let _ = std::fs::create_dir_all(dir_hint());
    if let Ok(b) = serde_json::to_vec(o) {
        let _ = std::fs::write(result_file(), b);
    }
}

/// The last outcome, once.
pub fn take_result() -> Option<Outcome> {
    let b = std::fs::read(result_file()).ok()?;
    let _ = std::fs::remove_file(result_file());
    serde_json::from_slice(&b).ok()
}

/// dockerd again with the saved settings (and the new pool): its containers stop cleanly and come
/// back by their restart policies. If it doesn't start, the settings before go back in.
pub fn restart_with(pool: Option<&str>, report: &dyn Fn(&str)) -> Outcome {
    const SHORT: Duration = Duration::from_secs(30);
    let old_pool = status().pool;
    report("Stopping Pierside's engine");
    if let Err(e) = stop() {
        return Outcome::Failed { error: e };
    }
    if let Some(p) = pool {
        let out = script(&["set-pool", p], SHORT);
        if !out.ok() {
            let _ = start();
            return Outcome::Failed { error: dockerd_says(&out.problem()) };
        }
    }
    report("Starting Pierside's engine with the new settings");
    let Err(p) = start() else {
        return Outcome::Applied { pool: pool.map(String::from) };
    };
    report("Putting the earlier settings back");
    let _ = stop();
    let _ = script(&["config", "revert"], SHORT);
    if let (Some(_), Some(old)) = (pool, &old_pool) {
        let _ = script(&["set-pool", old], SHORT);
    }
    match start() {
        Ok(()) => Outcome::Reverted { error: start_error(&p.detail) },
        Err(p2) => Outcome::Failed { error: start_error(&p2.detail) },
    }
}

// ---- compacting the disk ----

pub fn vhdx() -> PathBuf {
    distro_dir(&dir_hint()).join("ext4.vhdx")
}

/// Tells the disk which blocks are free, so the compaction can give them back (best effort).
pub fn trim() {
    let _ = script(&["trim"], LONG);
}

/// Stops the distro (dockerd should have stopped cleanly first), or all of WSL when asked.
pub fn terminate(all_of_wsl: bool) -> Result<(), String> {
    let out = if all_of_wsl { run_wsl(&["--shutdown"], Duration::from_secs(120)) } else { run_wsl(&["--terminate", DISTRO], Duration::from_secs(60)) };
    if out.ok() {
        Ok(())
    } else {
        Err(out.problem())
    }
}

/// Something has the disk open (WSL's VM, a moment after the distro stopped): sharing violation.
fn in_use(p: &Path) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        match std::fs::OpenOptions::new().read(true).share_mode(0).open(p) {
            Ok(_) => false,
            Err(e) => e.raw_os_error() == Some(32), // ERROR_SHARING_VIOLATION
        }
    }
    #[cfg(not(windows))]
    {
        let _ = p;
        false
    }
}

/// Waits until nothing has the disk open; false: still open after `within`.
pub fn wait_released(p: &Path, within: Duration) -> bool {
    let until = Instant::now() + within;
    while in_use(p) {
        if Instant::now() >= until {
            return false;
        }
        std::thread::sleep(Duration::from_millis(500));
    }
    true
}

#[derive(Debug, PartialEq, Eq)]
pub enum CompactError {
    /// The user said no to Windows' permission prompt.
    Refused,
    Failed(String),
}

/// A text in single quotes for PowerShell, which also takes the typographic ones (‘ ’ ‚ ‛) as
/// quotes: each is doubled, as ' is.
fn ps_quote(s: &str) -> String {
    let mut q = String::from("'");
    for c in s.chars() {
        if matches!(c, '\'' | '\u{2018}' | '\u{2019}' | '\u{201A}' | '\u{201B}') {
            q.push(c);
        }
        q.push(c);
    }
    q.push('\'');
    q
}

/// What the elevated PowerShell runs: diskpart's `compact vdisk` on the disk, read-only attached,
/// detached again also when the compaction fails. diskpart reads its script in the console's code
/// page, so a path with other letters goes as its short (8.3) name. Its output goes to `log`.
pub fn compact_script(vhdx: &Path, log: &Path) -> String {
    format!(
        r#"$v = {v}
if ($v -match '[^ -~]') {{ $v = (New-Object -ComObject Scripting.FileSystemObject).GetFile($v).ShortPath }}
$dp = "$env:SystemRoot\System32\diskpart.exe"
$s = [IO.Path]::GetTempFileName()
Set-Content -LiteralPath $s -Encoding ASCII -Value @("select vdisk file=""$v""", 'attach vdisk readonly', 'compact vdisk', 'detach vdisk')
$out = & $dp /s $s 2>&1 | Out-String
$code = $LASTEXITCODE
if ($code -ne 0) {{
  Set-Content -LiteralPath $s -Encoding ASCII -Value @("select vdisk file=""$v""", 'detach vdisk')
  & $dp /s $s 2>&1 | Out-Null
}}
Remove-Item -LiteralPath $s -ErrorAction SilentlyContinue
Set-Content -LiteralPath {log} -Value $out -Encoding UTF8
exit $code
"#,
        v = ps_quote(&vhdx.to_string_lossy()),
        log = ps_quote(&log.to_string_lossy()),
    )
}

/// PowerShell's -EncodedCommand: base64 of UTF-16LE (no quoting of paths on any command line).
pub fn encoded_command(script: &str) -> String {
    let bytes: Vec<u8> = script.encode_utf16().flat_map(u16::to_le_bytes).collect();
    base64(&bytes)
}

fn base64(b: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut s = String::with_capacity(b.len().div_ceil(3) * 4);
    for c in b.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..4 {
            s.push(if i <= c.len() { T[(n >> (18 - 6 * i) & 63) as usize] as char } else { '=' });
        }
    }
    s
}

fn powershell() -> PathBuf {
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    PathBuf::from(&root).join(r"System32\WindowsPowerShell\v1.0\powershell.exe")
}

/// A PowerShell command that runs `script` in an elevated PowerShell (Windows asks) and exits with
/// its exit code; 1223 (ERROR_CANCELLED) when the user said no (in the exception or one inside it).
pub fn elevated(script: &str) -> String {
    format!(
        r#"$a = '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-EncodedCommand','{}'
try {{ $p = Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -ArgumentList $a -Verb RunAs -WindowStyle Hidden -Wait -PassThru }}
catch {{ $e = $_.Exception; while ($e) {{ if ($e.NativeErrorCode -eq 1223) {{ exit 1223 }}; $e = $e.InnerException }}; [Console]::Error.WriteLine($_.Exception.Message); exit 1 }}
exit $p.ExitCode"#,
        encoded_command(script)
    )
}

/// diskpart's `compact vdisk`, elevated: Windows asks the user (UAC), which is the consent; the
/// distro must be stopped and the disk released (`wait_released`).
pub fn compact_disk(vhdx: &Path) -> Result<(), CompactError> {
    if !cfg!(windows) {
        return Err(CompactError::Failed("Only on Windows".into()));
    }
    let dir = dir_hint();
    let log = dir.join("compact.log");
    let _ = std::fs::remove_file(&log);
    let mut c = Command::new(powershell());
    c.args(["-NoProfile", "-NonInteractive", "-Command", &elevated(&compact_script(vhdx, &log))]);
    let out = docker::run_program(c, Duration::from_secs(3600));
    let said = std::fs::read(&log).map(|b| String::from_utf8_lossy(&b).trim_start_matches('\u{feff}').trim().to_string()).unwrap_or_default();
    let _ = std::fs::remove_file(&log);
    match out.code {
        Some(0) => Ok(()),
        Some(1223) => Err(CompactError::Refused),
        _ if !said.is_empty() => Err(CompactError::Failed(said)),
        _ => Err(CompactError::Failed(out.problem())),
    }
}

// ---- the address pool ----

/// Windows' IPv4 routes (`route print -4`): (network, netmask). Every line that starts with two
/// addresses; the headers are in the system's language and don't.
pub fn parse_routes(out: &str) -> Vec<(Ipv4Addr, Ipv4Addr)> {
    out.lines()
        .filter_map(|l| {
            let mut w = l.split_whitespace();
            let net: Ipv4Addr = w.next()?.parse().ok()?;
            let mask: Ipv4Addr = w.next()?.parse().ok()?;
            Some((net, mask))
        })
        .collect()
}

fn windows_routes() -> Vec<(Ipv4Addr, Ipv4Addr)> {
    if !cfg!(windows) {
        return Vec::new();
    }
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let mut c = Command::new(PathBuf::from(root).join("System32").join("route.exe"));
    c.args(["print", "-4"]);
    parse_routes(&docker::run_program(c, Duration::from_secs(10)).stdout)
}

fn cidr(s: &str) -> (u32, u32) {
    let (a, len) = s.split_once('/').expect("a/len");
    let len: u32 = len.parse().expect("len");
    (u32::from(a.parse::<Ipv4Addr>().expect("address")), if len == 0 { 0 } else { u32::MAX << (32 - len) })
}

/// The routes that can overlap a pool: the default route, multicast and broadcast routes cover
/// everything and don't count.
fn relevant_routes(routes: &[(Ipv4Addr, Ipv4Addr)]) -> Vec<(u32, u32)> {
    routes
        .iter()
        .map(|(n, m)| (u32::from(*n), u32::from(*m)))
        .filter(|(n, m)| *m != 0 && (*n >> 28) != 0xE && *n != u32::MAX)
        .collect()
}

/// The first relevant route `pool` overlaps.
fn overlapping(pool: &str, relevant: &[(u32, u32)]) -> Option<(u32, u32)> {
    let (pn, pm) = cidr(pool);
    relevant.iter().copied().find(|(n, m)| {
        let common = pm & m;
        pn & common == n & common
    })
}

/// The first pool no route overlaps (a VPN's or the LAN's 10.x). None overlapping-free: the first.
pub fn pick_pool(routes: &[(Ipv4Addr, Ipv4Addr)]) -> &'static str {
    let relevant = relevant_routes(routes);
    POOLS.iter().find(|p| overlapping(p, &relevant).is_none()).copied().unwrap_or(POOLS[0])
}

/// A pool the user typed: `a.b.0.0/16` (what the engine's rules handle) in a private range, and no
/// route of this computer overlapping it (else containers couldn't reach that network).
pub fn check_pool(pool: &str, routes: &[(Ipv4Addr, Ipv4Addr)]) -> Result<(), String> {
    let o = pool
        .strip_suffix("/16")
        .and_then(|a| a.parse::<Ipv4Addr>().ok())
        .map(|a| a.octets())
        .filter(|o| o[2] == 0 && o[3] == 0)
        .ok_or(format!("\"{pool}\" isn't an address pool like 10.213.0.0/16 (a /16 whose last two numbers are 0)."))?;
    let private = o[0] == 10 || (o[0] == 172 && (16..=31).contains(&o[1])) || (o[0] == 192 && o[1] == 168);
    if !private {
        return Err("Use a private range: 10.x.0.0/16, 172.16.0.0/16 to 172.31.0.0/16, or 192.168.0.0/16.".into());
    }
    if let Some((n, m)) = overlapping(pool, &relevant_routes(routes)) {
        return Err(format!(
            "{pool} overlaps a network this computer reaches ({}/{}, a VPN or the local network, for example), so containers couldn't reach it. Pick another.",
            Ipv4Addr::from(n),
            m.count_ones()
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_what_blocks_wsl() {
        let hv = wsl_blocker("Please enable the Virtual Machine Platform Windows feature.
Kód chyby: Wsl/Service/CreateInstance/HCS_E_HYPERV_NOT_INSTALLED");
        assert!(hv.can_install);
        assert_eq!(hv.link.as_deref(), Some("https://aka.ms/enablevirtualization"));
        let missing = wsl_blocker("Error code: Wsl/WSL_E_WSL_OPTIONAL_COMPONENT_REQUIRED");
        assert!(missing.can_install);
        assert_eq!(missing.text, "WSL isn't installed on this computer.");
        let policy = wsl_blocker("Error code: Wsl/Service/WSL_E_DISABLED_BY_POLICY");
        assert!(!policy.can_install);
        assert!(policy.text.contains("policy"));
        let other = wsl_blocker("Error code: Wsl/Service/E_ACCESSDENIED");
        assert!(!other.can_install);
        assert!(other.text.contains("E_ACCESSDENIED"));
        // Listing failed: an unknown code stays as it is, a message without one offers the setup.
        assert!(!listing_blocker("Error code: Wsl/Service/E_ACCESSDENIED").can_install);
        let old = listing_blocker("Subsystém Windows pro Linux nemá nainstalované žádné distribuce.");
        assert!(old.can_install);
        assert!(old.text.ends_with("Install WSL may fix it."));
        assert!(!listing_blocker("Error code: Wsl/Service/WSL_E_DISABLED_BY_POLICY").can_install);
    }

    #[test]
    fn reads_windows_routes() {
        // Recorded shape (route print -4 on a Czech Windows 11, shortened).
        let out = "===========================================================================
Seznam rozhraní
 12...00 15 5d 01 02 03 ......Hyper-V Virtual Ethernet Adapter
===========================================================================

Tabulka směrování IPv4
===========================================================================
Aktivní směrování:
Cíl v síti        Síťová maska        Brána        Rozhraní    Metrika
          0.0.0.0          0.0.0.0      192.168.1.1    192.168.1.50     25
        127.0.0.0        255.0.0.0         On-link         127.0.0.1    331
      172.28.192.0    255.255.240.0         On-link      172.28.192.1   5256
        224.0.0.0        240.0.0.0         On-link         127.0.0.1    331
  255.255.255.255  255.255.255.255         On-link         127.0.0.1    331
===========================================================================
Trvalé trasy:
  Žádné
";
        let r = parse_routes(out);
        assert_eq!(r.len(), 5);
        assert_eq!(r[2], ("172.28.192.0".parse().unwrap(), "255.255.240.0".parse().unwrap()));
        assert_eq!(pick_pool(&r), "10.213.0.0/16", "nothing in 10.x");
    }

    #[test]
    fn picks_a_pool_no_route_overlaps() {
        let r = |n: &str, m: &str| (n.parse().unwrap(), m.parse().unwrap());
        // A company VPN over all of 10.213.x, a host route inside the next one.
        let routes = [r("10.213.0.0", "255.255.0.0"), r("10.198.7.4", "255.255.255.255")];
        assert_eq!(pick_pool(&routes), "10.247.0.0/16");
        // A VPN taking all of 10/8: nothing is free, the first is used.
        assert_eq!(pick_pool(&[r("10.0.0.0", "255.0.0.0")]), "10.213.0.0/16");
        // The default route, multicast and broadcast don't count.
        let wide = [r("0.0.0.0", "0.0.0.0"), r("224.0.0.0", "240.0.0.0"), r("255.255.255.255", "255.255.255.255")];
        assert_eq!(pick_pool(&wide), "10.213.0.0/16");
    }

    #[test]
    fn reads_the_status_line() {
        let kv = parse_status("version=2.1.0 running=yes pool=10.213.0.0/16 uplink=eth0 rules=ok config=custom restored=\n");
        assert_eq!(kv.len(), 7);
        assert_eq!(kv[2], ("pool".into(), "10.213.0.0/16".into()));
        assert_eq!(kv[5], ("config".into(), "custom".into()));
        assert_eq!(kv[6], ("restored".into(), String::new()));
    }

    #[test]
    fn checks_daemon_settings() {
        let ok = |s: &str| check_settings(&serde_json::from_str(s).unwrap());
        assert!(ok("{}").is_ok());
        assert!(ok(r#"{"registry-mirrors": ["https://mirror.gcr.io", "http://10.0.0.5:5000/"], "insecure-registries": ["registry.local:5000", "10.0.0.0/8", "myreg"], "log-driver": "local", "log-opts": {"max-size": "20m", "max-file": "3"}, "debug": true}"#).is_ok());
        for k in LOCKED_KEYS {
            let e = ok(&format!(r#"{{"{k}": 1}}"#)).unwrap_err();
            assert!(e.contains("set by Pierside itself"), "{k}: {e}");
        }
        assert!(ok(r#"{"default-address-pools": []}"#).unwrap_err().contains("address pool instead"));
        assert!(ok("[]").unwrap_err().contains("JSON object"));
        assert!(ok(r#"{"registry-mirrors": "https://x"}"#).unwrap_err().contains("must be a list"));
        assert!(ok(r#"{"registry-mirrors": ["mirror.gcr.io"]}"#).unwrap_err().contains("isn't an address"));
        assert!(ok(r#"{"registry-mirrors": ["https://"]}"#).is_err());
        assert!(ok(r#"{"registry-mirrors": [5]}"#).unwrap_err().contains("list of texts"));
        assert!(ok(r#"{"insecure-registries": ["http://reg:5000"]}"#).is_err(), "no scheme");
        assert!(ok(r#"{"insecure-registries": ["reg:99999"]}"#).is_err());
        assert!(ok(r#"{"insecure-registries": ["10.0.0.0/40"]}"#).is_err());
        assert!(ok(r#"{"insecure-registries": ["my reg"]}"#).is_err());
        assert!(ok(r#"{"log-driver": 1}"#).is_err());
        assert!(ok(r#"{"log-driver": "nope"}"#).unwrap_err().contains("isn't a log driver"));
        assert!(ok(r#"{"log-driver": "grafana/loki-docker-driver:latest"}"#).is_ok(), "a plugin");
        assert!(ok(r#"{"log-opts": {"max-file": 3}}"#).unwrap_err().contains("texts only"));
    }

    #[test]
    fn checks_a_typed_pool() {
        let r = |n: &str, m: &str| (n.parse().unwrap(), m.parse().unwrap());
        let routes = [r("0.0.0.0", "0.0.0.0"), r("192.168.1.0", "255.255.255.0"), r("10.8.0.0", "255.255.0.0")];
        assert!(check_pool("10.77.0.0/16", &routes).is_ok());
        assert!(check_pool("172.20.0.0/16", &routes).is_ok());
        let e = check_pool("192.168.0.0/16", &routes).unwrap_err();
        assert!(e.contains("192.168.1.0/24"), "{e}");
        assert!(check_pool("10.8.0.0/16", &routes).unwrap_err().contains("10.8.0.0/16"));
        assert!(check_pool("10.77.1.0/16", &routes).unwrap_err().contains("isn't an address pool"));
        assert!(check_pool("10.77.0.0/24", &routes).is_err());
        assert!(check_pool("10.77.0.0", &routes).is_err());
        assert!(check_pool("8.8.0.0/16", &routes).unwrap_err().contains("private range"));
        assert!(check_pool("172.32.0.0/16", &routes).unwrap_err().contains("private range"));
    }

    #[test]
    fn says_what_dockerd_refused() {
        let p = "pierside-engine: unable to configure the Docker daemon with file /etc/pierside/daemon.json.part: the following directives don't match any configuration option: nope";
        assert_eq!(dockerd_says(p), "The following directives don't match any configuration option: nope");
        assert_eq!(dockerd_says("pierside-engine: not an address pool: x"), "Not an address pool: x");
        // Recorded (dockerd 29.10, "storage-driver": "nope").
        let failed = r#"pierside-engine: dockerd stopped while starting; /var/log/pierside-engine.log: time="2026-12-16T23:20:49.098470755Z" level=info msg="Daemon shutdown complete" error="failed to start daemon: configured driver \"nope\" not available: unavailable" failed to start daemon: configured driver "nope" not available: unavailable"#;
        assert_eq!(start_error(failed), r#"dockerd didn't start: configured driver "nope" not available: unavailable"#);
        assert_eq!(start_error("pierside-engine: dockerd didn't answer within a minute"), "Dockerd didn't answer within a minute");
    }

    #[test]
    fn outcome_for_the_ui() {
        assert_eq!(serde_json::to_string(&Outcome::Applied { pool: None }).unwrap(), r#"{"kind":"applied","pool":null}"#);
        assert_eq!(serde_json::to_string(&Outcome::CompactRefused).unwrap(), r#"{"kind":"compactRefused"}"#);
        let c = Outcome::Compacted { before: 10, after: 4 };
        assert_eq!(serde_json::from_str::<Outcome>(&serde_json::to_string(&c).unwrap()).unwrap(), c);
    }

    #[test]
    fn compaction_script() {
        assert_eq!(base64(b"Man"), "TWFu");
        assert_eq!(base64(b"Ma"), "TWE=");
        assert_eq!(base64(b"M"), "TQ==");
        assert_eq!(base64(b""), "");
        // "a" in UTF-16LE.
        assert_eq!(encoded_command("a"), "YQA=");
        let s = compact_script(Path::new(r"C:\Users\Jiří O'Brien\AppData\Local\dev.pierside.desktop\engine\distro\ext4.vhdx"), Path::new(r"C:\x\compact.log"));
        assert!(s.starts_with(r"$v = 'C:\Users\Jiří O''Brien\AppData"), "{s}");
        assert_eq!(ps_quote("a’b‘c'd"), "'a’’b‘‘c''d'");
        assert!(s.contains("'compact vdisk'") && s.contains("'attach vdisk readonly'"));
        assert!(s.contains(r"Set-Content -LiteralPath 'C:\x\compact.log'"));
        // PowerShell's own parser takes both scripts (Windows; the script comes in the environment).
        if cfg!(windows) {
            let check = r#"$e = $null; [void][System.Management.Automation.Language.Parser]::ParseInput($env:PS_CHECK, [ref]$null, [ref]$e); $e | ForEach-Object { $_.Message }; exit $e.Count"#;
            for script in [s.clone(), elevated(&s)] {
                let mut c = Command::new(powershell());
                c.args(["-NoProfile", "-NonInteractive", "-Command", check]).env("PS_CHECK", &script);
                let out = docker::run_program(c, Duration::from_secs(60));
                assert!(out.ok(), "{}\n{script}", out.problem());
            }
            // The encoded script decodes back (PowerShell's own reading of -EncodedCommand): ř and ’
            // are one character each there (the console's code page would garble printing them).
            let mut c = Command::new(powershell());
            c.args(["-NoProfile", "-NonInteractive", "-EncodedCommand", &encoded_command(&format!("exit {}.Length", ps_quote("Jiří O’Brien's")))]);
            assert_eq!(docker::run_program(c, Duration::from_secs(60)).code, Some(14));
        }
    }

    /// Live, Windows with WSL2: the engine's settings on a throwaway install. Takes two rootfs files
    /// (an engine from before the settings, and this one): PIERSIDE_TEST_ROOTFS_OLD / _NEW. Covers the
    /// update from the old (its /etc/docker/daemon.json goes, a container survives), saving, dockerd's
    /// and Pierside's refusals, a restart that fails and is reverted, the address pool (refused with a
    /// network, then changed: new networks, rules, outbound traffic), trim, info and reset.
    /// `cargo test live_settings -- --ignored --nocapture --test-threads 1`
    #[test]
    #[ignore]
    fn live_settings() {
        assert!(listed().unwrap().is_none(), "a pierside-engine is installed: this test would remove it");
        let old = PathBuf::from(std::env::var("PIERSIDE_TEST_ROOTFS_OLD").expect("PIERSIDE_TEST_ROOTFS_OLD"));
        let new = PathBuf::from(std::env::var("PIERSIDE_TEST_ROOTFS_NEW").expect("PIERSIDE_TEST_ROOTFS_NEW"));
        let dir = std::env::temp_dir().join(format!("pierside-settings-test-{}", std::process::id()));
        set_dir(dir.clone());
        let sh = |cmd: &str| run_wsl(&["-d", DISTRO, "-u", "root", "--exec", "sh", "-c", cmd], LONG);
        let docker = |args: &[&str]| {
            let mut v = vec!["-d", DISTRO, "--exec", "docker"];
            v.extend_from_slice(args);
            run_wsl(&v, LONG)
        };
        let mut keep = None;
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            import(&dir, &old).unwrap_or_else(|p| panic!("{p:?}"));
            keep = Some(wsl_command(&["-d", DISTRO, "--exec", "cat"]).unwrap().stdin(Stdio::piped()).stdout(Stdio::null()).spawn().unwrap());
            start().unwrap_or_else(|p| panic!("{p:?}"));
            assert!(sh("test -f /etc/docker/daemon.json").ok(), "the old engine has it");
            let ran = docker(&["run", "-d", "--restart", "always", "--name", "keep", "alpine:3.25", "sleep", "1d"]);
            assert!(ran.ok(), "{}", ran.problem());

            // The update: the old file goes (the old manifest lists it, the new rootfs hasn't it).
            stop().unwrap();
            apply_update(&new).unwrap();
            start().unwrap_or_else(|p| panic!("{p:?}"));
            assert!(!sh("test -e /etc/docker/daemon.json").ok(), "removed by the update");
            let labels = docker(&["info", "--format", "{{json .Labels}}"]);
            assert!(labels.stdout.contains("com.pierside.engine=1"), "{}", labels.problem());
            assert_eq!(docker(&["inspect", "-f", "{{.State.Running}}", "keep"]).stdout.trim(), "true");
            let st = status();
            assert!(st.running && st.rules_ok == Some(true) && st.config_custom == Some(false), "{st:?}");

            let s = settings().unwrap();
            println!("{s:?}");
            assert_eq!(s.daemon_text, "{}");
            assert!(s.running && s.networks == Some(vec![]) && s.pool.is_some());
            assert!(s.used_bytes.unwrap() > 0 && s.memory_bytes.unwrap() > 0 && s.cpus.unwrap() > 0);
            let pool0 = s.pool.unwrap();

            // Saved and in use after a restart.
            save_settings("{\"registry-mirrors\": [\"https://mirror.gcr.io\"]}").unwrap();
            let steps = std::cell::RefCell::new(Vec::<String>::new());
            let report = |t: &str| steps.borrow_mut().push(t.to_string());
            assert_eq!(restart_with(None, &report), Outcome::Applied { pool: None });
            println!("steps {:?}", steps.borrow());
            let mirrors = || docker(&["info", "--format", "{{json .RegistryConfig.Mirrors}}"]).stdout;
            assert!(mirrors().contains("mirror.gcr.io"), "{}", mirrors());
            assert_eq!(status().config_custom, Some(true));
            assert_eq!(docker(&["inspect", "-f", "{{.State.Running}}", "keep"]).stdout.trim(), "true", "back by its restart policy");

            // Refused before anything changes: by Pierside, by dockerd.
            assert!(save_settings("{\"bridge\": \"docker0\"}").unwrap_err().contains("set by Pierside"));
            let e = save_settings("{\"nope\": 1}").unwrap_err();
            assert!(e.contains("don't match any configuration option"), "{e}");
            assert!(save_settings("{").unwrap_err().contains("valid JSON"));
            assert!(mirrors().contains("mirror.gcr.io"), "unchanged");

            // dockerd's check lets an unknown storage driver through; its start doesn't: put back.
            save_settings("{\"storage-driver\": \"nope\"}").unwrap();
            let o = restart_with(None, &|_| {});
            println!("{o:?}");
            assert!(matches!(o, Outcome::Reverted { .. }), "{o:?}");
            assert!(mirrors().contains("mirror.gcr.io"), "the earlier settings are back");
            assert!(status().running);

            // The pool: refused while the engine has a network of its own, then changed.
            let other = if pool0 == "10.77.0.0/16" { "10.78.0.0/16" } else { "10.77.0.0/16" };
            assert!(docker(&["network", "create", "n1"]).ok());
            let e = check_pool_change(other).unwrap_err();
            assert!(e.contains("n1"), "{e}");
            assert!(docker(&["network", "rm", "n1"]).ok());
            check_pool_change(other).unwrap();
            save_settings(&settings().unwrap().daemon_text).unwrap();
            assert_eq!(restart_with(Some(other), &|_| {}), Outcome::Applied { pool: Some(other.into()) });
            assert_eq!(status().pool.as_deref(), Some(other));
            let prefix = other.trim_end_matches(".0.0/16");
            let addrs = sh("ip -4 -o addr show dev pierside0").stdout;
            assert!(addrs.contains(&format!("{prefix}.0.1/24")) && addrs.lines().count() == 1, "{addrs}");
            assert!(docker(&["network", "create", "n2"]).ok());
            let subnet = docker(&["network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}", "n2"]).stdout;
            assert!(subnet.starts_with(prefix), "{subnet}");
            assert!(script(&["rules", "--check"], Duration::from_secs(30)).ok());
            let out = docker(&["run", "--rm", "--network", "n2", "alpine:3.25", "wget", "-qO-", "-T", "15", "http://example.com"]);
            assert!(out.ok() && out.stdout.contains("<html"), "outbound: {}", out.problem());
            let out = docker(&["run", "--rm", "alpine:3.25", "wget", "-qO-", "-T", "15", "http://example.com"]);
            assert!(out.ok() && out.stdout.contains("<html"), "outbound on the default bridge: {}", out.problem());
            assert_eq!(docker(&["inspect", "-f", "{{.State.Running}}", "keep"]).stdout.trim(), "true");
            assert!(docker(&["network", "rm", "n2"]).ok());

            let t = script(&["trim"], LONG);
            println!("trim: {} {}", t.stdout.trim(), t.stderr.trim());

            // Reset.
            save_settings("{}").unwrap();
            assert_eq!(restart_with(None, &|_| {}), Outcome::Applied { pool: None });
            assert_eq!(status().config_custom, Some(false));
            assert_eq!(mirrors().trim(), "[]");
        }));
        if let Some(mut c) = keep.take() {
            let _ = stop();
            drop(c.stdin.take());
            let _ = c.wait();
        }
        remove().unwrap();
        let _ = std::fs::remove_dir_all(&dir);
        if let Err(e) = result {
            std::panic::resume_unwind(e);
        }
    }

    /// The pipe's access rules as SDDL (D:…). Opening it connects as a client: one relay comes and goes.
    #[cfg(windows)]
    fn pipe_dacl() -> String {
        use windows_sys::Win32::Foundation::LocalFree;
        use windows_sys::Win32::Security::Authorization::{ConvertSecurityDescriptorToStringSecurityDescriptorW, GetNamedSecurityInfoW, SE_FILE_OBJECT};
        use windows_sys::Win32::Security::DACL_SECURITY_INFORMATION;
        let name: Vec<u16> = crate::cli_pipe::PIPE.encode_utf16().chain(std::iter::once(0)).collect();
        unsafe {
            let mut sd = std::ptr::null_mut();
            let e = GetNamedSecurityInfoW(name.as_ptr(), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut(), &mut sd);
            assert_eq!(e, 0, "GetNamedSecurityInfoW");
            let mut text = std::ptr::null_mut();
            assert!(ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, DACL_SECURITY_INFORMATION, &mut text, std::ptr::null_mut()) != 0);
            let mut n = 0;
            while *text.add(n) != 0 {
                n += 1;
            }
            let s = String::from_utf16_lossy(std::slice::from_raw_parts(text, n));
            LocalFree(text.cast());
            LocalFree(sd);
            s
        }
    }

    /// Live, Windows: the user's docker CLI through the named pipe (cli_pipe.rs) and the `pierside`
    /// context (cli_context.rs) on a throwaway engine. PIERSIDE_TEST_ROOTFS = a rootfs
    /// (make.ps1 engine-rootfs), PIERSIDE_TEST_CLI = the unpacked docker CLI download (make.ps1
    /// engine-cli, then tar -xzf). The CLI's config goes to a temp folder (DOCKER_CONFIG).
    /// `cargo test live_cli_pipe -- --ignored --nocapture --test-threads 1`
    #[cfg(windows)]
    #[test]
    #[ignore]
    fn live_cli_pipe() {
        use crate::{cli_context, cli_pipe};
        use std::io::Read as _;
        assert!(listed().unwrap().is_none(), "a pierside-engine is installed: this test would remove it");
        let rootfs = PathBuf::from(std::env::var("PIERSIDE_TEST_ROOTFS").expect("PIERSIDE_TEST_ROOTFS"));
        let cli = PathBuf::from(std::env::var("PIERSIDE_TEST_CLI").expect("PIERSIDE_TEST_CLI"));
        let exe = cli.join("docker.exe");
        let dir = std::env::temp_dir().join(format!("pierside-pipe-test-{}", std::process::id()));
        let config = dir.join("docker-config");
        std::fs::create_dir_all(&config).unwrap();
        let plugins = serde_json::json!({ "cliPluginsExtraDirs": [cli.join("cli-plugins")] });
        std::fs::write(config.join("config.json"), plugins.to_string()).unwrap();
        std::env::set_var("DOCKER_CONFIG", &config);
        std::env::remove_var("DOCKER_HOST");
        std::env::remove_var("DOCKER_CONTEXT");
        set_dir(dir.clone());
        let dk = |args: &[&str]| docker::run_cli_default(&exe, &[&["--context", "pierside"], args].concat(), LONG);
        let in_distro = |cmd: &str| run_wsl(&["-d", DISTRO, "-u", "root", "--exec", "sh", "-c", cmd], LONG);
        let mut keep = None;
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            import(&dir, &rootfs).unwrap_or_else(|p| panic!("{p:?}"));
            keep = Some(wsl_command(&["-d", DISTRO, "--exec", "cat"]).unwrap().stdin(Stdio::piped()).stdout(Stdio::null()).spawn().unwrap());
            start().unwrap_or_else(|p| panic!("{p:?}"));

            // The context: made, ours, never current until asked; the app then avoids its own pipe.
            assert_eq!(cli_context::found(&exe), Ok(cli_context::Found::Missing));
            cli_context::ensure(&exe).unwrap();
            assert_eq!(cli_context::found(&exe), Ok(cli_context::Found::Ours));
            assert_eq!(cli_context::current_name(), None);
            assert!(!cli_context::app_would_use_ours(&exe, &Choice::Context(None)));
            assert!(cli_context::app_would_use_ours(&exe, &Choice::Context(Some("pierside".into()))));

            // No pipe yet: the CLI says so the way Docker Desktop's does when it isn't running.
            let off = dk(&["version", "--format", "{{.Server.Version}}"]);
            assert!(!off.ok() && docker::engine_down(&off), "{}", off.problem());

            cli_pipe::serve();
            for _ in 0..50 {
                if cli_pipe::state() == cli_pipe::PipeState::Serving {
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            assert_eq!(cli_pipe::state(), cli_pipe::PipeState::Serving);
            let v = dk(&["version", "--format", "{{.Server.Version}}"]);
            assert!(v.ok() && !v.stdout.trim().is_empty(), "{}", v.problem());
            println!("server {}", v.stdout.trim());

            // What a connection costs: the pipe against wsl.exe --exec docker.
            let t = Instant::now();
            for _ in 0..5 {
                assert!(dk(&["ps"]).ok());
            }
            let pipe_ms = t.elapsed().as_millis() / 5;
            let t = Instant::now();
            for _ in 0..5 {
                assert!(run_wsl(&["-d", DISTRO, "--exec", "docker", "ps"], LONG).ok());
            }
            println!("docker ps: pipe {pipe_ms} ms, wsl --exec {} ms", t.elapsed().as_millis() / 5);

            let hi = dk(&["run", "--rm", "alpine:3.25", "echo", "hi"]);
            assert_eq!(hi.stdout.trim(), "hi", "{}", hi.problem());

            // Hijacked streams: stdin into a container and its output back.
            let mut c = docker::cli_default_command(&exe, &["--context", "pierside", "run", "-i", "--rm", "alpine:3.25", "sh", "-c", "cat; echo done"]);
            c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
            let mut child = c.spawn().unwrap();
            // Fails instead of hanging when the end of stdin doesn't reach the container.
            let pid = child.id();
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_secs(60));
                let _ = Command::new("taskkill").args(["/F", "/T", "/PID", &pid.to_string()]).output();
            });
            child.stdin.take().unwrap().write_all(b"from stdin\n").unwrap();
            let mut out = String::new();
            child.stdout.take().unwrap().read_to_string(&mut out).unwrap();
            assert!(child.wait().unwrap().success());
            assert_eq!(out, "from stdin\ndone\n");

            assert!(dk(&["run", "-d", "--name", "pipe-t", "alpine:3.25", "sh", "-c", "while true; do date; sleep 1; done"]).ok());
            let e = dk(&["exec", "pipe-t", "sh", "-c", "echo in-exec"]);
            assert_eq!(e.stdout.trim(), "in-exec", "{}", e.problem());

            // A followed log cut by the client: its relay ends in the distro too.
            let mut f = docker::cli_default_command(&exe, &["--context", "pierside", "logs", "-f", "pipe-t"]);
            f.stdout(Stdio::null()).stderr(Stdio::null());
            let mut follow = f.spawn().unwrap();
            std::thread::sleep(Duration::from_secs(3));
            assert!(in_distro("pgrep -f 'system dial-stdi[o]'").stdout.lines().count() >= 1, "a relay while following");
            follow.kill().unwrap();
            let _ = follow.wait();
            let mut left = String::new();
            for _ in 0..20 {
                std::thread::sleep(Duration::from_millis(500));
                left = in_distro("pgrep -fl 'system dial-stdi[o]' || true").stdout;
                if left.trim().is_empty() {
                    break;
                }
            }
            assert!(left.trim().is_empty(), "relays left: {left}");
            assert!(dk(&["rm", "-f", "pipe-t"]).ok());

            // Compose and a build, through the plugins in the downloaded CLI's folder.
            let project = dir.join("project");
            std::fs::create_dir_all(&project).unwrap();
            std::fs::write(project.join("compose.yaml"), "services:\n  s:\n    image: alpine:3.25\n    command: sleep 1d\n").unwrap();
            std::fs::write(project.join("Dockerfile"), "FROM alpine:3.25\nRUN echo built > /built\n").unwrap();
            let p = project.to_string_lossy().into_owned();
            let up = dk(&["compose", "--project-directory", &p, "-p", "pipe-t", "up", "-d"]);
            assert!(up.ok(), "{}", up.problem());
            let down = dk(&["compose", "--project-directory", &p, "-p", "pipe-t", "down"]);
            assert!(down.ok(), "{}", down.problem());
            let b = dk(&["build", "-q", "-t", "pipe-t:1", &p]);
            assert!(b.ok(), "{}", b.problem());
            assert_eq!(dk(&["run", "--rm", "pipe-t:1", "cat", "/built"]).stdout.trim(), "built");

            // Who may open the pipe.
            let acl = pipe_dacl();
            println!("pipe DACL: {acl}");
            assert!(acl.starts_with("D:P") && acl.contains(";;;SY)") && acl.matches("(A;").count() == 2 && !acl.contains(";;;WD)"), "{acl}");

            // The terminal's current context: only when asked, and the app then avoids it.
            cli_context::use_ours(&exe).unwrap();
            assert_eq!(cli_context::current_name().as_deref(), Some("pierside"));
            assert!(cli_context::app_would_use_ours(&exe, &Choice::Context(None)));

            // Another program holding the name: not served, said why.
            cli_pipe::stop();
            std::thread::sleep(Duration::from_millis(500));
            let squatter = tauri::async_runtime::block_on(async {
                tokio::net::windows::named_pipe::ServerOptions::new().first_pipe_instance(true).create(cli_pipe::PIPE)
            })
            .unwrap();
            cli_pipe::serve();
            std::thread::sleep(Duration::from_secs(1));
            let st = cli_pipe::state();
            assert!(matches!(&st, cli_pipe::PipeState::Failed { reason } if reason.contains("another program")), "{st:?}");
            drop(squatter);

            cli_context::remove(&exe).unwrap();
            assert_eq!(cli_context::found(&exe), Ok(cli_context::Found::Missing));
            assert_eq!(cli_context::current_name(), None, "back to default");
        }));
        cli_pipe::stop();
        if let Some(mut c) = keep.take() {
            let _ = stop();
            drop(c.stdin.take());
            let _ = c.wait();
        }
        let _ = run_wsl(&["--unregister", DISTRO], Duration::from_secs(180));
        let _ = std::fs::remove_dir_all(&dir);
        if let Err(e) = result {
            std::panic::resume_unwind(e);
        }
    }

    /// Live, Windows with UAC: compacts a throwaway VHDX (diskpart makes it). Press Yes at the prompt.
    /// `cargo test live_compact -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn live_compact() {
        let dir = std::env::temp_dir().join(format!("pierside-compact-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        set_dir(dir.clone());
        let v = dir.join("t.vhdx");
        let make = dir.join("make.txt");
        std::fs::write(&make, format!("create vdisk file=\"{}\" maximum=64 type=expandable\n", v.display())).unwrap();
        let mut c = Command::new("powershell.exe");
        c.args(["-NoProfile", "-Command", &format!("Start-Process diskpart -ArgumentList '/s','\"{}\"' -Verb RunAs -Wait", make.display())]);
        println!("{:?}", docker::run_program(c, Duration::from_secs(120)).problem());
        assert!(v.exists(), "diskpart made the test disk");
        assert!(wait_released(&v, Duration::from_secs(5)));
        let r = compact_disk(&v);
        println!("{r:?}");
        assert!(r.is_ok() || r == Err(CompactError::Refused));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn download_progress() {
        assert_eq!(progress(34_500_000, Some(107_000_000)), "34 of 107 MB");
        assert_eq!(progress(5_000_000, None), "5 MB");
        assert_eq!(progress(0, Some(10)), "0 of 1 MB");
        // With the speed: the time left in seconds, then in minutes (rounded up).
        assert_eq!(progress_line(100_000_000, Some(400_000_000), Some(12_000_000.0)), "100 of 400 MB · 12.0 MB/s · about 25 s left");
        assert_eq!(progress_line(0, Some(450_000_000), Some(2_500_000.0)), "0 of 450 MB · 2.5 MB/s · about 3 min left");
        assert_eq!(progress_line(5_000_000, None, Some(1_000_000.0)), "5 MB · 1.0 MB/s");
        assert_eq!(progress_line(5_000_000, Some(9_000_000), None), "5 of 9 MB");
        assert_eq!(progress_line(9_000_000, Some(9_000_000), Some(3_000_000.0)), "9 of 9 MB · 3.0 MB/s");
    }

    #[test]
    fn download_rate() {
        let t0 = Instant::now();
        let mut r = Rate::default();
        assert_eq!(r.add(t0, 0), None);
        // Under a second of samples: not known yet.
        assert_eq!(r.add(t0 + Duration::from_millis(500), 5_000_000), None);
        assert_eq!(r.add(t0 + Duration::from_secs(2), 20_000_000), Some(10_000_000.0));
        // Only the last few seconds count: an early burst is forgotten.
        r.add(t0 + Duration::from_secs(4), 22_000_000);
        r.add(t0 + Duration::from_secs(8), 26_000_000);
        let now = r.add(t0 + Duration::from_secs(9), 27_000_000).unwrap();
        assert!((now - 1_000_000.0).abs() < 1.0, "{now}");
    }

    #[test]
    fn updates_only_for_another_engine() {
        let rf = |v: &str, sha: &str, url: bool| Rootfs {
            version: v.into(),
            sha256: sha.into(),
            bytes: None,
            source: if url { Source::Url("https://x/e.tar.gz".into()) } else { Source::File("e.tar.gz".into()) },
        };
        let had = Installed { version: "a1b2".into(), sha256: "s1".into() };
        assert!(needs_update(None, &rf("a1b2", "s1", true)), "no record");
        assert!(!needs_update(Some(&had), &rf("a1b2", "s2", true)), "a release rebuilt the same engine");
        assert!(needs_update(Some(&had), &rf("c3d4", "s2", true)), "the engine changed");
        assert!(needs_update(Some(&had), &rf("a1b2", "s2", false)), "a local build changed");
        assert!(!needs_update(Some(&had), &rf("a1b2", "s1", false)));
    }

    /// Live, Windows with WSL2 and a rootfs built (make.ps1 engine-rootfs): installs the real
    /// `pierside-engine` from app/engine/out, starts it, runs a container with outbound traffic, stops
    /// it, updates it in place (the same file), and removes it. Refuses when one is installed already.
    /// `cargo test live_engine -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn live_engine() {
        assert!(listed().unwrap().is_none(), "a pierside-engine is installed: this test would remove it");
        let out = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../engine/out");
        let file = std::fs::read_dir(&out)
            .expect("app/engine/out (make.ps1 engine-rootfs)")
            .filter_map(|e| e.ok().map(|e| e.path()))
            .find(|p| p.to_string_lossy().ends_with("-x86_64.tar.gz"))
            .expect("a rootfs in app/engine/out");
        std::env::set_var("PIERSIDE_ENGINE_ROOTFS", &file);
        let dir = std::env::temp_dir().join(format!("pierside-engine-test-{}", std::process::id()));
        set_dir(dir.clone());
        let keepalive = std::cell::RefCell::new(None::<std::process::Child>);
        let keep = || {
            if keepalive.borrow().is_none() {
                let c = wsl_command(&["-d", DISTRO, "--exec", "cat"]).unwrap().stdin(Stdio::piped()).stdout(Stdio::null()).spawn().unwrap();
                *keepalive.borrow_mut() = Some(c);
            }
        };
        let steps = std::cell::RefCell::new(Vec::<String>::new());
        let report = |s: Step| steps.borrow_mut().push(s.text);
        let t = Instant::now();
        let r = ensure(&report, &|| false, &keep);
        println!("install + start: {:?} in {:?}, steps {:?}", r.as_ref().err().map(|p| (&p.title, &p.detail)), t.elapsed(), steps.borrow());
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            assert!(r.is_ok());
            let st = status();
            println!("{st:?}");
            assert!(st.installed && st.running && st.rules_ok == Some(true), "{st:?}");
            let ran = run_wsl(&["-d", DISTRO, "--exec", "docker", "run", "--rm", "alpine:3.25", "wget", "-qO-", "-T", "15", "http://example.com"], LONG);
            assert!(ran.ok() && ran.stdout.contains("<html"), "outbound: {}", ran.problem());
            stop().unwrap();
            assert!(!status().running);
            // The same version again: nothing to do but start.
            steps.borrow_mut().clear();
            ensure(&report, &|| false, &keep).unwrap();
            assert_eq!(*steps.borrow(), ["Starting Pierside's engine"], "no update for the same file");
            // Another file (its record says otherwise): updated in place, then started.
            write_installed(&dir, &Installed { version: "old".into(), sha256: "old".into() }).unwrap();
            steps.borrow_mut().clear();
            ensure(&report, &|| false, &keep).unwrap();
            assert_eq!(*steps.borrow(), ["Updating Pierside's engine", "Starting Pierside's engine"]);
            assert!(status().running);
        }));
        if let Some(mut c) = keepalive.borrow_mut().take() {
            drop(c.stdin.take());
            let _ = c.wait();
        }
        remove().unwrap();
        assert!(listed().unwrap().is_none(), "removed");
        assert!(!dir.join("distro").exists());
        let _ = std::fs::remove_dir_all(&dir);
        if let Err(e) = result {
            std::panic::resume_unwind(e);
        }
    }

    /// Live, network: a real HTTPS download (rustls, a redirect) with a wrong checksum is refused and
    /// leaves nothing behind. `cargo test live_download -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn live_download() {
        let dir = std::env::temp_dir().join(format!("pierside-download-test-{}", std::process::id()));
        let steps = std::cell::RefCell::new(Vec::<String>::new());
        let url = "https://github.com/Hemi131/Pierside/releases/latest/download/latest.json";
        let r = download(url, &"0".repeat(64), &dir, "rootfs.tar.gz", "Downloading", &|s| steps.borrow_mut().push(s.detail.unwrap_or_default()), &|| false);
        println!("{r:?} {:?}", steps.borrow());
        assert!(r.unwrap_err().contains("isn't the file"), "reached the checksum");
        assert!(!dir.join("rootfs.tar.gz.part").exists() && !dir.join("rootfs.tar.gz").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn own_choice() {
        assert!(is_own(&Choice::Wsl(DISTRO.into())));
        assert!(!is_own(&Choice::Wsl("Ubuntu".into())));
        assert!(!is_own(&Choice::Context(None)));
    }
}
