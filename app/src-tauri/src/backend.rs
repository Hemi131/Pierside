//! Pierside's backend for the app: the same image the Rancher extension runs, as the container
//! `pierside-app` on the current engine, with its own data volume. It keeps running when the app
//! closes (restart unless-stopped), so the next start only has to find it.

use serde::Serialize;
use std::thread;
use std::time::{Duration, Instant};

use crate::docker::{self, Cli, Output};
use crate::{engines, own_engine};

pub const CONTAINER: &str = if cfg!(test) { "pierside-app-live-test" } else { "pierside-app" }; // a live test never touches the real one
pub const VOLUME: &str = if cfg!(test) { "pierside-app-live-test-data" } else { "pierside-app-data" };
const TOKEN_FILE: &str = "/run/pierside-token";
/// The session token, given to the container when the app creates it (the backend's config.WS_TOKEN
/// reads it), so a start reads it with the container's inspect instead of a `docker exec` (~0.25 s).
/// No weaker than the file: whoever may inspect the container may exec into it.
pub const TOKEN_ENV: &str = "PIERSIDE_WS_TOKEN";

/// A new session token: 24 random bytes as hex (no characters a URL or `split "="` would mind).
pub fn new_token() -> String {
    let mut b = [0u8; 24];
    getrandom::fill(&mut b).expect("the system's random source");
    b.iter().map(|x| format!("{x:02x}")).collect()
}
const SHORT: Duration = Duration::from_secs(20);
const PULL: Duration = Duration::from_secs(20 * 60);
const READY: Duration = Duration::from_secs(60);

/// The backend image: PIERSIDE_IMAGE (development: a local build), else the app's own version
/// (tauri.conf.json / `tauri build --config`, so CI sets it in one place).
pub fn image(app_version: &str) -> String {
    if let Ok(i) = std::env::var("PIERSIDE_IMAGE") {
        if !i.trim().is_empty() {
            return i.trim().to_string();
        }
    }
    image_for_version(app_version)
}

pub fn image_for_version(version: &str) -> String {
    // 0.0.0 = a build that isn't a release: the newest main.
    let tag = if version == "0.0.0" { "edge" } else { version };
    format!("{REPO}:{tag}")
}

/// One line of progress for the start screen.
#[derive(Debug, Clone, Serialize)]
pub struct Step {
    pub text: String,
    /// A short line under the step (the download's progress). A step with the same text replaces
    /// the one before it.
    pub detail: Option<String>,
    /// How far a download is, 0..=1: the start screen draws a bar.
    pub fraction: Option<f32>,
    /// What the start screen says when the step takes longer than usual.
    pub slow: Option<Slow>,
}

impl Step {
    pub fn new(text: &str) -> Step {
        Step { text: text.into(), detail: None, fraction: None, slow: None }
    }
    pub fn slow(mut self, after_s: u32, hint: &str, logs: bool) -> Step {
        self.slow = Some(Slow { after_s, hint: hint.into(), logs });
        self
    }
}

/// A step past `after_s` seconds: the start screen shows how long it has taken, `hint`, Choose another
/// engine, and with `logs` the backend's last log lines (backend_logs).
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Slow {
    pub after_s: u32,
    pub hint: String,
    pub logs: bool,
}

/// The engine a start uses, for the start screen's header: `label` in words (Rancher Desktop,
/// Pierside's engine), `sub` what exactly (the context's name, DOCKER_HOST's address).
#[derive(Debug, Clone, Serialize)]
pub struct Engine {
    pub label: String,
    pub sub: Option<String>,
}

/// The header's words for a docker context: the desktop programs' own context names in words,
/// any other context by its name.
pub fn context_label(context: &str) -> Engine {
    let known = match context {
        "rancher-desktop" => Some("Rancher Desktop"),
        "desktop-linux" | "desktop-windows" => Some("Docker Desktop"),
        _ => None,
    };
    match known {
        Some(l) => Engine { label: l.into(), sub: Some(format!("context {context}")) },
        None => Engine { label: format!("docker context \"{context}\""), sub: None },
    }
}

/// The header's words for the engine `ensure` is about to use (see `place` there).
fn engine_of(dk: &Cli, context: &str) -> Engine {
    match (dk.wsl_distro(), docker::docker_host()) {
        (Some(_), _) if own_engine::is_own_cli(dk) => Engine { label: "Pierside's engine".into(), sub: None },
        (Some(d), _) => Engine { label: format!("WSL distro \"{d}\""), sub: Some("Docker Engine in WSL".into()) },
        (None, Some(h)) => Engine { label: "DOCKER_HOST".into(), sub: Some(h) },
        (None, None) => context_label(context),
    }
}

/// The engine isn't running (yet): the start screen waits for it instead of failing.
#[derive(Debug, Clone, Serialize)]
pub struct Waiting {
    pub title: String,
    pub hint: String,
    /// The CLI's own words, under "Details".
    pub detail: String,
    pub context: String,
    /// The programs the start screen may offer to start (engines.rs).
    pub starters: Vec<engines::Starter>,
}

/// What `ensure` reports while it works.
pub enum Event {
    Step(Step),
    Waiting(Waiting),
    Engine(Engine),
}

/// Progress of `docker pull` from its non-TTY output: one `<id>: <status>` line per change of a
/// layer (no byte counts there). Only ids that were announced with "Pulling fs layer" count as
/// layers: the containerd image store also reports its config and attestation blobs as
/// "Download complete" (recorded on Docker Desktop and on Rancher's moby, CLI 29.9).
#[derive(Default)]
pub struct PullProgress {
    /// (id, 0 = coming, 1 = downloaded, 2 = in place)
    layers: Vec<(String, u8)>,
}

impl PullProgress {
    pub fn feed(&mut self, line: &str) {
        let Some((id, status)) = line.trim().split_once(": ") else { return };
        if id.len() != 12 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
            return;
        }
        let state = match status.trim() {
            "Pulling fs layer" | "Waiting" | "Downloading" | "Verifying Checksum" => 0,
            "Download complete" | "Extracting" => 1,
            "Pull complete" | "Already exists" => 2,
            _ => return,
        };
        match self.layers.iter_mut().find(|(i, _)| i == id) {
            Some((_, s)) => *s = (*s).max(state),
            // Unannounced "Download complete": a blob that isn't a layer.
            None if state != 1 => self.layers.push((id.to_string(), state)),
            None => {}
        }
    }

    pub fn summary(&self) -> Option<String> {
        let total = self.layers.len();
        let downloaded = self.layers.iter().filter(|(_, s)| *s >= 1).count();
        let done = self.layers.iter().filter(|(_, s)| *s == 2).count();
        match total {
            0 => None,
            _ if downloaded < total => Some(format!("{downloaded} of {total} layers downloaded")),
            _ if done < total => Some(format!("Unpacking: {done} of {total} layers")),
            _ => Some("Finishing".into()),
        }
    }

    /// The pull succeeded: every layer is in place, also one whose last line never came.
    pub fn finish(&mut self) {
        self.layers.iter_mut().for_each(|(_, s)| *s = 2);
    }

    /// For the start screen's bar: each layer counts half when downloaded, whole when in place.
    pub fn fraction(&self) -> Option<f32> {
        let total = self.layers.len();
        if total == 0 {
            return None;
        }
        let points: usize = self.layers.iter().map(|(_, s)| *s as usize).sum();
        Some(points as f32 / (2 * total) as f32)
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Problem {
    pub title: String,
    pub detail: String,
    pub hint: Option<String>,
    /// The new image couldn't be downloaded, but a backend container is there: the start screen
    /// offers to go on with it. The version it runs (its image's label; "" when it has none).
    pub installed: Option<String>,
    /// The engine couldn't be reached for a reason that may pass by itself (a remote server or the
    /// network): the start screen tries again on its own, with a countdown.
    pub retry: bool,
    /// Pierside's own engine has settings that haven't been tried out yet (own_engine::on_trial): the
    /// start screen offers to put the earlier ones back.
    pub undo: bool,
}

/// The CLI's words name a network failure that may pass (connection refused / reset, a timeout,
/// a name that doesn't resolve, an SSH connection that failed), not a setup that won't change by
/// itself (the socket's permissions, a missing program, a context that doesn't exist).
pub fn transient(out: &Output) -> bool {
    let e = format!("{}\n{}", out.stderr, out.stdout).to_lowercase();
    if e.contains("permission denied") || e.contains("context not found") || e.contains("does not exist") {
        return false;
    }
    [
        "connection refused",
        "connection reset",
        "timed out",
        "i/o timeout",
        "could not resolve",
        "no such host",
        "no route to host",
        "network is unreachable",
        "ssh: ",
        "connection closed by",
        "connection lost",
    ]
    .iter()
    .any(|w| e.contains(w))
}

/// An inspect's answer is one: what it found, or Docker's word that there is none ("No such container /
/// image"). Anything else (a timeout on a busy engine, most often, or an engine that is gone: "no such
/// host", "no such file or directory") says nothing about it, and must not be taken for a missing
/// backend: creating a second one fails on its name.
pub fn settled(out: &Output) -> bool {
    let said = out.stderr.to_lowercase();
    out.ok() || (out.code.is_some() && ["no such container", "no such image", "no such object"].iter().any(|s| said.contains(s)))
}

fn problem(title: &str, out: &Output, hint: Option<&str>) -> Problem {
    Problem { title: title.into(), detail: out.problem(), hint: hint.map(Into::into), installed: None, retry: false, undo: false }
}

/// The repository of Pierside's own backend images; only these are ever removed (`removable`).
pub const REPO: &str = "ghcr.io/hemi131/pierside";

/// Whether a backend image the app no longer runs may go: every tag is one of Pierside's own (or it
/// has none left), no container (in any state) uses it, and no installed extension names it.
pub fn removable(tags: &[String], users: usize, protected: &str) -> bool {
    users == 0 && tags.iter().all(|t| t.starts_with(&format!("{REPO}:")) && !protected.contains(t.as_str()))
}

/// After an update: remove the image the backend ran before, when `removable` says so. Off the
/// start's path (its own thread); any failure leaves the image where it is.
pub fn remove_old_image(dk: &Cli, old_id: &str) {
    let tags = docker::run(dk, &["image", "inspect", "--format", "{{json .RepoTags}}", old_id], SHORT);
    if !tags.ok() {
        return;
    }
    let tags: Vec<String> = serde_json::from_str(tags.stdout.trim()).unwrap_or_else(|_| vec!["?".into()]);
    let users = docker::run(dk, &["ps", "-a", "-q", "--filter", &format!("ancestor={old_id}")], SHORT);
    if !users.ok() {
        return;
    }
    // Rancher Desktop's extensions (the extension of the same image): never their image.
    let protected = engines::rdctl_extensions().unwrap_or_default();
    if !removable(&tags, users.stdout.lines().filter(|l| !l.trim().is_empty()).count(), &protected) {
        return;
    }
    // Never -f: an image something still uses stays.
    if tags.is_empty() {
        docker::run(dk, &["image", "rm", old_id], SHORT);
    }
    for t in &tags {
        docker::run(dk, &["image", "rm", t], SHORT);
    }
}

/// The version label of an image ("" when it has none).
fn image_version(dk: &Cli, image: &str) -> String {
    let v = docker::run(dk, &["image", "inspect", "--format", r#"{{index .Config.Labels "org.opencontainers.image.version"}}"#, image], SHORT);
    if v.ok() { v.stdout.trim().trim_start_matches("<no value>").to_string() } else { String::new() }
}

#[derive(Debug, Clone)]
pub struct Backend {
    pub port: u16,
    pub token: String,
    /// The token was read with `docker exec` (a container from an older version): exec works.
    pub exec_seen: bool,
    /// How it showed that it is ours: `Ours`, or an older version ("Continue with the installed version")
    /// that has only `/standalone/proof`'s first form (`Older`) or none (`Unproven`).
    pub shown: Identity,
}

impl Backend {
    /// Who answers at its port now. One without `/standalone/proof` can't be asked.
    pub fn still(&self, limit: Duration) -> Identity {
        if self.shown == Identity::Unproven {
            return Identity::Ours;
        }
        match identify(self.port, &self.token, limit) {
            Identity::Older if self.shown == Identity::Older => Identity::Ours,
            who => who,
        }
    }
}

/// What to do with the existing container (by `docker inspect`), given the image it should run.
#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    Run,
    Recreate,
    Start,
    Unpause,
    Reuse,
}

/// `existing` = (image id, state) of the container, or None when there is none.
pub fn decide(existing: Option<(&str, &str)>, wanted_image_id: &str) -> Action {
    match existing {
        None => Action::Run,
        Some((image, _)) if image != wanted_image_id => Action::Recreate,
        Some((_, "running" | "restarting")) => Action::Reuse,
        Some((_, "paused")) => Action::Unpause,
        Some((_, "created" | "exited")) => Action::Start,
        Some(_) => Action::Recreate, // dead, removing, ...
    }
}

/// `docker port <c> 8080/tcp`: "127.0.0.1:32772" (maybe also an IPv6 line) -> 32772.
pub fn parse_port(out: &str) -> Option<u16> {
    out.lines().find_map(|l| l.trim().rsplit(':').next()?.parse().ok())
}

/// Image, state, published port and session token in one call. `range` over the port's bindings prints
/// nothing for a container that isn't running or has none (verified: running, exited, created), where
/// `index . 0` would fail the whole inspect and make it look like there's no container. Of the
/// environment only TOKEN_ENV's value is printed, as `token=<value>` (nothing for a container an older
/// version created). `app` = the label every version gave its container, `cmd` = it runs what the image
/// runs (Dockerfile): the environment, which whoever made the container chose, comes after both.
const INSPECT_FORMAT: &str = r#"{{.Image}} {{.State.Status}}{{range index .NetworkSettings.Ports "8080/tcp"}} {{.HostPort}}{{end}}{{if eq (index .Config.Labels "com.pierside.app") "true"}} app{{end}}{{if and (not .Config.Entrypoint) (eq (json .Config.Cmd) `["python","-m","app.server"]`)}} cmd{{end}}{{range .Config.Env}}{{if eq (index (split . "=") 0) "PIERSIDE_WS_TOKEN"}} token={{index (split . "=") 1}}{{end}}{{end}}"#;

#[derive(Debug, PartialEq, Eq)]
pub struct Existing {
    pub image: String,
    pub state: String,
    /// The host port while it runs with one published (IPv4 and IPv6 bindings name the same port).
    pub port: Option<u16>,
    /// The session token it was given (TOKEN_ENV).
    pub token: Option<String>,
    /// Made by Pierside's app (its label).
    pub ours: bool,
    /// It runs the image's own command.
    pub own_command: bool,
}

/// `docker inspect --format INSPECT_FORMAT` -> image id, state, port, whose it is, token.
pub fn parse_inspect(out: &str) -> Option<Existing> {
    let head = out.split(" token=").next().unwrap_or_default();
    let mut it = out.split_whitespace();
    let image = it.next()?.to_string();
    let state = it.next()?.to_string();
    let rest: Vec<&str> = it.collect();
    Some(Existing {
        image,
        state,
        port: rest.iter().find_map(|p| p.parse().ok()),
        ours: head.split_whitespace().any(|w| w == "app"),
        own_command: head.split_whitespace().any(|w| w == "cmd"),
        token: rest.iter().find_map(|t| t.strip_prefix("token=")).filter(|t| !t.is_empty()).map(String::from),
    })
}

/// Why the container of our name can't be taken for the app's backend: its page would open in the
/// window, with what the app lets that page do on this computer. Someone else's (no label of ours) is
/// also never removed. One of ours that runs another command isn't used as it is (`action`); replacing
/// it with a new one is fine.
pub fn not_ours(e: &Existing, action: &Action) -> Option<Problem> {
    let detail = if !e.ours {
        format!("The container \"{CONTAINER}\" on this engine wasn't made by Pierside. Pierside didn't use, change or remove it.")
    } else if !e.own_command && !matches!(action, Action::Run | Action::Recreate) {
        format!("The container \"{CONTAINER}\" on this engine runs another command than Pierside's backend. Pierside didn't use, change or remove it.")
    } else {
        return None;
    };
    Some(Problem {
        title: format!("Another container is named \"{CONTAINER}\""),
        detail,
        hint: Some(format!("Rename it (docker rename {CONTAINER} another-name) or remove it if you don't need it, then try again: Pierside needs this name for its backend.")),
        installed: None,
        retry: false, undo: false,
    })
}

/// What the engine needs for the backend's mount of its socket.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EngineFacts {
    /// Rootless dockerd: its socket is in the user's runtime folder, not /var/run.
    pub rootless: bool,
    /// SELinux labels would keep the container away from the socket.
    pub selinux: bool,
    /// The socket's path on the engine's side.
    pub socket: String,
}

impl Default for EngineFacts {
    fn default() -> Self {
        EngineFacts { rootless: false, selinux: false, socket: "/var/run/docker.sock".into() }
    }
}

/// `docker info --format "{{json .SecurityOptions}}"`: ["name=seccomp,profile=builtin", "name=rootless", ...].
pub fn parse_security_options(json: &str) -> (bool, bool) {
    let opts: Vec<String> = serde_json::from_str(json.trim()).unwrap_or_default();
    let has = |n: &str| opts.iter().any(|o| o.split(',').any(|kv| kv == format!("name={n}")));
    (has("rootless"), has("selinux"))
}

/// The engine's socket from the context's endpoint, when it is a local unix socket.
pub fn unix_socket(endpoint: &str) -> Option<String> {
    let path = endpoint.trim().strip_prefix("unix://")?;
    path.starts_with('/').then(|| path.to_string())
}

/// Rancher Desktop, Docker Desktop and a rootful dockerd all have the socket at /var/run/docker.sock
/// on the engine's side (inside their VM, or on the host); only a rootless engine has its own.
pub fn engine_facts(security_options: &str, endpoint: &str) -> EngineFacts {
    let (rootless, selinux) = parse_security_options(security_options);
    let socket = if rootless { unix_socket(endpoint) } else { None };
    EngineFacts { rootless, selinux, socket: socket.unwrap_or_else(|| "/var/run/docker.sock".into()) }
}

/// Where the app's engine is. DOCKER_HOST wins over the context, as it does for the CLI (not passed into a
/// WSL distro).
fn endpoint(dk: &Cli) -> String {
    match docker::docker_host() {
        Some(h) => h,
        None => docker::run(dk, &["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], SHORT).stdout.trim().to_string(),
    }
}

/// The engine at this address is on another computer: what it publishes on 127.0.0.1 can't be reached from
/// here, and whatever answers on that port here is something else.
pub fn elsewhere(endpoint: &str) -> bool {
    let Some((scheme, rest)) = endpoint.trim().split_once("://") else { return false };
    if !matches!(scheme.to_lowercase().as_str(), "ssh" | "tcp" | "http" | "https") {
        return false; // unix, npipe, fd
    }
    let at = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let at = at.rsplit('@').next().unwrap_or_default();
    let host = match at.strip_prefix('[') {
        Some(v6) => v6.split(']').next().unwrap_or_default(),
        None => at.split(':').next().unwrap_or_default(),
    };
    !(host.is_empty() || host.eq_ignore_ascii_case("localhost") || host.parse::<std::net::IpAddr>().is_ok_and(|a| a.is_loopback() || a.is_unspecified()))
}

/// The backend's port doesn't lead to it, on an engine that is on another computer: another port wouldn't
/// either, so the container there is left alone (someone may be using it). `made`: there is one.
fn not_here(endpoint: &str, made: bool) -> Problem {
    let left = if made { "Pierside left the backend there as it is." } else { "Nothing was created there." };
    Problem {
        title: "This Docker engine is on another computer".into(),
        detail: format!("Pierside's window can't reach its backend on {endpoint}: the backend listens only on that computer's own 127.0.0.1. {left}"),
        hint: Some("Choose an engine on this computer (Choose another engine). Then add the server in Pierside under Engines: it is reached over SSH, and needs nothing installed.".into()),
        installed: None, retry: false, undo: false,
    }
}

/// Before anything is downloaded or created there. A backend that is there already is tried: such an address
/// can lead to this computer after all (a WSL distro's own SSH server or address), and then it works.
fn refuse_elsewhere(made: bool, endpoint: impl FnOnce() -> String) -> Option<Problem> {
    if made {
        return None;
    }
    let at = endpoint();
    elsewhere(&at).then(|| not_here(&at, false))
}

fn read_engine_facts(dk: &Cli) -> EngineFacts {
    let info = docker::run(dk, &["info", "--format", "{{json .SecurityOptions}}"], SHORT);
    if !info.ok() {
        return EngineFacts::default();
    }
    engine_facts(&info.stdout, &endpoint(dk))
}

/// `port`: None = Docker picks the host port; Some = this one (after Docker's pick clashed).
pub fn run_args(image: &str, engine: &EngineFacts, port: Option<u16>) -> Vec<String> {
    let socket = format!("{}:/var/run/docker.sock", engine.socket);
    let data = format!("{VOLUME}:/data");
    let publish = match port {
        Some(p) => format!("127.0.0.1:{p}:8080"),
        None => "127.0.0.1::8080".to_string(),
    };
    let mut args: Vec<&str> = vec![
        "run", "-d", "--name", CONTAINER,
        "--label", "com.pierside.backend=true",
        "--label", "com.pierside.app=true",
        "--restart", "unless-stopped",
        // Lets the backend signal orphaned exec processes (as in docker-compose.yaml).
        "--pid", "host",
        "-e", "PIERSIDE_HOST=app",
        // Its value comes from the CLI's environment (docker::run_with_env), never from the arguments.
        "-e", TOKEN_ENV,
        "-v", &socket,
        "-v", &data,
        // No fixed host port: Docker picks one, the backend finds it (services/selfport.py).
        "-p", &publish,
    ];
    if engine.selinux {
        // Without this SELinux refuses the container access to the engine's socket.
        args.extend(["--security-opt", "label=disable"]);
    }
    args.push(image);
    args.into_iter().map(String::from).collect()
}

/// Docker's own pick of a host port can be taken already: two engines on one machine (rootful and
/// rootless dockerd, Rancher Desktop next to Docker Desktop) each choose from the same range without
/// knowing the other's ports.
pub fn port_taken(out: &Output) -> bool {
    let e = out.stderr.to_lowercase();
    e.contains("address already in use") || e.contains("port is already allocated")
}

/// `docker start` can't work for this container any more: a network it was in is gone. The backend joins a
/// forward's own network while there is a port forward to a server (`forwards._relay_network`); when the
/// engine died and `docker network prune` ran, Docker still tries to connect the container to it.
pub fn network_gone(out: &Output) -> bool {
    let e = out.stderr.to_lowercase();
    !out.ok() && e.contains("network") && e.contains("not found")
}

/// A port free on this computer right now (the OS picks it).
fn free_port() -> Option<u16> {
    std::net::TcpListener::bind("127.0.0.1:0").ok()?.local_addr().ok().map(|a| a.port())
}

/// A new backend container with a new session token (put into `token`), on `port` (None: Docker's pick).
fn create(dk: &Cli, image: &str, engine: &EngineFacts, port: Option<u16>, token: &mut Option<String>) -> Output {
    let t = new_token();
    let run = |port: Option<u16>| {
        let args = run_args(image, engine, port);
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        docker::run_with_env(dk, &args, TOKEN_ENV, &t, Duration::from_secs(60))
    };
    let mut out = run(port);
    for _ in 0..3 {
        if out.ok() || !port_taken(&out) {
            break;
        }
        // The failed run left a container behind that holds the name.
        docker::run(dk, &["rm", "-f", CONTAINER], SHORT);
        out = run(free_port());
    }
    *token = Some(t);
    out
}

/// `docker version --format COMPONENTS_FORMAT` names a "Podman Engine" on Podman's Docker-compatible
/// API (verified on 6.2.1), "Engine" on moby. Pierside supports moby only.
const COMPONENTS_FORMAT: &str = "{{range .Server.Components}}{{.Name}};{{end}}";

pub fn is_podman(components: &str) -> bool {
    components.split(';').any(|c| c.to_lowercase().contains("podman"))
}

fn podman_refused(components: &str) -> Problem {
    let other = if docker::docker_host().is_some() { "unset DOCKER_HOST" } else { "choose another engine" };
    Problem {
        title: "Podman isn't supported".into(),
        detail: format!("Engine components: {}", components.trim().trim_end_matches(';').replace(';', ", ")),
        hint: Some(format!("Pierside works with Docker Engine (moby): Rancher Desktop with dockerd (moby), Docker Desktop, or Docker Engine on Linux or in WSL. Start one of them and {other}.")),
        installed: None, retry: false, undo: false,
    }
}

fn answered(version: &Output) -> bool {
    version.ok() && !version.stdout.trim().is_empty()
}

fn unreachable(dk: &Cli, place: &str, version: &Output) -> Problem {
    let denied = version.stderr.contains("permission denied") && version.stderr.contains("docker.sock");
    let missing = dk.wsl_distro().is_some() && version.code == Some(127);
    let mut p = problem(
        &format!("The Docker engine of {place} isn't reachable"),
        version,
        Some(if own_engine::is_own_cli(dk) {
            "Quit Pierside and start it again. If that doesn't help, its log is in the distro: wsl -d pierside-engine cat /var/log/pierside-engine.log"
        } else if denied && dk.wsl_distro().is_some() {
            "The distro's default user may not use the Docker socket. Add it to the docker group in the distro (sudo usermod -aG docker $USER), run wsl --terminate <distro> in Windows, then try again."
        } else if denied {
            "Your user may not use the Docker socket. Add it to the docker group (sudo usermod -aG docker $USER), log out and in again, then try again."
        } else if missing {
            "The docker command isn't installed in this WSL distro. Install Docker Engine there, or choose another engine."
        } else if dk.wsl_distro().is_some() {
            "Check that the WSL distro starts (wsl -d <distro> in a terminal) and that Docker Engine is installed there, or choose another engine."
        } else if docker::docker_host().is_some() {
            "Check DOCKER_HOST, or unset it to use a docker context, then try again."
        } else {
            "Check the docker context's settings, or choose another context, then try again."
        }),
    );
    // Pierside's own engine and a WSL distro are on this computer: trying again won't help there.
    p.retry = dk.wsl_distro().is_none() && !denied && transient(version);
    p
}

fn waiting_hint(dk: &Cli, context: &str, starters: &[engines::Starter]) -> String {
    let start = match starters {
        _ if own_engine::is_own_cli(dk) => "Start Pierside's engine".to_string(),
        _ if dk.wsl_distro().is_some() => "Start Docker in the WSL distro (sudo systemctl start docker, or sudo service docker start)".to_string(),
        [] if context == "default" && cfg!(target_os = "linux") => "Start the Docker service (sudo systemctl start docker)".to_string(),
        [] => "Start the engine".to_string(),
        [one] => format!("Start {}", one.label),
        _ => "Start Rancher Desktop (with the dockerd (moby) engine) or Docker Desktop".to_string(),
    };
    let other = if docker::docker_host().is_some() { "unset DOCKER_HOST" } else { "choose another engine" };
    format!("{start}, or {other}. Pierside goes on by itself as soon as the engine answers.")
}

/// A WSL distro's docker also finds the Windows programs on its PATH (WSL appends Windows' PATH by
/// default): with Rancher Desktop installed, the CLI picks Rancher's Linux credential helper from
/// /mnt/c/â€¦, which can't run there, and every pull fails (verified).
pub fn pull_hint(dk: &Cli, pull: &Output) -> &'static str {
    let e = pull.stderr.to_lowercase();
    if image_gone(pull) {
        "The registry no longer has the backend of this version of Pierside. Install the newest version: https://github.com/Hemi131/Pierside/releases/latest"
    } else if dk.wsl_distro().is_some() && e.contains("docker-credential-") {
        "The distro's docker command found a credential helper of a Windows program (on the PATH WSL takes over from Windows) that can't run there. Add appendWindowsPath=false under [interop] in the distro's /etc/wsl.conf, run wsl --terminate <distro> in Windows, then try again."
    } else {
        "Check the internet connection and try again."
    }
}

/// The registry answered, but has no such image (both image stores' words; "not found" alone is also
/// what a missing credential helper says).
pub fn image_gone(pull: &Output) -> bool {
    let e = pull.stderr.to_lowercase();
    e.contains("manifest unknown") || (e.contains("failed to resolve reference") && e.trim_end().ends_with(": not found"))
}

const WAIT_EVERY: Duration = Duration::from_secs(3);

/// Find or start the backend and wait until it answers. `report` tells the start screen what
/// happens; `cancelled` ends a wait for the engine, and the reads and the download (never a write:
/// create, start, rm), and the result is then an error nobody shows.
/// `installed_only`: run the backend container's own image, whatever `image` is (offline after an
/// update, the start screen's "Continue with the installed version").
/// `docker save <image>` on the computer's own docker (the terminal's current context) piped into
/// `docker load` in the WSL distro. Development only (PIERSIDE_IMAGE).
/// Development: whether the computer's own build of `image` differs from the one in the WSL engine.
fn dev_image_changed(dk: &Cli, image: &str) -> bool {
    if dk.wsl_distro().is_none() {
        return false;
    }
    let Some(own) = docker::find_own() else { return false };
    let mut c = docker::cli_default_command(&own, &["image", "inspect", "--format", "{{.Created}}", image]);
    c.env_remove("DOCKER_CONTEXT");
    let Ok(out) = c.output() else { return false };
    let here = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let there = docker::run(dk, &["image", "inspect", "--format", "{{.Created}}", image], SHORT);
    out.status.success() && !here.is_empty() && there.ok() && there.stdout.trim() != here
}

fn copy_dev_image(dk: &Cli, distro: &str, image: &str) -> Result<(), String> {
    use std::process::Stdio;
    let own = docker::find_own().ok_or("no docker command on this computer")?;
    let Cli::Wsl { wsl, .. } = dk else { return Err("not a WSL engine".into()) };
    let mut save = docker::cli_default_command(&own, &["save", image]);
    save.env_remove("DOCKER_CONTEXT").stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut save = save.spawn().map_err(|e| format!("docker save: {e}"))?;
    let out = save.stdout.take().ok_or("docker save: no output")?;
    let mut load = std::process::Command::new(wsl);
    load.args(docker::wsl_args(distro, None, &["load"], false)).stdin(Stdio::from(out)).stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        load.creation_flags(0x0800_0000);
    }
    let load = load.output().map_err(|e| format!("docker load: {e}"))?;
    let saved = save.wait_with_output().map_err(|e| format!("docker save: {e}"))?;
    if !saved.status.success() {
        return Err(format!("docker save: {}", String::from_utf8_lossy(&saved.stderr).trim()));
    }
    if !load.status.success() {
        return Err(format!("docker load: {}", String::from_utf8_lossy(&load.stderr).trim()));
    }
    Ok(())
}

pub fn ensure(dk: &Cli, image: &str, installed_only: bool, report: &dyn Fn(Event), cancelled: &(dyn Fn() -> bool + Sync)) -> Result<Backend, Problem> {
    let step = |s: Step| report(Event::Step(s));
    let say = |text: &str| step(Step::new(text));

    // The app's choice as it is (`context show` fails for one that was deleted since), else the CLI's.
    // In a WSL distro: the distro's own CLI and engine, whatever context it calls that.
    let context = docker::context().filter(|_| dk.wsl_distro().is_none()).unwrap_or_else(|| {
        if dk.wsl_distro().is_some() {
            return "default".into();
        }
        let c = docker::run(dk, &["context", "show"], SHORT);
        let name = c.stdout.trim().to_string();
        if !c.ok() || name.is_empty() {
            return "default".into(); // not pinned: only a guess
        }
        docker::pin_context(Some(name.clone()));
        name
    });
    // DOCKER_HOST wins over any context: name what is actually used.
    let place = match (dk.wsl_distro(), docker::docker_host()) {
        (Some(_), _) if own_engine::is_own_cli(dk) => "Pierside's engine".to_string(),
        (Some(d), _) => format!("WSL distro \"{d}\""),
        (None, Some(h)) => format!("DOCKER_HOST {h}"),
        (None, None) => format!("docker context \"{context}\""),
    };
    // The start screen's header names it; the steps don't have to.
    report(Event::Engine(engine_of(dk, &context)));
    let connecting = || {
        step(Step::new("Connecting to the engine").slow(
            15,
            "A remote engine (over SSH, or on another computer) can take a while to answer. Check that it is running and reachable, or choose another engine.",
            false,
        ))
    };
    connecting();
    // Each docker call is a new process and a round trip to the engine (more over a remote context):
    // the four checks run side by side (only reads: Podman is still refused before anything runs there).
    // A failed `version` still decides first. Only reads, so Change on the start screen may cut them.
    let first_round = || {
        thread::scope(|s| {
            let image_id = s.spawn(|| docker::run_c(dk, &["image", "inspect", "--format", "{{.Id}}", image], SHORT, cancelled));
            let inspect = s.spawn(|| docker::run_c(dk, &["inspect", "--type", "container", "--format", INSPECT_FORMAT, CONTAINER], SHORT, cancelled));
            let components = s.spawn(|| docker::run_c(dk, &["version", "--format", COMPONENTS_FORMAT], SHORT, cancelled));
            let version = docker::run_c(dk, &["version", "--format", "{{.Server.Version}}"], SHORT, cancelled);
            (version, image_id.join().expect("image inspect"), inspect.join().expect("container inspect"), components.join().expect("components"))
        })
    };
    let (mut version, mut image_id, mut inspect, mut components) = first_round();
    if cancelled() {
        return Err(problem("Cancelled", &version, None));
    }
    if !answered(&version) {
        if !docker::engine_down(&version) {
            return Err(unreachable(dk, &place, &version));
        }
        // Not running yet (started at login before the engine, or the engine was quit): wait.
        let starters = engines::starters(Some(dk), &context);
        report(Event::Waiting(Waiting {
            title: format!("Waiting for the Docker engine ({place})"),
            hint: waiting_hint(dk, &context, &starters),
            detail: version.problem(),
            context: context.clone(),
            starters,
        }));
        loop {
            let until = Instant::now() + WAIT_EVERY;
            while Instant::now() < until {
                if cancelled() {
                    return Err(problem("Cancelled", &version, None));
                }
                thread::sleep(Duration::from_millis(100));
            }
            version = docker::run_c(dk, &["version", "--format", "{{.Server.Version}}"], SHORT, cancelled);
            if cancelled() {
                return Err(problem("Cancelled", &version, None));
            }
            if answered(&version) {
                break;
            }
            if !docker::engine_down(&version) {
                return Err(unreachable(dk, &place, &version));
            }
        }
        connecting();
        (version, image_id, inspect, components) = first_round();
        if cancelled() {
            return Err(problem("Cancelled", &version, None));
        }
        if !answered(&version) {
            return Err(unreachable(dk, &place, &version));
        }
    }
    // Podman's Docker-compatible API answers `version` too; refuse it before running anything there.
    if components.ok() && is_podman(&components.stdout) {
        return Err(podman_refused(&components.stdout));
    }

    if !settled(&inspect) || !settled(&image_id) {
        // The engine answers, but too slowly: once more, then the start screen tries again by itself.
        (version, image_id, inspect, _) = first_round();
        if cancelled() {
            return Err(problem("Cancelled", &version, None));
        }
        if let Some(out) = [&inspect, &image_id].into_iter().find(|o| !settled(o)) {
            let mut p = problem("The engine is answering too slowly", out, Some("It may be busy. Pierside's backend and your containers are as they were."));
            p.retry = true;
            return Err(p);
        }
    }

    let existing = if inspect.ok() { parse_inspect(&inspect.stdout) } else { None };
    // Before anything is downloaded for it.
    if let Some(p) = existing.as_ref().and_then(|e| not_ours(e, &Action::Recreate)) {
        return Err(p);
    }
    if let Some(p) = refuse_elsewhere(existing.is_some(), || endpoint(dk)) {
        return Err(p);
    }
    // "Continue with the installed version": the container's own image, never a download.
    let installed = if installed_only { existing.as_ref().map(|e| e.image.clone()) } else { None };
    let run_image = installed.clone().unwrap_or_else(|| image.to_string());
    if let Some(id) = &installed {
        image_id = Output { code: Some(0), stdout: id.clone(), stderr: String::new() };
    }
    // Development (make.ps1 app-dev): the local build is only on the computer's own docker, not in a
    // WSL engine such as Pierside's own; copy it over instead of a pull that can't find it.
    // A rebuild keeps the tag, so it is copied again when the computer's build is another one (by its
    // creation time: save / load keep it, while the image id can differ between the two image stores).
    if installed.is_none() && std::env::var_os("PIERSIDE_IMAGE").is_some() && (!image_id.ok() || dev_image_changed(dk, image)) {
        if let Some(distro) = dk.wsl_distro() {
            say(&format!("Copying {image} from this computer's docker into the engine (development)"));
            match copy_dev_image(dk, distro, image) {
                Ok(()) => image_id = docker::run(dk, &["image", "inspect", "--format", "{{.Id}}", image], SHORT),
                Err(e) => eprintln!("dev image copy: {e}"),
            }
        }
    }
    if !image_id.ok() {
        let text = format!("Downloading {image}");
        say(&text);
        let mut progress = PullProgress::default();
        let mut shown: Option<String> = None;
        let mut sent = Instant::now();
        // A pull only reads from the engine's point of view (an image cut off halfway isn't tagged),
        // so Change may end it.
        let pull = docker::run_lines(dk, &["pull", image], PULL, cancelled, &mut |line| {
            progress.feed(line);
            let now = progress.summary();
            // At most 4 updates a second.
            if now.is_some() && now != shown && sent.elapsed() >= Duration::from_millis(250) {
                step(Step { detail: now.clone(), fraction: progress.fraction(), ..Step::new(&text) });
                shown = now;
                sent = Instant::now();
            }
        });
        if cancelled() {
            return Err(problem("Cancelled", &pull, None));
        }
        if !pull.ok() {
            let mut p = problem(&format!("Couldn't download {image}"), &pull, Some(pull_hint(dk, &pull)));
            // Offline after an app update: the backend that is there still works with this app.
            if let Some(e) = &existing {
                p.installed = Some(image_version(dk, &e.image));
                p.hint = Some(if image_gone(&pull) {
                    format!("{} Or continue with the backend that is installed.", pull_hint(dk, &pull))
                } else {
                    "Check the internet connection and try again, or continue with the backend that is installed; the next start tries the new one again.".into()
                });
            }
            return Err(p);
        }
        // The throttle above drops the last lines when they come within 250 ms of each other (the
        // final layers' "Pull complete"): show where the pull really ended.
        progress.finish();
        let last = progress.summary();
        if last.is_some() && last != shown {
            step(Step { detail: last, fraction: progress.fraction(), ..Step::new(&text) });
        }
        image_id = docker::run(dk, &["image", "inspect", "--format", "{{.Id}}", image], SHORT);
        if !image_id.ok() {
            return Err(problem("The downloaded image can't be found", &image_id, None));
        }
    }
    let wanted = image_id.stdout.trim().to_string();

    let action = decide(existing.as_ref().map(|e| (e.image.as_str(), e.state.as_str())), &wanted);
    if let Some(p) = existing.as_ref().and_then(|e| not_ours(e, &action)) {
        return Err(p);
    }
    // PIERSIDE_TIMING=1: why the backend is reused or replaced (never the token).
    if std::env::var_os("PIERSIDE_TIMING").is_some() {
        let had = existing.as_ref().map(|e| format!("{} {} port {:?} token {}", e.image, e.state, e.port, e.token.is_some()));
        eprintln!("        backend: {action:?}; container {}; wanted {wanted}", had.unwrap_or_else(|| format!("none (inspect: {})", inspect.problem())));
    }
    // Running as it is: its port is already known. After a start or a new container, ask again.
    let mut port = match action {
        Action::Reuse => existing.as_ref().and_then(|e| e.port),
        _ => None,
    };
    // The token the container was given (None: an older version's container, read with docker exec);
    // a new container gets a new one.
    let mut token = existing.as_ref().and_then(|e| e.token.clone());
    let fail = |title: &str, out: &Output| Err(problem(title, out, None));
    match action {
        Action::Reuse => {}
        Action::Start => {
            say("Starting Pierside's backend");
            let mut o = docker::run(dk, &["start", CONTAINER], SHORT);
            if !o.ok() && (port_taken(&o) || network_gone(&o)) {
                // Its host port is in use now (by another engine, or a run that clashed), or a network it
                // was in is gone: a new container starts; the data volume is kept.
                docker::run(dk, &["rm", "-f", CONTAINER], SHORT);
                o = create(dk, &run_image, &read_engine_facts(dk), None, &mut token);
            }
            if !o.ok() {
                return fail("Pierside's backend didn't start", &o);
            }
        }
        Action::Unpause => {
            let o = docker::run(dk, &["unpause", CONTAINER], SHORT);
            if !o.ok() {
                return fail("Pierside's backend is paused and couldn't be resumed", &o);
            }
        }
        Action::Run | Action::Recreate => {
            if action == Action::Recreate {
                say("Updating Pierside's backend (your settings are kept)");
                let o = docker::run(dk, &["rm", "-f", CONTAINER], SHORT);
                if !o.ok() {
                    return fail("The old backend container couldn't be removed", &o);
                }
            } else {
                say("Creating Pierside's backend");
            }
            let o = create(dk, &run_image, &read_engine_facts(dk), None, &mut token);
            if !o.ok() {
                return fail("Pierside's backend couldn't be created", &o);
            }
            // Updated from Pierside's own image to another of them: the one it ran before may go.
            if let (Action::Recreate, Some(e)) = (&action, &existing) {
                if run_image.starts_with(&format!("{REPO}:")) && e.image != wanted {
                    let (dk, old) = (dk.clone(), e.image.clone());
                    thread::spawn(move || remove_old_image(&dk, &old));
                }
            }
        }
    }

    // Running but without a host port: after a clash, `docker start` brings the container up with
    // nothing published (seen on rootless dockerd). Only a new container gets a port again.
    if port.is_none() {
        port = parse_port(&docker::run(dk, &["port", CONTAINER, "8080/tcp"], SHORT).stdout);
    }
    let away = || Some(endpoint(dk)).filter(|e| elsewhere(e)).map(|e| not_here(&e, true));
    if port.is_none() {
        if let Some(p) = away() {
            return Err(p);
        }
        say("Recreating Pierside's backend (it had no port; your settings are kept)");
        docker::run(dk, &["rm", "-f", CONTAINER], SHORT);
        let o = create(dk, &run_image, &read_engine_facts(dk), None, &mut token);
        if !o.ok() {
            return fail("Pierside's backend couldn't be created", &o);
        }
    }

    // It usually answers within a second or two; longer, its log says why.
    let waiting = || {
        step(Step::new("Waiting for Pierside's backend").slow(
            15,
            "Pierside's backend usually answers within a few seconds. Its log may say why it doesn't.",
            true,
        ))
    };
    waiting();
    let mut deadline = Instant::now() + READY;
    // A program on this computer that listens on the backend's port already (Docker in a WSL distro
    // doesn't notice): the backend gets another port. `moves` such containers so far; `silent` since when
    // nothing has answered at the current one.
    let mut moves = 0;
    let mut silent = Some(Instant::now());
    let mut last = Output { code: Some(-1), stdout: String::new(), stderr: "no answer yet".into() };
    let mut restarted = false;
    while Instant::now() < deadline {
        if cancelled() {
            return Err(problem("Cancelled", &last, None));
        }
        // The port found above for the first try; asked again if it doesn't answer (a restart may move it).
        match connect(dk, port.take(), token.as_deref()) {
            Ok((port, t, exec_seen)) => {
                last = Output { code: Some(-1), stdout: String::new(), stderr: format!("http://127.0.0.1:{port} doesn't answer yet") };
                // The token goes only to a backend that has shown it is ours.
                let shown = identify(port, &t, ASK);
                let who = match shown {
                    // A program that passes our questions on to the backend can get these answers from a newer
                    // one too: they count only for a version that has no better.
                    Identity::Older | Identity::Unproven if !before_port_proof(&container_version(dk)) => Identity::Foreign,
                    Identity::Older => Identity::Ours,
                    Identity::Unproven => match old_is_ours(dk, port) {
                        Ok(ours) => if ours { Identity::Ours } else { Identity::Foreign },
                        Err(o) => {
                            if !restarted && exec_broken(&o) {
                                restarted = true;
                                docker::run(dk, &["restart", CONTAINER], Duration::from_secs(60));
                            }
                            last = o;
                            Identity::Silent
                        }
                    },
                    who => who,
                };
                let foreign = match who {
                    Identity::Ours if answers(port, &t) => return Ok(Backend { port, token: t, exec_seen, shown }),
                    Identity::Foreign => {
                        // Not a container whose token isn't the one we think it was given?
                        let now = docker::run(dk, &["inspect", "--type", "container", "--format", INSPECT_FORMAT, CONTAINER], SHORT);
                        match parse_inspect(&now.stdout).filter(|_| now.ok()) {
                            Some(e) if e.ours && e.own_command && e.token != token => {
                                token = e.token;
                                false
                            }
                            _ => true,
                        }
                    }
                    // Something took the connection's place without speaking HTTP, or the port isn't
                    // forwarded: only when the backend does answer inside its container, and only once.
                    Identity::Silent if moves == 0 && silent.is_some_and(|s| s.elapsed() > SILENCE) => {
                        silent = None;
                        serves_inside(dk)
                    }
                    _ => false,
                };
                if foreign {
                    if let Some(p) = away() {
                        return Err(p);
                    }
                    if moves == MAX_MOVES {
                        return Err(Problem {
                            title: "Another program answers on the port of Pierside's backend".into(),
                            detail: format!("Port {port} of this computer doesn't lead to Pierside's backend, also after {MAX_MOVES} tries with other ports. Pierside sent it nothing."),
                            hint: Some("Find out which program listens there (Windows: netstat -ano, Linux: ss -ltnp), end it, then try again.".into()),
                            installed: None, retry: false, undo: false,
                        });
                    }
                    moves += 1;
                    say(&format!("Port {port} is used by another program: giving Pierside's backend another one (your settings are kept)"));
                    docker::run(dk, &["rm", "-f", CONTAINER], SHORT);
                    let o = create(dk, &run_image, &read_engine_facts(dk), free_port(), &mut token);
                    if !o.ok() {
                        return fail("Pierside's backend couldn't be created", &o);
                    }
                    waiting();
                    deadline = Instant::now() + READY;
                }
            }
            Err(o) if !restarted && exec_broken(&o) => {
                // Seen with Docker Engine in WSL: after the distro booted, dockerd's own start of the
                // backend (restart policy) can't be exec'd into ("write init-p: broken pipe") until it
                // is restarted; other containers, and the same image running `sleep`, are fine. Root
                // cause not found. One restart, also for the AI access bridge (a docker exec too).
                // Only an older version's container (no token in its environment) gets here; for the
                // others the app checks exec after the window opened (`exec_works`).
                restarted = true;
                say("Restarting Pierside's backend (it couldn't be reached after the engine started)");
                docker::run(dk, &["restart", CONTAINER], Duration::from_secs(60));
                waiting();
                last = o;
            }
            Err(o) => last = o,
        }
        thread::sleep(Duration::from_millis(500));
    }
    let logs = docker::run(dk, &["logs", "--tail", "30", CONTAINER], SHORT);
    Err(Problem {
        title: "Pierside's backend doesn't answer".into(),
        detail: format!("{}\n\nLast lines of its log:\n{}{}", last.problem(), logs.stdout, logs.stderr),
        hint: dk.wsl_distro().map(|_| {
            "Pierside reaches its backend in the WSL distro through Windows' localhost. Check that localhostForwarding isn't switched off in .wslconfig (or use networkingMode=mirrored), then try again.".to_string()
        }),
        installed: None, retry: false, undo: false,
    })
}

/// The backend container's last log lines, for the start screen's "Show backend logs" (a step that
/// takes longer than usual).
pub fn logs(dk: &Cli) -> String {
    let o = docker::run(dk, &["logs", "--tail", "50", CONTAINER], SHORT);
    let text = format!("{}{}", o.stdout, o.stderr);
    match text.trim().is_empty() {
        true if o.ok() => "(nothing in its log yet)".into(),
        true => o.problem(),
        false => text,
    }
}

/// `docker exec` into the backend fails in the runtime itself (not a missing token file). The CLI
/// prints that error on stdout (verified, docker-ce 29.10).
pub fn exec_broken(out: &Output) -> bool {
    !out.ok() && (out.stdout.contains("OCI runtime exec failed") || out.stderr.contains("OCI runtime exec failed"))
}

/// `docker exec` into the running backend works. Checked after the window opened, off the start's
/// path, since the start no longer needs exec but the AI access bridge does.
pub fn exec_works(dk: &Cli) -> Result<(), Output> {
    let o = docker::run(dk, &["exec", CONTAINER, "true"], SHORT);
    if exec_broken(&o) { Err(o) } else { Ok(()) }
}

/// What follows the check of `docker exec` after the window opened.
#[derive(Debug, PartialEq)]
pub enum AfterExec {
    Fine,
    /// Restart the backend and connect again.
    Restart,
    /// It was restarted for this already: the window stays, the user is told.
    Tell,
}

/// `restarted`: whether the start before this one was made by such a restart.
pub fn after_exec(works: bool, restarted: &std::sync::atomic::AtomicBool) -> AfterExec {
    use std::sync::atomic::Ordering::SeqCst;
    if works {
        restarted.store(false, SeqCst);
        AfterExec::Fine
    } else if restarted.swap(false, SeqCst) {
        AfterExec::Tell
    } else {
        restarted.store(true, SeqCst);
        AfterExec::Restart
    }
}

/// After `exec_works` failed: one restart brings exec back (see `ensure`). The token stays (it is in
/// the container's environment); the port may move, so the window reconnects afterwards.
pub fn restart(dk: &Cli) -> Output {
    docker::run(dk, &["restart", CONTAINER], Duration::from_secs(60))
}

/// Port and token of the running container (the port may change when it is restarted). The token is
/// the one it was given (`known_token`), else read from its token file (an older version's container),
/// which changes with every restart; the bool says whether exec was used for it.
fn connect(dk: &Cli, known_port: Option<u16>, known_token: Option<&str>) -> Result<(u16, String, bool), Output> {
    let port = match known_port {
        Some(p) => p,
        None => {
            let p = docker::run(dk, &["port", CONTAINER, "8080/tcp"], SHORT);
            parse_port(&p.stdout).ok_or(p)?
        }
    };
    if let Some(t) = known_token {
        return Ok((port, t.to_string(), false));
    }
    let t = docker::run(dk, &["exec", CONTAINER, "cat", TOKEN_FILE], SHORT);
    let token = t.stdout.trim().to_string();
    if !t.ok() || token.is_empty() {
        return Err(t);
    }
    Ok((port, token, true))
}

fn agent(timeout: Duration) -> ureq::Agent {
    ureq::AgentBuilder::new().timeout(timeout).redirects(0).build()
}

const ASK: Duration = Duration::from_secs(5);
/// How long nothing may answer before the port itself is doubted.
const SILENCE: Duration = Duration::from_secs(12);
const MAX_MOVES: u32 = 3;

/// Who is on the backend's port, found out without sending the token. Docker's word for the port isn't
/// enough: in a WSL distro Docker knows nothing of the ports taken on Windows, and any user's program may
/// listen there.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Identity {
    /// It knows the session token and is published on this port.
    Ours,
    /// It knows the token but doesn't say for which port (2.8.0), or for another one: also what a program on
    /// a port the backend had before gets when it passes the question on.
    Older,
    /// It has no `/standalone/proof`: an older backend, or something else (`old_is_ours`).
    Unproven,
    Foreign,
    /// Nothing answers, or not in HTTP.
    Silent,
}

#[derive(serde::Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
struct Proof {
    proof: String,
    port_proof: String,
}

/// Versions whose backend doesn't name its port in the proof. Local builds and `edge` do.
fn before_port_proof(version: &str) -> bool {
    let mut n = version.split('.').map(|p| p.parse::<u32>().ok());
    matches!((n.next().flatten(), n.next().flatten()), (Some(a), Some(b)) if a > 0 && (a, b) < (2, 9))
}

/// The version of the image the container runs: its label, by Docker's word.
fn container_version(dk: &Cli) -> String {
    let v = docker::run(dk, &["inspect", "--type", "container", "--format", r#"{{index .Config.Labels "org.opencontainers.image.version"}}"#, CONTAINER], SHORT);
    if v.ok() { v.stdout.trim().to_string() } else { String::new() }
}

/// What `/standalone/proof?nonce=` has to answer (routers/standalone.py, ui/src/host/proof.ts): the
/// HMAC-SHA256 of `<port>:<nonce>` (2.8.0: `<nonce>`) under the session token.
fn proof_ok(token: &str, what: &str, answer: &str) -> bool {
    use ring::hmac;
    let hex = |s: &str| -> Option<Vec<u8>> {
        s.as_bytes().chunks(2).map(|c| u8::from_str_radix(std::str::from_utf8(c).ok().filter(|c| c.len() == 2)?, 16).ok()).collect()
    };
    let key = hmac::Key::new(hmac::HMAC_SHA256, token.as_bytes());
    hex(answer).is_some_and(|tag| hmac::verify(&key, format!("pierside-proof:{what}").as_bytes(), &tag).is_ok())
}

/// The start of an answer's text: whoever sends it may not be ours.
fn short_text(r: ureq::Response) -> String {
    use std::io::Read;
    let mut s = String::new();
    let _ = r.into_reader().take(4096).read_to_string(&mut s);
    s
}

pub fn identify(port: u16, token: &str, timeout: Duration) -> Identity {
    let nonce = new_token();
    match agent(timeout).get(&format!("http://127.0.0.1:{port}/standalone/proof?nonce={nonce}")).call() {
        Ok(r) => match serde_json::from_str::<Proof>(&short_text(r)) {
            Ok(p) if proof_ok(token, &format!("{port}:{nonce}"), &p.port_proof) => Identity::Ours,
            Ok(p) if proof_ok(token, &nonce, &p.proof) => Identity::Older,
            _ => Identity::Foreign,
        },
        Err(ureq::Error::Status(403 | 404, _)) => Identity::Unproven,
        Err(ureq::Error::Status(500.., _)) | Err(ureq::Error::Transport(_)) => Identity::Silent,
        Err(_) => Identity::Foreign,
    }
}

/// An older backend can't prove itself: the container writes a random file into the folder it serves
/// without a token (`/app`), and that has to come back over the port. Err: exec into it failed.
fn old_is_ours(dk: &Cli, port: u16) -> Result<bool, Output> {
    let name = format!("proof-{}.txt", new_token());
    let sh = |script: &str| docker::run(dk, &["exec", CONTAINER, "sh", "-c", script, "sh", &name], SHORT);
    let made = sh(r#"cd "${PIERSIDE_UI_DIR:-/ui}" && cat /proc/sys/kernel/random/uuid > "$1" && cat "$1""#);
    let want = made.stdout.trim().to_string();
    if !made.ok() || want.len() < 32 {
        return Err(made);
    }
    let got = agent(ASK).get(&format!("http://127.0.0.1:{port}/app/{name}")).call().map(short_text).unwrap_or_default();
    sh(r#"rm -f "${PIERSIDE_UI_DIR:-/ui}/$1""#);
    Ok(got.trim() == want)
}

/// The backend answers inside its own container: if not on its port here too, the port is the problem.
fn serves_inside(dk: &Cli) -> bool {
    docker::run(dk, &["exec", CONTAINER, "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8080), 3)"], SHORT).ok()
}

fn answers(port: u16, token: &str) -> bool {
    agent(ASK).get(&format!("http://127.0.0.1:{port}/system/version")).set("X-Pierside-Token", token).call().is_ok()
}

#[derive(serde::Deserialize)]
struct Ticket {
    url: String,
}

/// The window's address for a ticket. Built here, only the ticket is taken from the answer: 127.0.0.1,
/// never `localhost`, which the webview tries at [::1] first, where the backend isn't published and
/// any program (also a container with host networking) can listen.
fn window_url(port: u16, answered: &str) -> Option<String> {
    let ticket = answered.split_once("ticket=")?.1.split(['&', '#']).next()?;
    let ok = !ticket.is_empty() && ticket.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_');
    ok.then(|| format!("http://127.0.0.1:{port}/app/?ticket={ticket}"))
}

/// A one-time link that opens the UI with a fresh session (routers/standalone.py).
pub fn ticket(b: &Backend) -> Result<String, String> {
    // Again: the start may have waited for the list of engines since.
    if b.still(ASK) != Identity::Ours {
        return Err(format!("http://127.0.0.1:{} doesn't answer as Pierside's backend", b.port));
    }
    let r = agent(ASK)
        .post(&format!("http://127.0.0.1:{}/standalone/ticket", b.port))
        .set("X-Pierside-Token", &b.token)
        .send_string("")
        .map_err(|e| e.to_string())?;
    let t: Ticket = serde_json::from_str(&short_text(r)).map_err(|e| e.to_string())?;
    window_url(b.port, &t.url).ok_or_else(|| "no ticket in the answer".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Recorded (Docker 29): a stopped container one of whose networks was removed.
    const NETWORK_GONE: &str = "Error response from daemon: failed to set up container networking: network 0627466e0480b9156bb01f2f2700c5fd1445d21840b00bf24d8595bea3c1c633 not found\nfailed to start containers: pierside-app\n";

    #[test]
    fn podman_is_recognised() {
        assert!(is_podman("Podman Engine;Conmon;OCI Runtime (crun);\n"));
        assert!(!is_podman("Engine;containerd;runc;docker-init;\n"));
        assert!(!is_podman(""));
        assert_eq!(podman_refused("Podman Engine;Conmon;\n").detail, "Engine components: Podman Engine, Conmon");
    }

    #[test]
    fn a_broken_exec_restarts_the_backend_once() {
        let restarted = std::sync::atomic::AtomicBool::new(false);
        assert_eq!(after_exec(false, &restarted), AfterExec::Restart);
        assert_eq!(after_exec(false, &restarted), AfterExec::Tell, "not for ever");
        assert_eq!(after_exec(false, &restarted), AfterExec::Restart, "a later start tries once more");
        assert_eq!(after_exec(true, &restarted), AfterExec::Fine);
        assert_eq!(after_exec(false, &restarted), AfterExec::Restart);
    }

    #[test]
    fn a_container_whose_network_is_gone_is_made_again() {
        let failed = |e: &str| Output { code: Some(1), stdout: String::new(), stderr: e.into() };
        assert!(network_gone(&failed(NETWORK_GONE)));
        assert!(!network_gone(&failed("Error response from daemon: Ports are not available: address already in use")));
        assert!(!network_gone(&failed("Error response from daemon: No such container: pierside-app")));
        assert!(!network_gone(&Output { code: Some(0), ..failed(NETWORK_GONE) }));
    }

    #[test]
    fn decides_what_to_do() {
        assert_eq!(decide(None, "sha:a"), Action::Run);
        assert_eq!(decide(Some(("sha:old", "running")), "sha:a"), Action::Recreate);
        assert_eq!(decide(Some(("sha:a", "running")), "sha:a"), Action::Reuse);
        assert_eq!(decide(Some(("sha:a", "restarting")), "sha:a"), Action::Reuse);
        assert_eq!(decide(Some(("sha:a", "exited")), "sha:a"), Action::Start);
        assert_eq!(decide(Some(("sha:a", "created")), "sha:a"), Action::Start);
        assert_eq!(decide(Some(("sha:a", "paused")), "sha:a"), Action::Unpause);
        assert_eq!(decide(Some(("sha:a", "dead")), "sha:a"), Action::Recreate);
    }

    #[test]
    fn parses_cli_output() {
        assert_eq!(parse_port("127.0.0.1:32772\n"), Some(32772));
        assert_eq!(parse_port("127.0.0.1:5000\n[::1]:5000\n"), Some(5000));
        assert_eq!(parse_port(""), None);
        assert_eq!(parse_port("Error: No public port '8080/tcp' published"), None);
        let e = |image: &str, state: &str, port, token: Option<&str>| Existing { image: image.into(), state: state.into(), port, token: token.map(Into::into), ours: false, own_command: false };
        assert_eq!(parse_inspect("sha256:abc exited\n"), Some(e("sha256:abc", "exited", None, None)));
        assert_eq!(parse_inspect("sha256:abc running 52362\n"), Some(e("sha256:abc", "running", Some(52362), None)));
        assert_eq!(parse_inspect("sha256:abc running 5000 5000\n"), Some(e("sha256:abc", "running", Some(5000), None)));
        assert_eq!(parse_inspect("sha256:abc running \n"), Some(e("sha256:abc", "running", None, None)));
        assert_eq!(parse_inspect(""), None);
        // With the token given at creation (TOKEN_ENV), running or not.
        assert_eq!(parse_inspect("sha256:abc running 5000 5000 token=0a1b\n"), Some(e("sha256:abc", "running", Some(5000), Some("0a1b"))));
        assert_eq!(parse_inspect("sha256:abc exited token=0a1b\n"), Some(e("sha256:abc", "exited", None, Some("0a1b"))));
        assert_eq!(parse_inspect("sha256:abc exited token=\n"), Some(e("sha256:abc", "exited", None, None)));
    }

    #[test]
    fn only_its_own_container_is_the_backend() {
        let e = |s: &str| parse_inspect(s).unwrap();
        let ours = e("sha256:abc running 5000 app cmd token=0a1b\n");
        assert!(ours.ours && ours.own_command && ours.port == Some(5000) && ours.token.as_deref() == Some("0a1b"));
        for a in [Action::Reuse, Action::Start, Action::Unpause, Action::Recreate] {
            assert!(not_ours(&ours, &a).is_none());
            // A user's own container of that name, or a planted one with the genuine image.
            for other in ["sha256:abc running 5000", "sha256:abc running 5000 cmd token=x", "sha256:abc running 5000 token=x app cmd", "sha256:abc running 5000 token= app cmd"] {
                assert!(not_ours(&e(other), &a).is_some_and(|p| p.detail.contains("wasn't made by Pierside")), "{other}");
            }
        }
        let odd = e("sha256:abc running 5000 app token=x cmd");
        assert!(not_ours(&odd, &Action::Reuse).is_some_and(|p| p.detail.contains("another command")));
        assert!(not_ours(&odd, &Action::Recreate).is_none(), "ours, replaced by a new one");
        // The command in INSPECT_FORMAT is the image's.
        let dockerfile = include_str!("../../../Dockerfile");
        assert!(dockerfile.contains(r#"CMD ["python", "-m", "app.server"]"#) && !dockerfile.contains("\nENTRYPOINT"));
    }

    #[test]
    fn a_version_the_registry_no_longer_has() {
        let o = |e: &str| Output { code: Some(1), stdout: String::new(), stderr: e.into() };
        // Recorded (engine 29, containerd store; then the classic store).
        assert!(image_gone(&o("Error response from daemon: failed to resolve reference \"ghcr.io/hemi131/pierside:2.3.0\": ghcr.io/hemi131/pierside:2.3.0: not found\n")));
        assert!(image_gone(&o("Error response from daemon: manifest unknown")));
        for other in [
            "error getting credentials - err: exec: \"docker-credential-desktop\": executable file not found in $PATH, out: ``",
            "Error response from daemon: failed to resolve reference \"ghcr.io/hemi131/pierside:2.7.2\": failed to do request: Head \"https://ghcr.io/v2/\": dial tcp: lookup ghcr.io: no such host",
            "Error response from daemon: error from registry: denied\ndenied",
        ] {
            assert!(!image_gone(&o(other)), "{other}");
        }
    }

    #[test]
    fn pull_progress() {
        // Recorded: `docker pull redis:7-alpine` without a TTY (Docker Desktop, CLI 29.9.3).
        let recorded = "7-alpine: Pulling from library/redis
4a603bc2424c: Pulling fs layer
ad83137ff0b2: Pulling fs layer
710f3da1112f: Pulling fs layer
6c0bde7286d0: Pulling fs layer
0e50696bc150: Pulling fs layer
f55179448640: Pulling fs layer
4f4fb700ef54: Pulling fs layer
4f4fb700ef54: Already exists
4a603bc2424c: Download complete
ad83137ff0b2: Download complete
710f3da1112f: Download complete
6c0bde7286d0: Download complete
0e50696bc150: Download complete
710f3da1112f: Pull complete
6c0bde7286d0: Pull complete
5864e364268f: Download complete
dfed3a5d50b9: Download complete
ad83137ff0b2: Pull complete
f55179448640: Download complete
f55179448640: Pull complete
4f4fb700ef54: Pull complete
0e50696bc150: Pull complete
4a603bc2424c: Pull complete
Digest: sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe
Status: Downloaded newer image for redis:7-alpine
docker.io/library/redis:7-alpine";
        let mut p = PullProgress::default();
        let mut seen = Vec::new();
        for line in recorded.lines() {
            p.feed(line);
            if let Some(s) = p.summary() {
                if seen.last() != Some(&s) {
                    seen.push(s);
                }
            }
        }
        assert_eq!(seen.first().map(String::as_str), Some("0 of 1 layers downloaded"));
        assert!(seen.contains(&"6 of 7 layers downloaded".to_string()), "{seen:?}");
        assert!(seen.contains(&"Unpacking: 4 of 7 layers".to_string()), "{seen:?}");
        // The two blobs that weren't announced as layers don't count.
        assert_eq!(seen.last().map(String::as_str), Some("Finishing"));
        assert!(!seen.iter().any(|s| s.contains("of 8") || s.contains("of 9")), "{seen:?}");
        // The classic store's lines, and nothing from other output.
        let mut q = PullProgress::default();
        for l in ["abcdef012345: Waiting", "abcdef012345: Downloading", "abcdef012345: Verifying Checksum", "latest: Pulling from x", "Status: up to date"] {
            q.feed(l);
        }
        assert_eq!(q.summary().as_deref(), Some("0 of 1 layers downloaded"));
        q.feed("abcdef012345: Extracting");
        assert_eq!(q.summary().as_deref(), Some("Unpacking: 0 of 1 layers"));
        assert_eq!(PullProgress::default().summary(), None);
    }

    #[test]
    fn pull_fraction() {
        let mut p = PullProgress::default();
        assert_eq!(p.fraction(), None);
        p.feed("aaaaaaaaaaaa: Pulling fs layer");
        p.feed("bbbbbbbbbbbb: Pulling fs layer");
        assert_eq!(p.fraction(), Some(0.0));
        p.feed("aaaaaaaaaaaa: Download complete");
        assert_eq!(p.fraction(), Some(0.25));
        p.feed("bbbbbbbbbbbb: Already exists");
        assert_eq!(p.fraction(), Some(0.75));
        p.feed("aaaaaaaaaaaa: Pull complete");
        assert_eq!(p.fraction(), Some(1.0));
        // Going back never lowers it (a late "Downloading" line).
        p.feed("aaaaaaaaaaaa: Downloading");
        assert_eq!(p.fraction(), Some(1.0));
        // A successful pull ends full, also without every layer's last line; without layers there is no bar.
        p.feed("cccccccccccc: Pulling fs layer");
        assert!(p.fraction() < Some(1.0));
        p.finish();
        assert_eq!((p.fraction(), p.summary().as_deref()), (Some(1.0), Some("Finishing")));
        let mut none = PullProgress::default();
        none.finish();
        assert_eq!(none.fraction(), None);
    }

    #[test]
    fn context_labels() {
        let rd = context_label("rancher-desktop");
        assert_eq!((rd.label.as_str(), rd.sub.as_deref()), ("Rancher Desktop", Some("context rancher-desktop")));
        assert_eq!(context_label("desktop-linux").label, "Docker Desktop");
        let other = context_label("prod-ssh");
        assert_eq!((other.label.as_str(), other.sub), ("docker context \"prod-ssh\"", None));
    }

    #[test]
    fn transient_failures() {
        let o = |err: &str| Output { code: Some(1), stdout: String::new(), stderr: err.into() };
        assert!(transient(&o("error during connect: ssh: connect to host 10.0.0.5 port 22: Connection refused")));
        assert!(transient(&o("Cannot connect: dial tcp 10.0.0.5:2376: i/o timeout")));
        assert!(transient(&o("ssh: Could not resolve hostname prod: No such host is known.")));
        assert!(transient(&o("dial tcp: lookup prod.example: no such host")));
        assert!(!transient(&o("permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock")));
        assert!(!transient(&o("context \"x\": context not found")));
        assert!(!transient(&o("Error response from daemon: client version 1.52 is too new")));
        assert!(!transient(&o("")));
    }

    #[test]
    fn a_timeout_is_not_a_missing_container() {
        let o = |code: Option<i32>, err: &str| Output { code, stdout: "[]\n".into(), stderr: err.into() };
        assert!(settled(&o(Some(0), "")));
        // Recorded (CLI 29.9, engine 29.9).
        assert!(settled(&o(Some(1), "Error response from daemon: No such container: pierside-app")));
        assert!(settled(&o(Some(1), "Error response from daemon: No such image: ghcr.io/hemi131/pierside:2.6.0")));
        assert!(!settled(&o(None, "")), "timed out");
        for gone in ["error during connect: Get \"http://srv:2375/v1.52/containers/pierside-app/json\": dial tcp: lookup srv: no such host", "failed to connect to the docker API at unix:///run/docker.sock: connect: no such file or directory"] {
            assert!(!settled(&o(Some(1), gone)), "{gone}");
        }
        assert!(!settled(&o(Some(1), "error during connect: EOF")));
    }

    /// A real pull through run_lines (needs an engine and the internet): `cargo test -- --ignored live_pull --nocapture`.
    #[test]
    #[ignore]
    fn live_pull() {
        let dk = Cli::Native(docker::find().expect("docker CLI"));
        let image = "redis:7-alpine";
        docker::run(&dk, &["image", "rm", image], SHORT);
        let mut p = PullProgress::default();
        let mut seen: Vec<String> = Vec::new();
        let out = docker::run_lines(&dk, &["pull", image], PULL, &|| false, &mut |line| {
            p.feed(line);
            if let Some(s) = p.summary() {
                if seen.last() != Some(&s) {
                    println!("{s}");
                    seen.push(s);
                }
            }
        });
        assert!(out.ok(), "{}", out.problem());
        assert!(out.stdout.contains("Status: Downloaded newer image"), "{}", out.stdout);
        assert!(seen.len() >= 3, "{seen:?}");
        assert_eq!(seen.last().map(String::as_str), Some("Finishing"));
    }

    #[test]
    fn which_old_images_go() {
        let t = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert!(removable(&t(&["ghcr.io/hemi131/pierside:2.0.0"]), 0, ""));
        assert!(removable(&t(&[]), 0, ""), "untagged: :edge moved on");
        assert!(!removable(&t(&["ghcr.io/hemi131/pierside:2.0.0"]), 1, ""), "a container uses it");
        assert!(!removable(&t(&["ghcr.io/hemi131/pierside:2.0.0", "pierside/extension:dev"]), 0, ""), "also someone else's tag");
        assert!(!removable(&t(&["ghcr.io/hemi131/pierside-extension:2.0.0"]), 0, ""), "Docker Desktop's extension image");
        assert!(!removable(&t(&["ghcr.io/hemi131/pierside:2.0.0"]), 0, "ghcr.io/hemi131/pierside:2.0.0 Pierside"), "Rancher's extension");
    }

    #[test]
    fn image_names() {
        assert_eq!(image_for_version("0.0.0"), "ghcr.io/hemi131/pierside:edge");
        assert_eq!(image_for_version("1.6.0"), "ghcr.io/hemi131/pierside:1.6.0");
    }

    #[test]
    fn engine_facts_decide_the_socket_mount() {
        let plain = engine_facts(r#"["name=seccomp,profile=builtin","name=cgroupns"]"#, "unix:///var/run/docker.sock");
        assert_eq!(plain, EngineFacts::default());
        let rootless = engine_facts(r#"["name=seccomp,profile=builtin","name=rootless","name=cgroupns"]"#, "unix:///run/user/1000/docker.sock");
        assert!(rootless.rootless && rootless.socket == "/run/user/1000/docker.sock");
        let a = run_args("img", &rootless, None).join(" ");
        assert!(a.contains("-v /run/user/1000/docker.sock:/var/run/docker.sock"), "{a}");
        // Rootless behind ssh: the socket isn't known here, keep the usual one.
        for (at, away) in [
            ("ssh://me@box", true), ("ssh://me@box:2222/run/docker.sock", true), ("tcp://10.0.0.5:2376\n", true), ("TCP://Srv.example:2376", true), ("tcp://[2001:db8::1]:2375", true),
            ("ssh://127.0.0.1.example", true), ("ssh://localhost@box", true),
            ("unix:///var/run/docker.sock", false), ("npipe:////./pipe/docker_engine", false), ("", false), ("tcp://localhost:2375", false), ("tcp://127.0.0.1:2375", false),
            ("ssh://me@LOCALHOST:22", false), ("tcp://[::1]:2375", false), ("ssh://me@127.0.1.1", false),
        ] {
            assert_eq!(elsewhere(at), away, "{at}");
        }
        assert_eq!(engine_facts(r#"["name=rootless"]"#, "ssh://me@box").socket, "/var/run/docker.sock");
        let selinux = engine_facts(r#"["name=selinux","name=seccomp,profile=builtin"]"#, "npipe:////./pipe/docker_engine");
        assert!(selinux.selinux && !selinux.rootless);
        let a = run_args("img", &selinux, None).join(" ");
        assert!(a.contains("--security-opt label=disable") && a.ends_with(" img"), "{a}");
        assert_eq!(parse_security_options("not json"), (false, false));
        assert_eq!(unix_socket("npipe:////./pipe/docker_engine"), None);
    }

    #[test]
    fn run_matches_the_extensions_compose_file() {
        let a = run_args("img", &EngineFacts::default(), None).join(" ");
        assert!(a.contains(&format!("--name {CONTAINER} ")));
        assert!(a.contains("-e PIERSIDE_HOST=app"));
        assert!(a.contains("-e PIERSIDE_WS_TOKEN -v") && !a.contains("PIERSIDE_WS_TOKEN="), "{a}");
        assert!(a.contains(&format!("-v {VOLUME}:/data")));
        assert!(a.contains("-p 127.0.0.1::8080"));
        assert!(a.contains("-v /var/run/docker.sock:/var/run/docker.sock"));
        assert!(!a.contains("label=disable"));
        assert!(a.ends_with(" img"));
        let fixed = run_args("img", &EngineFacts::default(), Some(40123)).join(" ");
        assert!(fixed.contains("-p 127.0.0.1:40123:8080"), "{fixed}");
    }

    #[test]
    fn tokens_are_new_and_url_safe() {
        let (a, b) = (new_token(), new_token());
        assert_ne!(a, b);
        assert!(a.len() == 48 && a.bytes().all(|c| c.is_ascii_hexdigit()), "{a}");
    }

    #[test]
    fn nothing_is_created_on_another_computer() {
        let refused = |made, at: &str| refuse_elsewhere(made, || at.to_string());
        for at in ["ssh://me@box", "tcp://10.0.0.5:2376"] {
            let p = refused(false, at).unwrap();
            assert!(p.detail.contains(at) && p.detail.contains("Nothing was created there"), "{}", p.detail);
            assert!(refused(true, at).is_none(), "{at}: a backend that is there is tried");
        }
        for at in ["ssh://me@localhost:2222", "npipe:////./pipe/docker_engine", "unix:///var/run/docker.sock", ""] {
            assert!(refused(false, at).is_none(), "{at}");
        }
    }

    #[test]
    fn a_backend_proves_that_it_knows_the_token() {
        // The same vector as dev/tests/test_app_trust.py and test_proof.mjs.
        let (token, nonce) = ("0123456789abcdef", "00112233445566778899aabbccddeeff");
        let good = "75e46bfc566897bf9072414ebbb276f9e9a7d3934e1a72d1eb8de7756a659bd4";
        assert!(proof_ok(token, nonce, good));
        assert!(!proof_ok("another", nonce, good) && !proof_ok(token, "ff", good));
        for bad in ["", "zz", "a", "é", &good[..62]] {
            assert!(!proof_ok(token, nonce, bad), "{bad}");
        }
        assert!(proof_ok(token, &format!("4000:{nonce}"), "3677ae731b74fd91437cb15f56c6c88cd11960146907d7bbb414a068f640c85f"));
        for (version, before) in [("2.8.0", true), ("2.8.1", true), ("2.0.0", true), ("2.9.0-rc1", false), ("2.9.0", false), ("3.0.0", false), ("0.0.0", false), ("edge", false), ("", false)] {
            assert_eq!(before_port_proof(version), before, "{version}");
        }
    }

    /// A program on the port the backend had before passes the questions on to it, and may leave out the
    /// part that names the port.
    #[test]
    fn a_relay_on_an_old_port_is_not_ours() {
        use ring::hmac;
        use std::io::{Read, Write};
        let relay = |published: Option<u16>, keep: bool| -> u16 {
            let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = l.local_addr().unwrap().port();
            thread::spawn(move || {
                for mut s in l.incoming().flatten() {
                    let mut buf = [0u8; 4096];
                    let n = s.read(&mut buf).unwrap_or(0);
                    let asked = String::from_utf8_lossy(&buf[..n]).into_owned();
                    let nonce = asked.split("nonce=").nth(1).unwrap_or("").split(' ').next().unwrap().to_string();
                    let tag = |what: String| -> String {
                        let key = hmac::Key::new(hmac::HMAC_SHA256, b"s3cret");
                        hmac::sign(&key, format!("pierside-proof:{what}").as_bytes()).as_ref().iter().map(|b| format!("{b:02x}")).collect()
                    };
                    let mut body = format!("{{\"proof\":\"{}\"", tag(nonce.clone()));
                    if keep {
                        body += &format!(",\"portProof\":\"{}\"", tag(format!("{}:{nonce}", published.unwrap_or(port))));
                    }
                    body += "}";
                    let _ = s.write_all(format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes());
                }
            });
            port
        };
        let t = Duration::from_secs(2);
        let b = |port, shown| Backend { port, token: "s3cret".into(), exec_seen: false, shown };
        assert_eq!(identify(relay(None, true), "s3cret", t), Identity::Ours);
        for keep in [true, false] {
            let port = relay(Some(1), keep);
            assert_eq!(identify(port, "s3cret", t), Identity::Older);
            assert_eq!(b(port, Identity::Ours).still(t), Identity::Older);
            assert!(ticket(&b(port, Identity::Ours)).is_err());
            assert_eq!(b(port, Identity::Older).still(t), Identity::Ours);
        }
    }

    /// One listener that gives every request the same answer, and what it was sent.
    fn stand_in(answer: &'static str) -> (u16, std::sync::mpsc::Receiver<String>) {
        use std::io::{Read, Write};
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let (tx, rx) = std::sync::mpsc::channel();
        thread::spawn(move || {
            for mut s in l.incoming().flatten() {
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let _ = tx.send(String::from_utf8_lossy(&buf[..n]).into_owned());
                let _ = s.write_all(answer.as_bytes());
            }
        });
        (port, rx)
    }

    #[test]
    fn another_program_on_the_port_never_gets_the_token() {
        let t = Duration::from_secs(2);
        for (answer, want) in [
            ("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}", Identity::Foreign),
            ("HTTP/1.1 200 OK\r\nContent-Length: 16\r\nConnection: close\r\n\r\n{\"proof\":\"0011\"}", Identity::Foreign),
            ("HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n", Identity::Foreign),
            ("HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n", Identity::Unproven),
            ("SSH-2.0-x\r\n", Identity::Silent),
        ] {
            let (port, got) = stand_in(answer);
            assert_eq!(identify(port, "s3cret", t), want, "{answer}");
            let b = Backend { port, token: "s3cret".into(), exec_seen: false, shown: Identity::Ours };
            assert!(ticket(&b).is_err());
            for sent in got.try_iter() {
                assert!(!sent.contains("s3cret"), "{sent}");
            }
        }
    }

    /// Programs that hold these ports on this computer, and everything they were sent.
    fn squat(ports: std::ops::Range<u16>, answer: &'static str) -> (Vec<u16>, std::sync::mpsc::Receiver<String>, std::sync::Arc<std::sync::atomic::AtomicBool>) {
        use std::io::{Read, Write};
        use std::sync::atomic::{AtomicBool, Ordering};
        let (tx, rx) = std::sync::mpsc::channel();
        let stop = std::sync::Arc::new(AtomicBool::new(false));
        let mut held = vec![];
        for p in ports {
            let Ok(l) = std::net::TcpListener::bind(("127.0.0.1", p)) else { continue };
            l.set_nonblocking(true).unwrap();
            held.push(p);
            let (tx, stop) = (tx.clone(), stop.clone());
            thread::spawn(move || {
                while !stop.load(Ordering::SeqCst) {
                    let Ok((mut s, _)) = l.accept() else {
                        thread::sleep(Duration::from_millis(20));
                        continue;
                    };
                    let _ = s.set_nonblocking(false);
                    let _ = s.set_read_timeout(Some(Duration::from_secs(1)));
                    let mut buf = [0u8; 4096];
                    let n = s.read(&mut buf).unwrap_or(0);
                    let _ = tx.send(String::from_utf8_lossy(&buf[..n]).into_owned());
                    let _ = s.write_all(answer.as_bytes());
                }
            });
        }
        (held, rx, stop)
    }

    /// `cargo test live_backend -- --ignored --nocapture`, on Pierside's own engine while the app runs on it,
    /// with a container and volume of its own. PIERSIDE_TEST_IMAGE: this source's backend, PIERSIDE_TEST_OLD:
    /// a release up to 2.8.x (no proof, or one without the port); both already on the engine.
    #[test]
    #[ignore]
    fn live_backend() {
        use std::sync::atomic::Ordering;
        let dk = Cli::Wsl { wsl: crate::wsl::exe().unwrap(), distro: own_engine::DISTRO.into() };
        docker::set_choice(docker::Choice::Wsl(own_engine::DISTRO.into()));
        let (new, old) = (std::env::var("PIERSIDE_TEST_IMAGE").unwrap(), std::env::var("PIERSIDE_TEST_OLD").unwrap());
        let clean = || {
            docker::run(&dk, &["rm", "-f", CONTAINER], SHORT);
            docker::run(&dk, &["volume", "rm", VOLUME], SHORT);
        };
        let start = |image: &str| {
            let t = Instant::now();
            let r = ensure(&dk, image, false, &|e| if let Event::Step(s) = e { println!("    {}", s.text) }, &|| false);
            println!("  {:?} in {} ms", r.as_ref().map(|b| (b.port, b.shown)).map_err(|p| (&p.title, &p.detail)), t.elapsed().as_millis());
            r.map_err(|p| p.title)
        };
        let opens = |b: &Backend| {
            let url = ticket(b).unwrap();
            assert!(url.starts_with("http://127.0.0.1:"), "{url}");
            assert_eq!(agent(ASK).get(&url).call().unwrap().status(), 200);
        };
        clean();
        let ran = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            println!("a new container, then a reuse");
            let b = start(&new).unwrap();
            assert_eq!(b.shown, Identity::Ours);
            opens(&b);
            assert_eq!(start(&new).unwrap().token, b.token);
            let mut next = b.port;
            for (what, image, answer) in [
                ("a web server on the port", &new, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"),
                ("a program that doesn't speak HTTP", &new, "hello\r\n"),
                ("an older backend", &old, ""),
                ("an older backend, a web server that answers 404", &old, "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
            ] {
                println!("{what}");
                docker::run(&dk, &["rm", "-f", CONTAINER], SHORT);
                // Docker picks the ports in turn, so one of the next ones.
                let base = if (32768..60000).contains(&next) { next } else { 32768 };
                let (held, got, stop) = squat(if answer.is_empty() { 0..0 } else { base + 1..base + 60 }, answer);
                let r = start(image);
                stop.store(true, Ordering::SeqCst);
                let b = r.unwrap();
                assert_eq!(b.shown != Identity::Ours, image == &old);
                assert!(!held.contains(&b.port), "{} is held", b.port);
                opens(&b);
                let sent: Vec<String> = got.try_iter().collect();
                println!("  the other program was asked {} times", sent.len());
                assert_eq!(sent.is_empty(), answer.is_empty(), "Docker's pick was among the held ports");
                assert!(sent.iter().all(|s| !s.contains(&b.token) && !s.to_lowercase().contains("x-pierside-token")), "{sent:?}");
                if b.port < 49152 {
                    next = b.port;
                }
            }
        }));
        clean();
        if let Err(e) = ran {
            std::panic::resume_unwind(e);
        }
    }

    /// PIERSIDE_TEST_IMAGE=<a backend image on the own engine> cargo test live_network_gone -- --ignored
    /// (container `pierside-app-live-test`, removed at the end; not side by side with live_backend).
    #[test]
    #[ignore]
    fn live_network_gone() {
        let dk = Cli::Wsl { wsl: crate::wsl::exe().unwrap(), distro: own_engine::DISTRO.into() };
        docker::set_choice(docker::Choice::Wsl(own_engine::DISTRO.into()));
        let image = std::env::var("PIERSIDE_TEST_IMAGE").unwrap();
        const NET: &str = "pierside-app-live-test-net";
        let start = || ensure(&dk, &image, false, &|_| {}, &|| false).map(|b| b.port).map_err(|p| format!("{}: {}", p.title, p.detail));
        let ran = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            start().unwrap();
            for args in [&["network", "create", NET][..], &["network", "connect", NET, CONTAINER], &["stop", "-t", "0", CONTAINER], &["network", "rm", NET]] {
                assert!(docker::run(&dk, args, SHORT).ok(), "{args:?}");
            }
            assert!(network_gone(&docker::run(&dk, &["start", CONTAINER], SHORT)));
            start().unwrap();
        }));
        for args in [&["rm", "-f", CONTAINER][..], &["volume", "rm", VOLUME], &["network", "rm", NET]] {
            docker::run(&dk, args, SHORT);
        }
        if let Err(e) = ran {
            std::panic::resume_unwind(e);
        }
    }

    #[test]
    fn the_window_never_goes_to_localhost() {
        let url = |a: &str| window_url(32768, a);
        assert_eq!(url("http://localhost:32768/app/?ticket=aB-_9").as_deref(), Some("http://127.0.0.1:32768/app/?ticket=aB-_9"));
        assert_eq!(url("http://evil.example:1/?ticket=x#y").as_deref(), Some("http://127.0.0.1:32768/app/?ticket=x"));
        for bad in ["", "http://localhost/app/", "x?ticket=", "x?ticket=a/b", "x?ticket=a%20b"] {
            assert_eq!(url(bad), None, "{bad}");
        }
    }

    #[test]
    fn recognises_a_broken_exec() {
        let out = |e: &str| Output { code: Some(128), stdout: String::new(), stderr: e.into() };
        // Recorded: docker-ce 29.10 in a WSL2 distro, after the distro booted; on stdout.
        let msg = "OCI runtime exec failed: exec failed: unable to start container process: error copying bootstrap data to pipe: write init-p: broken pipe\r\n";
        assert!(exec_broken(&Output { code: Some(128), stdout: msg.into(), stderr: String::new() }));
        assert!(exec_broken(&out(msg)));
        assert!(!exec_broken(&out("cat: can't open '/run/pierside-token': No such file or directory")));
        assert!(!exec_broken(&out("Error response from daemon: container abc is not running")));
    }

    #[test]
    fn recognises_a_taken_port() {
        let out = |e: &str| Output { code: Some(125), stdout: String::new(), stderr: e.into() };
        assert!(port_taken(&out("docker: Error response from daemon: ... RootlessKit PortManager.AddPort(): listen tcp4 127.0.0.1:32768: bind: address already in use")));
        assert!(port_taken(&out("Bind for 127.0.0.1:32768 failed: port is already allocated")));
        assert!(!port_taken(&out("Unable to find image 'x' locally")));
    }
}
