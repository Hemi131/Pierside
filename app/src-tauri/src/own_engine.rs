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
use crate::wsl;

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

fn sha256_file(p: &Path) -> Result<String, String> {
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

fn dir_hint() -> PathBuf {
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
        Source::Url(url) => download(url, &rf.sha256, dir, text, report, cancelled)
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

fn download(url: &str, sha256: &str, dir: &Path, text: &str, report: &dyn Fn(Step), cancelled: &dyn Fn() -> bool) -> Result<PathBuf, String> {
    // As the updater does: rustls needs a crypto provider installed once per process.
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls::crypto::ring::default_provider().install_default();
    }
    std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    let part = dir.join("rootfs.tar.gz.part");
    let done = dir.join("rootfs.tar.gz");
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
            return Err(format!("The download isn't the engine this version of Pierside expects (sha256 {have}, expected {sha256})."));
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
    let mut c = wsl_command(&["-d", DISTRO, "-u", "root", "--exec", SCRIPT, "apply-update"])?;
    c.stdin(Stdio::from(file)).stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        c.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let out = c.output().map_err(|e| format!("can't run wsl.exe: {e}"))?;
    let o = Output { code: out.status.code(), stdout: String::from_utf8_lossy(&out.stdout).into_owned(), stderr: String::from_utf8_lossy(&out.stderr).into_owned() };
    if o.ok() {
        Ok(())
    } else {
        Err(o.problem())
    }
}

/// Start dockerd in the distro (it does nothing when it already runs). The pool is used only the
/// first time.
pub fn start() -> Result<(), Problem> {
    let pool = pick_pool(&windows_routes());
    let out = script(&["start", "--pool", pool], Duration::from_secs(120));
    if out.ok() {
        return Ok(());
    }
    Err(wsl_fail(
        "Pierside's engine didn't start",
        out.problem(),
        "Try again. If it keeps failing, its log is in the distro: wsl -d pierside-engine cat /var/log/pierside-engine.log",
    ))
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
    let _ = std::fs::remove_file(dir.join("rootfs.tar.gz"));
    let _ = std::fs::remove_file(dir.join("rootfs.tar.gz.part"));
    let _ = std::fs::remove_dir_all(distro_dir(&dir));
    Ok(())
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

/// The first pool no route overlaps (a VPN's or the LAN's 10.x). The default route, multicast and
/// broadcast routes cover everything and don't count. None overlapping-free: the first.
pub fn pick_pool(routes: &[(Ipv4Addr, Ipv4Addr)]) -> &'static str {
    let relevant: Vec<(u32, u32)> = routes
        .iter()
        .map(|(n, m)| (u32::from(*n), u32::from(*m)))
        .filter(|(n, m)| *m != 0 && (*n >> 28) != 0xE && *n != u32::MAX)
        .collect();
    POOLS
        .iter()
        .find(|p| {
            let (pn, pm) = cidr(p);
            !relevant.iter().any(|(n, m)| {
                let common = pm & m;
                pn & common == n & common
            })
        })
        .copied()
        .unwrap_or(POOLS[0])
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
        let kv = parse_status("version=2.1.0 running=yes pool=10.213.0.0/16 uplink=eth0 rules=ok restored=\n");
        assert_eq!(kv.len(), 6);
        assert_eq!(kv[2], ("pool".into(), "10.213.0.0/16".into()));
        assert_eq!(kv[5], ("restored".into(), String::new()));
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
        let r = download(url, &"0".repeat(64), &dir, "Downloading", &|s| steps.borrow_mut().push(s.detail.unwrap_or_default()), &|| false);
        println!("{r:?} {:?}", steps.borrow());
        assert!(r.unwrap_err().contains("isn't the engine"), "reached the checksum");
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
