//! Docker Engine installed in a WSL2 distro (no desktop program around it): the distros the start
//! screen can offer, and paths from Windows as the distro sees them. The docker CLI inside the distro
//! is run through `wsl.exe -d <distro> --exec docker …` (docker::Cli::Wsl).

use serde::Serialize;
use std::collections::HashMap;
use std::path::PathBuf;
use std::process::Command;
use std::sync::Mutex;
use std::time::Duration;

use crate::docker::{self, Cli};

/// `wsl.exe` (Windows only).
pub fn exe() -> Option<PathBuf> {
    if !cfg!(windows) {
        return None;
    }
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let p = PathBuf::from(root).join("System32").join("wsl.exe");
    p.is_file().then_some(p)
}

/// WSL's own rule for distro names (letters, digits, `.`, `_`, `-`); also what host/mcpsetup accepts.
pub fn valid_distro(name: &str) -> bool {
    let mut b = name.bytes();
    name.len() <= 64
        && matches!(b.next(), Some(c) if c.is_ascii_alphanumeric())
        && b.all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Distro {
    pub name: String,
    pub running: bool,
    /// `wsl --import` is making it, or was cut off (a restart of the computer) and never ended.
    pub installing: bool,
}

/// `wsl.exe -l -v` -> every WSL2 distro. The header is in the system's language, so it is skipped
/// by position; the output is UTF-8 with WSL_UTF8=1 and UTF-16 without (older WSL): NULs are dropped.
pub fn parse_all(out: &str) -> Vec<Distro> {
    let text = out.replace(['\0', '\u{feff}'], "");
    text.lines()
        .skip(1)
        .filter_map(|l| {
            let mut words = l.trim().trim_start_matches('*').split_whitespace();
            let (name, state, version) = (words.next()?, words.next()?, words.next()?);
            (version == "2" && valid_distro(name)).then(|| Distro { name: name.to_string(), running: state == "Running", installing: state == "Installing" })
        })
        .collect()
}

/// The WSL2 distros that may hold someone's own Docker Engine: never Docker Desktop's, Rancher
/// Desktop's or Pierside's own (own_engine.rs, offered on its own).
pub fn parse_list(out: &str) -> Vec<Distro> {
    parse_all(out)
        .into_iter()
        .filter(|d| {
            let n = d.name.to_lowercase();
            !n.starts_with("docker-desktop") && !n.starts_with("rancher-desktop") && n != crate::own_engine::DISTRO
        })
        .collect()
}

/// WSL's error code in its message: the last part of `Wsl/…/<CODE>` ("Error code:
/// Wsl/Service/WSL_E_DISTRO_NOT_FOUND"; the label before it is in the system's language).
pub fn error_code(text: &str) -> Option<&str> {
    let text = text.trim_start_matches('\u{feff}');
    let start = text.find("Wsl/")?;
    let token = text[start..].split_whitespace().next()?;
    token.rsplit('/').next().filter(|c| !c.is_empty())
}

fn list_output() -> Result<String, String> {
    let wsl = exe().ok_or("WSL isn't installed")?;
    let mut cmd = Command::new(wsl);
    cmd.args(["-l", "-v"]).env("WSL_UTF8", "1");
    let out = docker::run_program(cmd, Duration::from_secs(15));
    if !out.ok() {
        // WSL without any distro yet fails the listing; that is an empty list.
        if error_code(&format!("{}\n{}", out.stdout, out.stderr).replace('\0', "")) == Some("WSL_E_DEFAULT_DISTRO_NOT_FOUND") {
            return Ok(String::new());
        }
        return Err(out.problem());
    }
    Ok(out.stdout)
}

pub fn distros() -> Result<Vec<Distro>, String> {
    list_output().map(|o| parse_list(&o))
}

/// Every WSL2 distro, Pierside's own included.
pub fn all_distros() -> Result<Vec<Distro>, String> {
    list_output().map(|o| parse_all(&o))
}

/// One distro, as the start screen's list shows it.
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Item {
    pub distro: String,
    /// Running: it was asked whether it has Docker Engine. A stopped one isn't asked: asking would
    /// start it, and with it its dockerd and every container set to restart (seen).
    pub running: bool,
    /// The engine's version when it answered.
    pub version: Option<String>,
    /// Docker Engine is installed but didn't answer: its words.
    pub error: Option<String>,
}

/// The distro's own docker: not one found on Windows' PATH, which WSL appends (Rancher Desktop's
/// Linux CLI under /mnt/c/…, seen in a distro without Docker). Exit 3: none.
const HAS_DOCKER: &str = r#"p=$(command -v docker) || exit 3; case "$p" in /mnt/*) exit 3;; esac"#;

/// Whether a running distro has Docker Engine (None: it hasn't), and whether it answers.
fn probe(wsl: &PathBuf, d: &Distro) -> Option<Item> {
    let mut cmd = Command::new(wsl);
    let script = format!("{HAS_DOCKER}; docker version --format '{{{{.Server.Version}}}}'");
    cmd.args(["-d", &d.name, "--exec", "sh", "-c", &script]).env("WSL_UTF8", "1");
    let out = docker::run_program(cmd, Duration::from_secs(30));
    if out.code == Some(3) {
        return None;
    }
    let version = out.stdout.trim().to_string();
    Some(Item {
        distro: d.name.clone(),
        running: true,
        version: (out.ok() && !version.is_empty()).then_some(version),
        error: (!out.ok()).then(|| out.problem()),
    })
}

/// The running distros with Docker Engine (each asked side by side), then the stopped ones unasked.
pub fn items() -> Result<Vec<Item>, String> {
    let wsl = exe().ok_or("WSL isn't installed")?;
    let list = distros()?;
    let mut found: Vec<Item> = std::thread::scope(|s| {
        let asks: Vec<_> = list.iter().filter(|d| d.running).map(|d| s.spawn(|| probe(&wsl, d))).collect();
        asks.into_iter().filter_map(|a| a.join().ok().flatten()).collect()
    });
    found.extend(list.iter().filter(|d| !d.running).map(|d| Item { distro: d.name.clone(), running: false, version: None, error: None }));
    Ok(found)
}

/// Before the start runs docker in the distro: is Docker Engine installed there (starts the distro).
pub fn check_docker(cli: &Cli) -> Result<(), String> {
    let Cli::Wsl { wsl, distro } = cli else { return Ok(()) };
    let mut cmd = Command::new(wsl);
    cmd.args(["-d", distro, "--exec", "sh", "-c", HAS_DOCKER]).env("WSL_UTF8", "1");
    let out = docker::run_program(cmd, Duration::from_secs(60));
    match out.code {
        Some(0) => Ok(()),
        Some(3) => Err(format!("Docker Engine isn't installed in the WSL distro \"{distro}\" (its docker command, if any, comes from a Windows program)")),
        _ => Err(out.problem()),
    }
}

/// Where the distro mounts Windows' drives (`/mnt/` unless wsl.conf says otherwise), asked once per
/// distro with `wslpath`.
fn automount_root(cli: &Cli) -> String {
    static ROOTS: Mutex<Option<HashMap<String, String>>> = Mutex::new(None);
    let Cli::Wsl { wsl, distro } = cli else { return "/mnt/".into() };
    if let Some(r) = ROOTS.lock().unwrap().as_ref().and_then(|m| m.get(distro)) {
        return r.clone();
    }
    let mut cmd = Command::new(wsl);
    cmd.args(["-d", distro, "--exec", "wslpath", "-a", "C:\\"]).env("WSL_UTF8", "1");
    let out = docker::run_program(cmd, Duration::from_secs(20));
    // "/mnt/c/" -> "/mnt/"
    let root = out.stdout.trim().strip_suffix("c/").filter(|r| out.ok() && r.starts_with('/')).unwrap_or("/mnt/").to_string();
    ROOTS.lock().unwrap().get_or_insert_with(HashMap::new).insert(distro.clone(), root.clone());
    root
}

/// A path from Windows as the distro sees it: `C:\x\y` -> `<root>c/x/y`, and the distro's own files
/// through `\\wsl.localhost\<distro>\…` or `\\wsl$\<distro>\…` -> `/…`. Anything else is unchanged.
pub fn to_linux(arg: &str, distro: &str, root: &str) -> String {
    let b = arg.as_bytes();
    if b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/') {
        // `.` and `..` as Windows takes them, ending at the drive: the engine would go on to its own files.
        let mut parts = Vec::new();
        for part in arg[3..].split(['\\', '/']) {
            match part {
                "" | "." => {}
                ".." => {
                    parts.pop();
                }
                _ => parts.push(part),
            }
        }
        let drive = format!("{root}{}", (b[0] as char).to_ascii_lowercase());
        return if parts.is_empty() { drive } else { format!("{drive}/{}", parts.join("/")) };
    }
    let unc = arg.replace('/', "\\");
    for prefix in ["\\\\wsl.localhost\\", "\\\\wsl$\\"] {
        // `get`: the prefix's length may fall inside a letter of another path.
        if unc.len() > prefix.len() && unc.get(..prefix.len()).is_some_and(|p| p.eq_ignore_ascii_case(prefix)) {
            let rest = &unc[prefix.len()..];
            let (name, path) = rest.split_once('\\').unwrap_or((rest, ""));
            if name.eq_ignore_ascii_case(distro) {
                return format!("/{}", path.replace('\\', "/"));
            }
        }
    }
    arg.to_string()
}

/// The UI's docker arguments and folder for a run in the distro (Compose files picked on Windows).
pub fn translate(cli: &Cli, args: &[String], cwd: Option<String>) -> (Vec<String>, Option<String>) {
    let Some(distro) = cli.wsl_distro() else { return (args.to_vec(), cwd) };
    let windows = |a: &str| to_linux(a, distro, "/mnt/") != a;
    if !args.iter().any(|a| windows(a)) && !cwd.as_deref().is_some_and(windows) {
        return (args.to_vec(), cwd);
    }
    let root = automount_root(cli);
    (args.iter().map(|a| to_linux(a, distro, &root)).collect(), cwd.map(|c| to_linux(&c, distro, &root)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_distro_list() {
        // Recorded (WSL 2.6.3, Czech Windows, WSL_UTF8=1): the header is translated, the states aren't.
        let out = "  NAME                    STATE           VERSION
* Debian                  Stopped         2
  docker-desktop          Stopped         2
  rancher-desktop-data    Stopped         2
  Ubuntu-24.04            Running         2
  rancher-desktop         Running         2
  legacy                  Stopped         1
  pierside-engine         Running         2
";
        let d = parse_list(out);
        assert_eq!(
            d,
            vec![Distro { name: "Debian".into(), running: false, installing: false }, Distro { name: "Ubuntu-24.04".into(), running: true, installing: false }]
        );
        // Without WSL_UTF8 (older WSL): UTF-16, read as UTF-8 = a NUL after every character.
        let utf16: String = out.chars().flat_map(|c| [c, '\0']).collect();
        assert_eq!(parse_list(&format!("\u{feff}{utf16}")), d);
        assert!(parse_list("").is_empty());
        // Pierside's own engine is listed only among all of them.
        assert!(parse_all(out).iter().any(|d| d.name == "pierside-engine" && d.running));
        // An import that is running or was cut off (the word from WSL's source, untranslated like the others).
        let half = out.replace("pierside-engine         Running   ", "pierside-engine         Installing");
        assert!(parse_all(&half).iter().any(|d| d.name == "pierside-engine" && d.installing && !d.running));
        assert!(!parse_all(out).iter().any(|d| d.installing));
    }

    #[test]
    fn reads_wsl_error_codes() {
        // Recorded (WSL 2.6.3, Czech Windows).
        assert_eq!(error_code("Neexistuje žádná distribuce se zadaným názvem.\nKód chyby: Wsl/Service/WSL_E_DISTRO_NOT_FOUND\n"), Some("WSL_E_DISTRO_NOT_FOUND"));
        assert_eq!(
            error_code("Please enable the Virtual Machine Platform Windows feature and ensure virtualization is enabled in the BIOS.\r\nError code: Wsl/Service/CreateInstance/CreateVm/HCS/HCS_E_HYPERV_NOT_INSTALLED\r\n"),
            Some("HCS_E_HYPERV_NOT_INSTALLED")
        );
        assert_eq!(error_code("Error code: Wsl/WSL_E_DEFAULT_DISTRO_NOT_FOUND"), Some("WSL_E_DEFAULT_DISTRO_NOT_FOUND"));
        assert_eq!(error_code("no code here"), None);
    }

    #[test]
    fn distro_names() {
        for ok in ["Ubuntu", "Ubuntu-24.04", "pierside-wsl-test", "a_b"] {
            assert!(valid_distro(ok), "{ok}");
        }
        for bad in ["", "-x", "a b", "a;b", "a/b", "ä", &"x".repeat(65)] {
            assert!(!valid_distro(bad), "{bad}");
        }
    }

    #[test]
    fn windows_paths_in_the_distro() {
        assert_eq!(to_linux(r"C:\Users\me\app\compose.yaml", "Ubuntu", "/mnt/"), "/mnt/c/Users/me/app/compose.yaml");
        assert_eq!(to_linux("d:/work", "Ubuntu", "/"), "/d/work");
        assert_eq!(to_linux(r"C:\", "Ubuntu", "/mnt/"), "/mnt/c");
        assert_eq!(to_linux(r"C:\app\.\src\..\compose.yaml", "Ubuntu", "/mnt/"), "/mnt/c/app/compose.yaml");
        assert_eq!(to_linux(r"C:\..\..\etc", "Ubuntu", "/mnt/"), "/mnt/c/etc");
        assert_eq!(to_linux("c:/a/../../..", "Ubuntu", "/mnt/"), "/mnt/c");
        assert_eq!(to_linux(r"C:\..a\b..\...", "Ubuntu", "/mnt/"), "/mnt/c/..a/b../...");
        assert_eq!(to_linux(r"\\wsl.localhost\Ubuntu\home\me\app", "Ubuntu", "/mnt/"), "/home/me/app");
        assert_eq!(to_linux(r"\\WSL$\ubuntu\home\me", "Ubuntu", "/mnt/"), "/home/me");
        // Another distro's files, plain words and Linux paths stay as they are.
        assert_eq!(to_linux(r"\\wsl.localhost\Debian\home", "Ubuntu", "/mnt/"), r"\\wsl.localhost\Debian\home");
        for same in ["up", "-d", "/home/me/compose.yaml", "--env-file", "C:", "a:b", "/ěščřžýáíéúůěščřž"] {
            assert_eq!(to_linux(same, "Ubuntu", "/mnt/"), same);
        }
    }
}
