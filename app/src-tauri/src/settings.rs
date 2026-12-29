//! The app's own settings (app config folder, settings.json): for now, the engine it uses (a docker
//! context, or the docker inside a WSL distro). Choosing one here never changes the CLI's current
//! context (`docker context use`).

use serde::{Deserialize, Serialize};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use crate::docker::{self, Choice};
use crate::tray::{self, OnClose};
use crate::{own_engine, wsl};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Settings {
    /// None: whatever the docker CLI uses.
    #[serde(default)]
    pub context: Option<String>,
    /// The docker inside this WSL distro; wins over `context` (choosing one clears the other).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub wsl: Option<String>,
    /// Pierside's own engine (own_engine.rs); wins over both (choosing another clears it).
    #[serde(default, rename = "ownEngine", skip_serializing_if = "std::ops::Not::not")]
    pub own_engine: bool,
    /// A start at sign-in (autostart.rs) opens the window minimized.
    #[serde(default = "yes", rename = "startMinimized")]
    pub start_minimized: bool,
    /// A start has reached the backend once. Until then every start opens the list of engines
    /// first. None: settings from before this was kept (`first_start`).
    #[serde(default, rename = "startedOnce", skip_serializing_if = "Option::is_none")]
    pub started_once: Option<bool>,
    /// The UI's choice of colours (About → Appearance): "light" / "dark"; None = the system's. The window
    /// opens with it, so the start screen and the frame match the UI before it has loaded.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub theme: Option<String>,
    /// The docker context `pierside` and its named pipe (cli_context.rs, cli_pipe.rs), so terminals
    /// can use Pierside's own engine.
    #[serde(default = "yes", rename = "cliContext")]
    pub cli_context: bool,
    /// The one-time prompt to make it the terminal's current context was answered (either way).
    #[serde(default, rename = "cliContextOffered", skip_serializing_if = "std::ops::Not::not")]
    pub cli_context_offered: bool,
    /// It was the terminal's current context when last seen. None: never seen by a version that keeps this.
    #[serde(default, rename = "cliContextCurrent", skip_serializing_if = "Option::is_none")]
    pub cli_context_current: Option<bool>,
    /// What closing the window does (tray.rs). None: not asked yet.
    #[serde(default, rename = "onClose", deserialize_with = "tray::lenient", skip_serializing_if = "Option::is_none")]
    pub on_close: Option<OnClose>,
    /// The version that started last (`updated`).
    #[serde(default, rename = "lastVersion", skip_serializing_if = "Option::is_none")]
    pub last_version: Option<String>,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            context: None,
            wsl: None,
            own_engine: false,
            start_minimized: true,
            started_once: None,
            theme: None,
            cli_context: true,
            cli_context_offered: false,
            cli_context_current: None,
            on_close: None,
            last_version: None,
        }
    }
}

/// Whether no start has reached the backend yet (the list of engines comes first). An app from
/// before `startedOnce` has used its window already (the window-state plugin's file, written when
/// it closes), so it counts as started; a new one is recorded as not started, once.
pub fn first_start(config_dir: &Path) -> bool {
    let s = match read(config_dir) {
        Read::Is(s) => *s,
        Read::Damaged(_) | Read::Unreadable(_) => match copy(config_dir) {
            Some(s) => s,
            None => return true, // never another engine than the one that was chosen, without asking
        },
    };
    match s.started_once {
        Some(done) => !done,
        None => {
            let used = config_dir.join(".window-state.json").exists();
            let _ = change(config_dir, |s| s.started_once = Some(used));
            !used
        }
    }
}

/// A start reached the backend: from now on the app starts on its engine without asking.
pub fn mark_started(config_dir: &Path) {
    let _ = change(config_dir, |s| s.started_once = Some(true));
}

/// Whether this is the first start of another version than the last one, which it records. True also for settings from
/// before that was kept, never for a new installation.
pub fn updated(config_dir: &Path, version: &str) -> bool {
    let known = file(config_dir).exists();
    let mut other = false;
    let kept = change(config_dir, |s| {
        other = s.last_version.as_deref() != Some(version);
        s.last_version = Some(version.into());
    });
    known && other && kept.is_ok()
}

fn yes() -> bool {
    true
}

impl Settings {
    pub fn choice(&self) -> Choice {
        if self.own_engine {
            return Choice::Wsl(own_engine::DISTRO.into());
        }
        match &self.wsl {
            Some(d) if wsl::valid_distro(d) => Choice::Wsl(d.clone()),
            _ => Choice::Context(self.context.clone()),
        }
    }
    pub fn set(&mut self, c: &Choice) {
        (self.context, self.wsl, self.own_engine) = match c {
            c if own_engine::is_own(c) => (None, None, true),
            Choice::Context(name) => (name.clone(), None, false),
            Choice::Wsl(d) => (None, Some(d.clone()), false),
        };
    }
}

pub fn file(config_dir: &Path) -> PathBuf {
    config_dir.join("settings.json")
}

/// The settings as they were saved last, for when the file itself is damaged.
fn good_file(config_dir: &Path) -> PathBuf {
    config_dir.join("settings.json.good")
}

enum Read {
    /// Also when there is no file: the defaults.
    Is(Box<Settings>),
    Damaged(String),
    /// Another program holds it, its rights are wrong: its contents may be fine.
    Unreadable(String),
}

fn read_file(path: &Path) -> Read {
    match std::fs::read(path) {
        Ok(b) => match serde_json::from_slice(&b) {
            Ok(s) => Read::Is(Box::new(s)),
            Err(e) => Read::Damaged(e.to_string()),
        },
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Read::Is(Box::default()),
        Err(e) => Read::Unreadable(e.to_string()),
    }
}

fn read(config_dir: &Path) -> Read {
    read_file(&file(config_dir))
}

fn copy(config_dir: &Path) -> Option<Settings> {
    let path = good_file(config_dir);
    match read_file(&path) {
        Read::Is(s) if path.exists() => Some(*s),
        _ => None,
    }
}

/// The settings to go by; the copy saved last when the file can't be used. Never for changing them (`change`).
pub fn load(config_dir: &Path) -> Settings {
    match read(config_dir) {
        Read::Is(s) => *s,
        _ => copy(config_dir).unwrap_or_default(),
    }
}

/// Read, changed and saved, one change at a time. Fails, with nothing saved, while the file can't be read: the
/// defaults would take the place of what is in it.
pub fn change(config_dir: &Path, with: impl FnOnce(&mut Settings)) -> Result<(), String> {
    static ONE: Mutex<()> = Mutex::new(());
    let _one = ONE.lock().unwrap_or_else(|e| e.into_inner());
    let mut s = match read(config_dir) {
        Read::Is(s) => *s,
        Read::Damaged(_) => load(config_dir), // from the copy (`check` has set the file aside, unless it broke since)
        Read::Unreadable(e) => return Err(format!("Pierside's settings can't be read right now, so nothing was saved: {}: {e}", file(config_dir).display())),
    };
    let before = serde_json::to_vec_pretty(&s).map_err(|e| e.to_string())?;
    with(&mut s);
    if file(config_dir).exists() && before == serde_json::to_vec_pretty(&s).map_err(|e| e.to_string())? {
        return Ok(());
    }
    save(config_dir, &s)
}

fn save(config_dir: &Path, s: &Settings) -> Result<(), String> {
    std::fs::create_dir_all(config_dir).map_err(|e| e.to_string())?;
    let data = serde_json::to_vec_pretty(s).map_err(|e| e.to_string())?;
    write(&file(config_dir), &data)?;
    let _ = write(&good_file(config_dir), &data); // only after the first is whole on the disk
    Ok(())
}

/// Whole on the disk before it takes the name: after a power cut a file that was only renamed can be full of zeros.
fn write(path: &Path, data: &[u8]) -> Result<(), String> {
    let mut tmp = path.as_os_str().to_owned();
    tmp.push(".part");
    let put = || {
        let mut f = std::fs::File::create(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp, path)
    };
    put().map_err(|e| format!("{}: {e}", path.display()))
}

/// Why the list of engines comes first although an engine was chosen before (`check`).
static LOST: Mutex<Option<String>> = Mutex::new(None);

/// At the app's start, before anything reads the settings: a damaged file is set aside and the copy takes its place. What
/// to tell the user when the copy did (without one, the list of engines opens and says it).
pub fn check(config_dir: &Path) -> Option<String> {
    let mut found = read(config_dir);
    for _ in 0..10 {
        if !matches!(found, Read::Unreadable(_)) {
            break;
        }
        std::thread::sleep(Duration::from_millis(100)); // an antivirus or backup program has it for a moment
        found = read(config_dir);
    }
    let path = file(config_dir);
    match found {
        Read::Is(s) => {
            if path.exists() && copy(config_dir).is_none() {
                let _ = save(config_dir, &s); // from a version that kept no copy
            }
            None
        }
        Read::Damaged(e) => {
            let aside = config_dir.join("settings.json.damaged");
            let _ = std::fs::copy(&path, &aside);
            let what = format!("Pierside's settings file was damaged ({e})");
            let kept = format!("The damaged file is kept as {}.", aside.display());
            if let Some(s) = copy(config_dir) {
                let _ = save(config_dir, &s);
                return Some(format!("{what}. The settings are the ones saved last. {kept}"));
            }
            let _ = save(config_dir, &Settings { started_once: Some(false), ..Settings::default() });
            *LOST.lock().unwrap() = Some(format!("{what}, and there is no copy of it: choose the engine again. {kept}"));
            None
        }
        Read::Unreadable(e) => {
            if copy(config_dir).is_none() {
                *LOST.lock().unwrap() = Some(format!("Pierside's settings can't be read, so it doesn't know which engine you chose: {}: {e}", path.display()));
            }
            None
        }
    }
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

/// What the start screen's list shows, sent in parts as each is known (`contexts`): the choice at
/// once, then the docker contexts, Pierside's own engine and the WSL distros as each answers, then a
/// check of each context, then `Done`.
#[derive(Debug, Serialize)]
#[serde(tag = "part", rename_all = "camelCase")]
pub enum ContextsPart {
    Choice(ChoicePart),
    Docker(DockerPart),
    Own(OwnPart),
    Wsl(WslPart),
    Probe(Probe),
    Done,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ChoicePart {
    /// The app's choice; None = the CLI's current (or a WSL distro is chosen).
    pub chosen: Option<String>,
    /// The chosen distro, when the app uses one.
    pub chosen_wsl: Option<String>,
    /// The app uses Pierside's own engine.
    pub chosen_own: bool,
    /// Set: it wins over every context, so choosing one does nothing.
    pub docker_host: Option<String>,
    /// There is no docker CLI on this computer (so no docker context either).
    pub no_cli: bool,
    /// No start has reached the backend yet: the list is the first screen, with nothing to cancel to.
    pub first_start: bool,
    /// Windows: Pierside's own engine and WSL distros are asked (their parts follow).
    pub wsl_possible: bool,
    /// The settings are lost, so the engine has to be chosen again: why.
    pub lost: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct DockerPart {
    pub items: Vec<Context>,
    /// `docker context ls` failed (or there is no docker CLI on this computer): its words.
    pub error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct OwnPart {
    /// Pierside's own engine (Windows only).
    pub own: Option<own_engine::Offer>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WslPart {
    /// WSL distros with docker installed (Windows).
    pub wsl: Vec<wsl::Item>,
    /// Reading the WSL distros failed: its words (None also when there is no WSL).
    pub wsl_error: Option<String>,
}

/// One context's engine, asked with `docker --context <name> version`: answers (`version`), isn't
/// running or doesn't answer in time (`down`), or fails otherwise (`error`).
#[derive(Debug, Serialize)]
pub struct Probe {
    pub name: String,
    pub version: Option<String>,
    pub down: bool,
    pub error: Option<String>,
}

/// How long a context's check may take: a remote context over SSH needs a moment, a stopped desktop
/// program answers at once.
const PROBE: Duration = Duration::from_secs(8);

pub fn probe(dk: &Path, name: &str) -> Probe {
    let out = docker::probe_context(dk, name, PROBE);
    let version = out.stdout.trim();
    if out.ok() && !version.is_empty() {
        return Probe { name: name.into(), version: Some(version.into()), down: false, error: None };
    }
    let down = docker::engine_down(&out);
    Probe { name: name.into(), version: None, down, error: (!down).then(|| out.problem()) }
}

/// Reads everything the list shows, side by side, and `send`s each part as soon as it is known.
pub fn contexts(dk: Option<&Path>, first_start: bool, send: &(dyn Fn(ContextsPart) + Sync)) {
    let choice = docker::choice();
    let chosen_own = own_engine::is_own(&choice);
    let chosen_wsl = match &choice {
        Choice::Wsl(d) if !chosen_own => Some(d.clone()),
        _ => None,
    };
    let wsl_possible = cfg!(windows);
    send(ContextsPart::Choice(ChoicePart {
        chosen: docker::context(),
        chosen_wsl,
        chosen_own,
        docker_host: docker::docker_host(),
        // The bundled CLI doesn't count: no CLI of the user's own still preselects the own engine.
        no_cli: dk.is_none() || docker::find_own().is_none(),
        first_start,
        wsl_possible,
        lost: LOST.lock().unwrap().clone().filter(|_| first_start),
    }));
    std::thread::scope(|s| {
        if wsl_possible {
            s.spawn(|| {
                let found = if wsl::exe().is_some() { wsl::items() } else { Ok(Vec::new()) };
                send(match found {
                    Ok(wsl) => ContextsPart::Wsl(WslPart { wsl, wsl_error: None }),
                    Err(e) => ContextsPart::Wsl(WslPart { wsl: Vec::new(), wsl_error: Some(e) }),
                });
            });
            s.spawn(|| send(ContextsPart::Own(OwnPart { own: own_engine::offer() })));
        }
        let items = match dk {
            Some(dk) => {
                let out = docker::run_cli_default(dk, &["context", "ls", "--format", "{{json .}}"], Duration::from_secs(20));
                // Pierside's own `pierside` context is the own engine, listed as that (using it as a
                // context would reach the engine through the app's own pipe).
                let mut items = parse_contexts(&out.stdout);
                items.retain(|c| !crate::cli_context::is_our_endpoint(&c.endpoint));
                send(ContextsPart::Docker(DockerPart { items: items.clone(), error: (!out.ok()).then(|| out.problem()) }));
                items
            }
            None => {
                send(ContextsPart::Docker(DockerPart { items: Vec::new(), error: Some("The docker CLI wasn't found on this computer".into()) }));
                Vec::new()
            }
        };
        // Each context's engine, all at once (a context `context ls` already reports broken isn't asked).
        if let Some(dk) = dk {
            for c in items.into_iter().filter(|c| c.error.is_empty()) {
                s.spawn(move || send(ContextsPart::Probe(probe(dk, &c.name))));
            }
        }
    });
    send(ContextsPart::Done);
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
    fn what_closing_does_is_kept() {
        let read = |s: &str| serde_json::from_str::<Settings>(s).unwrap();
        assert_eq!(read(r#"{"ownEngine":true}"#).on_close, None);
        assert_eq!(read(r#"{"onClose":"tray"}"#).on_close, Some(OnClose::Tray));
        assert_eq!(read(r#"{"onClose":"quit"}"#).on_close, Some(OnClose::Quit));
        // Another version's value: asked again, the other settings stay.
        let s = read(r#"{"ownEngine":true,"onClose":"sleep"}"#);
        assert!(s.on_close.is_none() && s.own_engine);
        let s = Settings { on_close: Some(OnClose::Tray), ..Default::default() };
        assert!(serde_json::to_string(&s).unwrap().contains(r#""onClose":"tray""#));
        assert!(!serde_json::to_string(&Settings::default()).unwrap().contains("onClose"));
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
        assert!(load(&dir).start_minimized, "missing file");
        assert!(load(&dir).cli_context, "the terminal's context: on by default");
        save(&dir, &Settings { context: Some("desktop-linux".into()), start_minimized: false, theme: Some("dark".into()), cli_context: false, ..Settings::default() }).unwrap();
        assert!(!load(&dir).start_minimized);
        assert!(!load(&dir).cli_context);
        assert_eq!(load(&dir).theme.as_deref(), Some("dark"));
        assert_eq!(load(&dir).context.as_deref(), Some("desktop-linux"));
        assert_eq!(load(&dir).choice(), Choice::Context(Some("desktop-linux".into())));
        // A WSL distro replaces the context, and the other way round.
        let mut s = load(&dir);
        s.set(&Choice::Wsl("Ubuntu".into()));
        save(&dir, &s).unwrap();
        let l = load(&dir);
        assert_eq!((l.context.as_deref(), l.choice()), (None, Choice::Wsl("Ubuntu".into())));
        let mut s = l;
        s.set(&Choice::Context(None));
        assert_eq!((s.choice(), s.wsl.clone()), (Choice::Context(None), None));
        // Pierside's own engine: a flag of its own, and choosing another clears it.
        s.set(&Choice::Wsl(own_engine::DISTRO.into()));
        assert_eq!((s.own_engine, s.wsl.as_deref(), s.context.as_deref()), (true, None, None));
        save(&dir, &s).unwrap();
        assert_eq!(load(&dir).choice(), Choice::Wsl(own_engine::DISTRO.into()));
        assert!(String::from_utf8(std::fs::read(file(&dir)).unwrap()).unwrap().contains("\"ownEngine\": true"));
        s.set(&Choice::Wsl("Ubuntu".into()));
        assert_eq!((s.own_engine, s.choice()), (false, Choice::Wsl("Ubuntu".into())));
        // settings.json from before WSL; a name that isn't one falls back to the context.
        assert_eq!(serde_json::from_str::<Settings>(r#"{"context":"x"}"#).unwrap().choice(), Choice::Context(Some("x".into())));
        assert_eq!(serde_json::from_str::<Settings>(r#"{"wsl":"a b"}"#).unwrap().choice(), Choice::Context(None));
        // settings.json from before the sign-in start: minimized.
        assert!(serde_json::from_str::<Settings>(r#"{"context":"x"}"#).unwrap().start_minimized);
        let _ = std::fs::remove_dir_all(&dir);
    }

    fn folder(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("pierside-{name}-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_damaged_file_is_replaced_by_the_last_good_copy() {
        let dir = folder("damaged");
        change(&dir, |s| {
            s.set(&Choice::Wsl("Ubuntu".into()));
            s.started_once = Some(true);
        })
        .unwrap();
        // As after a power cut: the right length, all zeros.
        let len = std::fs::read(file(&dir)).unwrap().len();
        std::fs::write(file(&dir), vec![0; len]).unwrap();
        assert_eq!(load(&dir).choice(), Choice::Wsl("Ubuntu".into()));
        assert!(!first_start(&dir));
        assert!(check(&dir).is_some_and(|t| t.contains("damaged") && t.contains("settings.json.damaged")));
        assert_eq!(std::fs::read(dir.join("settings.json.damaged")).unwrap(), vec![0; len]);
        assert!(matches!(read(&dir), Read::Is(s) if s.choice() == Choice::Wsl("Ubuntu".into())));
        assert_eq!(check(&dir), None, "said once");
        // Damaged while the app runs: a change goes on from the copy.
        std::fs::write(file(&dir), "{").unwrap();
        change(&dir, |s| s.cli_context = false).unwrap();
        let s = load(&dir);
        assert_eq!((s.choice(), s.cli_context), (Choice::Wsl("Ubuntu".into()), false));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_damaged_file_without_a_copy_opens_the_list() {
        let dir = folder("lost");
        std::fs::write(dir.join(".window-state.json"), "{}").unwrap(); // the app was used before
        std::fs::write(file(&dir), r#"{"wsl":"Ubu"#).unwrap();
        assert!(first_start(&dir));
        assert_eq!(check(&dir), None);
        assert!(LOST.lock().unwrap().take().is_some_and(|t| t.contains("choose the engine again")));
        assert!(first_start(&dir), "until one is chosen and works");
        assert!(dir.join("settings.json.damaged").exists());
        // Settings from before there was a copy get one.
        std::fs::remove_file(good_file(&dir)).unwrap();
        std::fs::write(file(&dir), r#"{"context":"x","startedOnce":true}"#).unwrap();
        assert_eq!(check(&dir), None);
        assert!(matches!(read_file(&good_file(&dir)), Read::Is(s) if s.choice() == Choice::Context(Some("x".into()))));
        // No file at all: a new installation, nothing to say.
        let new = dir.join("new");
        assert!(check(&new).is_none() && !new.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_file_that_cannot_be_read_is_never_overwritten() {
        let dir = folder("unreadable");
        std::fs::create_dir_all(file(&dir)).unwrap(); // reading a folder fails, on every system
        assert!(first_start(&dir), "the engine isn't known");
        assert!(change(&dir, |s| s.cli_context = false).unwrap_err().contains("nothing was saved"));
        mark_started(&dir);
        assert!(!updated(&dir, "2.0.0"));
        assert!(!good_file(&dir).exists() && file(&dir).is_dir());
        // With a copy: gone by, and still not written.
        write(&good_file(&dir), br#"{"context":"x","startedOnce":true}"#).unwrap();
        assert!(!first_start(&dir));
        assert_eq!(load(&dir).choice(), Choice::Context(Some("x".into())));
        assert!(change(&dir, |s| s.cli_context = false).is_err());
        assert!(load(&dir).cli_context);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn changes_side_by_side_are_all_kept() {
        let dir = folder("changes");
        std::thread::scope(|s| {
            s.spawn(|| (0..20).for_each(|_| change(&dir, |s| s.cli_context = !s.cli_context).unwrap()));
            s.spawn(|| (0..21).for_each(|_| change(&dir, |s| s.start_minimized = !s.start_minimized).unwrap()));
        });
        let s = load(&dir);
        assert_eq!((s.cli_context, s.start_minimized), (true, false));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn the_first_start_of_another_version() {
        let dir = folder("version");
        assert!(!updated(&dir, "2.9.0"), "a new installation");
        assert!(!updated(&dir, "2.9.0"));
        assert!(updated(&dir, "2.10.0"));
        assert!(!updated(&dir, "2.10.0"));
        std::fs::write(file(&dir), r#"{"context":"x"}"#).unwrap(); // from before this was kept
        assert!(updated(&dir, "2.10.0"));
        assert_eq!(load(&dir).choice(), Choice::Context(Some("x".into())));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn first_start_until_one_worked() {
        let base = std::env::temp_dir().join(format!("pierside-first-test-{}", std::process::id()));
        // A new install: the list first, also on the next start (its window has closed meanwhile).
        let new = base.join("new");
        std::fs::create_dir_all(&new).unwrap();
        assert!(first_start(&new));
        std::fs::write(new.join(".window-state.json"), "{}").unwrap();
        assert!(first_start(&new));
        mark_started(&new);
        assert!(!first_start(&new));
        // An install from before startedOnce: its window was used, settings.json may hold a choice.
        let old = base.join("old");
        std::fs::create_dir_all(&old).unwrap();
        std::fs::write(old.join(".window-state.json"), "{}").unwrap();
        std::fs::write(file(&old), r#"{"context":"x"}"#).unwrap();
        assert!(!first_start(&old));
        assert_eq!(load(&old).choice(), Choice::Context(Some("x".into())));
        let _ = std::fs::remove_dir_all(&base);
    }
}
