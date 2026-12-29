//! Pierside's desktop app (Windows first). The window opens on a small start screen (../splash)
//! while backend::ensure finds the engine (the docker CLI's current context) and starts or reuses
//! the backend container; then it shows the UI that backend serves at http://127.0.0.1:<port>/app/,
//! signed in with a one-time ticket. That page reaches the app through the commands below and the
//! dialog / notification / opener plugins, as granted by capabilities/remote-ui.json; the
//! navigation guard keeps every other address out of the window.

mod autostart;
mod backend;
mod bridge;
mod cli_context;
mod cli_download;
#[cfg(windows)]
mod cli_http;
#[cfg(any(windows, test))]
mod cli_paths;
mod cli_pipe;
mod control;
mod docker;
mod engines;
mod hostbin;
mod menu;
mod notices;
mod own_engine;
mod sessionend;
mod settings;
mod tray;
mod unsaved;
mod update;
mod user_path;
mod wslconfig;
mod wsl;

use serde::Serialize;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU16, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use tauri::ipc::Channel;
use tauri::webview::NewWindowResponse;
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, Url, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_window_state::WindowExt;

#[derive(Clone, Serialize)]
#[serde(tag = "type", rename_all = "camelCase")]
enum Status {
    /// The engine this start uses (the start screen's header).
    Engine(backend::Engine),
    Step(backend::Step),
    Waiting(backend::Waiting),
    Failed(backend::Problem),
    Ready,
    /// The start screen shows the list of contexts (choose_context).
    Choose,
}

struct Shell {
    /// WSL: keeps the chosen distro running while the app runs (`keep_distro`).
    keepalive: Mutex<Option<(String, std::process::Child)>>,
    image: String,
    /// The backend's host port, for the navigation guard (0 = none yet).
    port: Arc<AtomicU16>,
    /// The backend the window shows, to check that it still is ours before a page of it loads (a reload).
    backend: Mutex<Option<backend::Backend>>,
    /// That check was just made: the start's own navigation.
    proven: AtomicBool,
    starting: AtomicBool,
    /// Ends a wait for the engine (a new start follows: another context).
    cancel: AtomicBool,
    /// The next start runs the backend container's own image (start_installed).
    use_installed: AtomicBool,
    /// An engine was chosen in this run: a first start goes on to it instead of opening the list.
    picked: AtomicBool,
    /// The start screen's list of engines is open (`choosing`): a start that reaches the backend
    /// meanwhile waits instead of taking the window away from the list.
    hold: AtomicBool,
    /// Counts starts, so a delayed notification belongs to the start it was meant for.
    attempt: AtomicU64,
    /// The failure a desktop notification already told about (notify_unseen), until a start succeeds.
    told: Mutex<Option<String>>,
    history: Mutex<Vec<Status>>,
    splash: Mutex<Option<Url>>,
    runs: Arc<bridge::Runs>,
    /// The app is ending (`quit`, an update): nothing starts any more, and no distro is held.
    quitting: AtomicBool,
    /// Pierside was started again while it was ending: it comes back afterwards.
    reopen: AtomicBool,
    /// A question about closing or quitting is open.
    asking: AtomicBool,
    /// What the page still has to save or send (`unsaved_work`).
    unsaved: Mutex<unsaved::Unsaved>,
    /// The start under way follows a restart of the backend for a broken `docker exec` (backend::after_exec).
    exec_restarted: AtomicBool,
    /// The user's terminal set up for the own engine by this start (`pierside start --wait`).
    terminal: Mutex<control::Setup>,
}

impl Shell {
    /// The CLI for the app's choice: the docker on this computer, or the one in the chosen WSL distro.
    fn cli(&self) -> Option<docker::Cli> {
        docker::cli(self.docker().as_deref())
    }

    /// The docker CLI on this computer (None: not found): the user's own, else the one Pierside
    /// downloaded (cli_download.rs), which may arrive while the app runs.
    fn docker(&self) -> Option<PathBuf> {
        docker::find()
    }

    /// A WSL distro stops a few seconds after its last wsl.exe session ends, with dockerd and every
    /// container in it, systemd or not (verified with WSL 2.6). While the app runs on one, it holds
    /// one session: a `cat` (the own engine: own_engine::hold_args) reading a pipe from the app, which ends when the app does (even when it
    /// crashes: the pipe closes). Killing wsl.exe instead would leave its process in the distro.
    /// Letting go of Pierside's own engine (quit, another engine chosen) stops its dockerd first, so
    /// its containers stop cleanly instead of dying with the distro.
    fn keep_distro(&self, distro: Option<&str>) {
        if distro != Some(own_engine::DISTRO) {
            // Before the engine stops: that takes a while, and Windows may end the app first.
            cli_context::follow(false);
        }
        self.hold_distro(distro);
        // The named pipe to the own engine (cli_pipe.rs) is there while the app holds it.
        if distro == Some(own_engine::DISTRO) && cli_context::enabled() && !self.quitting.load(Ordering::SeqCst) {
            cli_pipe::serve();
        } else {
            cli_pipe::stop();
        }
    }

    fn hold_distro(&self, distro: Option<&str>) {
        let mut k = self.keepalive.lock().unwrap();
        // Checked under the lock: a start under way can't take the distro back after stop_all let go.
        if distro.is_some() && self.quitting.load(Ordering::SeqCst) {
            return;
        }
        if let Some((d, child)) = k.as_mut() {
            if Some(d.as_str()) == distro && matches!(child.try_wait(), Ok(None)) {
                return; // still holding it
            }
        }
        if let Some((d, mut old)) = k.take() {
            if d == own_engine::DISTRO && distro != Some(own_engine::DISTRO) {
                // Over the session it holds; a new wsl.exe only when that one is gone.
                let stopped = own_engine::stop_held(&mut old);
                sessionend::note(if stopped { "the engine stopped" } else { "the holding session didn't confirm the stop" });
                if !stopped && !docker::session_ending() {
                    let _ = own_engine::stop();
                }
            }
            drop(old.stdin.take()); // EOF: it ends
            std::thread::spawn(move || {
                let _ = old.wait();
            });
        }
        let (Some(d), Some(wsl)) = (distro, wsl::exe()) else { return };
        if docker::session_ending() {
            return;
        }
        let mut cmd = std::process::Command::new(wsl);
        if d == own_engine::DISTRO {
            cmd.args(own_engine::hold_args());
        } else {
            cmd.args(["-d", d, "--exec", "cat"]);
        }
        cmd.stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        if let Ok(child) = cmd.spawn() {
            *k = Some((d.to_string(), child));
        }
    }

    fn report(&self, app: &AppHandle, s: Status) {
        {
            let mut h = self.history.lock().unwrap();
            if matches!(s, Status::Step(_) | Status::Engine(_)) && h.iter().any(|x| matches!(x, Status::Failed(_) | Status::Ready)) {
                h.clear(); // a new attempt after a failure or a reconnect
            }
            match (h.last_mut(), &s) {
                // The same step again: its progress changed.
                (Some(Status::Step(last)), Status::Step(new)) if last.text == new.text => *last = new.clone(),
                _ => h.push(s.clone()),
            }
        }
        match &s {
            // Once per problem: the start screen's automatic retries fail the same way again and again.
            Status::Failed(p) => {
                let mut told = self.told.lock().unwrap();
                if told.as_deref() != Some(p.title.as_str()) && notify_unseen(app, "Pierside couldn't start", &p.title) {
                    *told = Some(p.title.clone());
                }
            }
            Status::Ready => *self.told.lock().unwrap() = None,
            Status::Waiting(w) => {
                // An engine still starting at sign-in is normal: only a wait that goes on is worth a word.
                let (app, attempt, title) = (app.clone(), self.attempt.load(Ordering::SeqCst), w.title.clone());
                std::thread::spawn(move || {
                    std::thread::sleep(WAIT_NOTICE);
                    let shell = app.state::<Shell>();
                    let still = shell.attempt.load(Ordering::SeqCst) == attempt
                        && matches!(shell.history.lock().unwrap().last(), Some(Status::Waiting(_)));
                    if still {
                        notify_unseen(&app, "Pierside is still waiting", &title);
                    }
                });
            }
            _ => {}
        }
        let _ = app.emit("status", s);
    }
}

/// How long a wait for the engine goes on before a minimized window says so.
const WAIT_NOTICE: std::time::Duration = std::time::Duration::from_secs(120);

/// A desktop notification, and the taskbar button asking for attention, when the window isn't in
/// view (a start at sign-in, minimized): otherwise a failed start would go unnoticed.
/// true: it was told.
fn notify_unseen(app: &AppHandle, title: &str, body: &str) -> bool {
    use tauri_plugin_notification::NotificationExt;
    let Some(w) = app.get_webview_window("main") else { return false };
    let unseen = w.is_minimized().unwrap_or(false) || !w.is_visible().unwrap_or(true);
    if !unseen {
        return false;
    }
    let _ = app.notification().builder().title(title).body(body).show();
    let _ = w.request_user_attention(Some(tauri::UserAttentionType::Informational));
    true
}

/// Find or start the backend, then show its UI. Runs once at a time, off the main thread.
fn launch(app: AppHandle) {
    let shell = app.state::<Shell>();
    if shell.quitting.load(Ordering::SeqCst) || shell.starting.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        shell.history.lock().unwrap().clear();
        shell.cancel.store(false, Ordering::SeqCst);
        docker::apply_next(); // after the line above: a choice made from here on cancels this start
        shell.attempt.fetch_add(1, Ordering::SeqCst);
        let report = |e: backend::Event| {
            shell.report(
                &app,
                match e {
                    backend::Event::Step(s) => Status::Step(s),
                    backend::Event::Waiting(w) => Status::Waiting(w),
                    backend::Event::Engine(e) => Status::Engine(e),
                },
            )
        };
        let cancelled = || shell.cancel.load(Ordering::SeqCst) || shell.quitting.load(Ordering::SeqCst);
        // Until a start has reached the backend once, the first screen is the list of engines; the
        // start follows the choice made there (and Try again retries it).
        let config = app.path().app_config_dir().ok();
        if !shell.picked.load(Ordering::SeqCst) && config.as_deref().is_some_and(settings::first_start) {
            shell.report(&app, Status::Choose);
            shell.starting.store(false, Ordering::SeqCst);
            return;
        }
        timing("launch");
        docker::pin_context(None); // follow `docker context use` again
        // The CLI's current context is Pierside's own `pierside` (the user made it current): start on
        // the own engine directly, not through the app's own pipe (cli_context.rs).
        if let Some(dk) = shell.docker() {
            if cli_context::app_would_use_ours(&dk, &docker::choice()) {
                docker::set_choice(docker::Choice::Wsl(own_engine::DISTRO.into()));
            }
        }
        // The CLI's own context with only the CLI Pierside downloaded: that CLI has no engine of its
        // own (its `default` is Docker Desktop's pipe), so this is the no-CLI case.
        let cli = match docker::choice() {
            docker::Choice::Context(None) if docker::find_own().is_none() => None,
            _ => shell.cli(),
        };
        match cli.as_ref().and_then(|c| c.wsl_distro()) {
            // Pierside's own engine may not be installed yet: own_engine::ensure holds it once it is
            // (and letting go of it here would stop it, on every reconnect).
            Some(own_engine::DISTRO) => {}
            d => shell.keep_distro(d),
        }
        // No docker CLI on Windows (most often: no Docker at all yet): after the problem, the list
        // of engines opens by itself with Pierside's own engine; Cancel there shows the problem.
        let offer_list = cli.is_none() && cfg!(windows) && !matches!(docker::choice(), docker::Choice::Wsl(_)) && wsl::exe().is_some();
        let result = match &cli {
            None if matches!(docker::choice(), docker::Choice::Wsl(_)) => Err(backend::Problem {
                title: "WSL isn't available".into(),
                detail: "Pierside was set to use Docker in a WSL distro, but wsl.exe wasn't found.".into(),
                hint: Some("Choose another engine.".into()),
                installed: None, retry: false, undo: false,
            }),
            None => Err(backend::Problem {
                title: "The docker CLI wasn't found".into(),
                detail: "Pierside looked for docker.exe on the PATH and where Rancher Desktop and Docker Desktop install it.".into(),
                hint: Some(
                    if wsl::exe().is_some() && own_engine::rootfs().is_some() {
                        "Use Pierside's own engine (Choose another engine: it needs only WSL2), or install Rancher Desktop (with the dockerd (moby) engine) or Docker Desktop, then try again."
                    } else if wsl::exe().is_some() {
                        "Install Rancher Desktop (with the dockerd (moby) engine) or Docker Desktop, or use Docker Engine in a WSL distro (Choose another engine), then try again."
                    } else {
                        "Install Rancher Desktop (with the dockerd (moby) engine) or Docker Desktop, then try again."
                    }
                    .into(),
                ),
                installed: None, retry: false, undo: false,
            }),
            // Pierside's own: installed, updated and started here; then like any WSL engine.
            Some(dk) if own_engine::is_own_cli(dk) => own_engine::ensure(
                &|s| {
                    // The header names the engine before its own steps (backend::ensure names it again).
                    if shell.history.lock().unwrap().is_empty() {
                        report(backend::Event::Engine(backend::Engine { label: "Pierside's engine".into(), sub: None }));
                    }
                    report(backend::Event::Step(s))
                },
                &cancelled,
                &|| shell.keep_distro(Some(own_engine::DISTRO)),
            )
            .inspect(|()| {
                if ending(&app) {
                    let _ = own_engine::stop(); // it may have come up after `quit` had stopped it
                }
            })
            .and_then(|()| backend::ensure(dk, &shell.image, shell.use_installed.swap(false, Ordering::SeqCst), &report, &cancelled)),
            Some(dk) => match wsl::check_docker(dk) {
                Err(e) => Err(backend::Problem {
                    title: format!("Docker Engine wasn't found in the WSL distro \"{}\"", dk.wsl_distro().unwrap_or_default()),
                    detail: e,
                    hint: Some("Install Docker Engine in the distro (docs.docker.com/engine/install), or choose another engine.".into()),
                    installed: None, retry: false, undo: false,
                }),
                Ok(()) => backend::ensure(dk, &shell.image, shell.use_installed.swap(false, Ordering::SeqCst), &report, &cancelled),
            },
        };
        timing("backend answers");
        // The list of engines is open on the start screen: wait for the choice (cancel, a new start
        // follows) or for Cancel there (hold released, this start goes on).
        if result.is_ok() {
            while shell.hold.load(Ordering::SeqCst) && !cancelled() {
                std::thread::sleep(std::time::Duration::from_millis(100));
            }
        }
        let opened = result.and_then(|b| {
            shell.port.store(b.port, Ordering::SeqCst);
            backend::ticket(&b)
                .map_err(|e| backend::Problem { title: "Pierside's backend didn't open a session".into(), detail: e, hint: None, installed: None, retry: false, undo: false })
                .map(|url| (b, url))
        });
        // Exec into the backend, checked once the window has opened (see below).
        let mut check_exec = None;
        match opened {
            // Another engine was chosen while the list held this start.
            Ok(_) if cancelled() => {}
            Ok((b, url)) => {
                if let Some(dir) = &config {
                    settings::mark_started(dir);
                }
                if cli.as_ref().is_some_and(own_engine::is_own_cli) {
                    own_engine::trial_passed();
                }
                let set_up_terminal = cli.as_ref().is_some_and(own_engine::is_own_cli) && cli_context::enabled();
                // Before Ready: who waits for both must not see an earlier start's.
                *shell.terminal.lock().unwrap() = if set_up_terminal { control::Setup::Running } else { control::Setup::Unknown };
                shell.report(&app, Status::Ready);
                if let (Some(w), Ok(url)) = (app.get_webview_window("main"), url.parse::<Url>()) {
                    timing("navigate");
                    shell.proven.store(true, Ordering::SeqCst);
                    *shell.backend.lock().unwrap() = Some(b.clone());
                    let _ = w.navigate(url);
                }
                if !b.exec_seen {
                    check_exec = cli.clone();
                }
                // On the own engine: the docker CLI for terminals (when the user has none) and the
                // `pierside` context, in the background.
                if set_up_terminal {
                    let app = app.clone();
                    std::thread::spawn(move || {
                        let downloaded = cli_download::ensure(docker::find_own().is_none());
                        let done = match (docker::find(), downloaded) {
                            (Some(dk), _) => ensure_context(&app, &dk).inspect_err(|e| eprintln!("docker context {}: {e}", cli_context::NAME)),
                            (None, Err(e)) => Err(e),
                            (None, Ok(_)) => Err("there is no docker command on this computer".into()),
                        };
                        *app.state::<Shell>().terminal.lock().unwrap() = match done {
                            Ok(()) => control::Setup::Done,
                            Err(e) => control::Setup::Failed(e),
                        };
                    });
                }
            }
            // Cancelled: whoever cancelled starts again.
            Err(_) if cancelled() => {}
            Err(mut p) => {
                p.undo = cli.as_ref().is_some_and(own_engine::is_own_cli) && own_engine::on_trial();
                shell.report(&app, Status::Failed(p));
                if offer_list {
                    shell.report(&app, Status::Choose);
                }
            }
        }
        shell.starting.store(false, Ordering::SeqCst);
        // The start reads the token without exec, but the AI access bridge is a `docker exec`: after a
        // WSL distro boot exec can fail until the backend is restarted (backend::exec_broken). Checked
        // here, after `starting` is released, so the reconnect that follows a restart isn't refused.
        if let Some(dk) = check_exec {
            let exec = backend::exec_works(&dk);
            match backend::after_exec(exec.is_ok(), &shell.exec_restarted) {
                backend::AfterExec::Fine => {}
                backend::AfterExec::Restart => {
                    backend::restart(&dk);
                    reconnect_now(&app);
                }
                backend::AfterExec::Tell => notices::tell(
                    &app,
                    "warning",
                    format!(
                        "AI access won't work: Docker can't run commands in Pierside's backend, also after restarting it. Everything else works. Restarting the Docker engine may help. Docker said: {}",
                        exec.err().map(|o| o.problem()).unwrap_or_default()
                    ),
                ),
            }
        }
    });
}

/// PIERSIDE_TIMING=1 (development): when each stage of the start was reached, from the app's start.
fn timing(what: &str) {
    if std::env::var_os("PIERSIDE_TIMING").is_some() {
        eprintln!("{:>6} ms  app: {what}", app_started().elapsed().as_millis());
    }
}

fn app_started() -> &'static std::time::Instant {
    static STARTED: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();
    STARTED.get_or_init(std::time::Instant::now)
}

// ---- commands of the start screen ----

#[tauri::command]
fn start(app: AppHandle) {
    launch(app);
}

#[tauri::command]
fn status(shell: State<'_, Shell>) -> Vec<Status> {
    shell.history.lock().unwrap().clone()
}

/// "Start Rancher Desktop" / "Start Docker Desktop" while waiting for the engine: only an id that
/// engines::starters offers, never a path from the page. The wait goes on and notices the engine.
#[tauri::command]
async fn start_engine(app: AppHandle, id: String) -> Result<(), String> {
    let docker = app.state::<Shell>().cli();
    tauri::async_runtime::spawn_blocking(move || engines::start(docker.as_ref(), &id)).await.map_err(|e| e.to_string())?
}

/// "Continue with the installed version": the new backend image couldn't be downloaded, so start
/// the container that is there with its own image. The next start tries the new one again.
#[tauri::command]
fn start_installed(app: AppHandle, shell: State<'_, Shell>) {
    shell.use_installed.store(true, Ordering::SeqCst);
    launch(app);
}

/// The docker contexts and WSL distros to choose from (the start screen's list), sent in parts over
/// `on_part` as each is known, then a check of each context, then `Done`.
#[tauri::command]
async fn contexts(app: AppHandle, on_part: Channel<settings::ContextsPart>) -> Result<(), String> {
    let docker = app.state::<Shell>().docker();
    let first_start = !app.state::<Shell>().picked.load(Ordering::SeqCst)
        && app.path().app_config_dir().is_ok_and(|d| settings::first_start(&d));
    tauri::async_runtime::spawn_blocking(move || {
        settings::contexts(docker.as_deref(), first_start, &|p| {
            let _ = on_part.send(p);
        })
    })
    .await
    .map_err(|e| e.to_string())
}

/// The start screen's list of engines is open (true) or closed (false): while it is open, a start
/// that reaches the backend waits for the choice instead of leaving the start screen.
#[tauri::command]
fn choosing(shell: State<'_, Shell>, on: bool) {
    shell.hold.store(on, Ordering::SeqCst);
}

/// The backend container's last log lines (the start screen's "Show backend logs").
#[tauri::command]
async fn backend_logs(app: AppHandle) -> Result<String, String> {
    let cli = app.state::<Shell>().cli().ok_or("The docker CLI wasn't found")?;
    tauri::async_runtime::spawn_blocking(move || backend::logs(&cli)).await.map_err(|e| e.to_string())
}

/// Use this context from now on (None: the CLI's own), and start again on it. Only the app's
/// choice: the CLI's current context (`docker context use`) stays as it is.
#[tauri::command]
fn use_context(app: AppHandle, name: Option<String>) -> Result<(), String> {
    if let Some(n) = &name {
        if !settings::valid_name(n) {
            return Err(format!("\"{n}\" isn't a docker context name"));
        }
    }
    choose(app, docker::Choice::Context(name))
}

/// Use the docker inside this WSL distro from now on (only a WSL2 distro that is there).
#[tauri::command]
async fn use_wsl(app: AppHandle, distro: String) -> Result<(), String> {
    if !wsl::valid_distro(&distro) {
        return Err(format!("\"{distro}\" isn't a WSL distro name"));
    }
    let list = tauri::async_runtime::spawn_blocking(wsl::distros).await.map_err(|e| e.to_string())??;
    let found = list
        .into_iter()
        .find(|d| d.name.eq_ignore_ascii_case(&distro))
        .ok_or(format!("There is no WSL2 distro \"{distro}\""))?;
    choose(app, docker::Choice::Wsl(found.name))
}

/// Use Pierside's own engine from now on: the start installs it first when it isn't there (the
/// start screen said how much it downloads before this was pressed).
#[tauri::command]
fn use_own_engine(app: AppHandle) -> Result<(), String> {
    if !cfg!(windows) {
        return Err("Pierside's own engine is for Windows".into());
    }
    choose(app, docker::Choice::Wsl(own_engine::DISTRO.into()))
}

/// Install WSL (Microsoft's `wsl --install --no-distribution`; Windows asks for permission). true:
/// Windows has to restart before WSL works, which the start screen says; Pierside never restarts it.
/// It was asked for Pierside's engine, so that becomes the choice: the next start (after the
/// restart) sets the engine up without asking again.
#[tauri::command]
async fn install_wsl(app: AppHandle) -> Result<bool, String> {
    let restart = tauri::async_runtime::spawn_blocking(own_engine::install_wsl).await.map_err(|e| e.to_string())??;
    save_choice(&app, docker::Choice::Wsl(own_engine::DISTRO.into()))?;
    Ok(restart)
}

/// Remember the engine to use (settings.json) and use it from the next start on.
fn save_choice(app: &AppHandle, c: docker::Choice) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    settings::change(&dir, |s| s.set(&c))?;
    docker::choose(c, app.state::<Shell>().starting.load(Ordering::SeqCst));
    app.state::<Shell>().picked.store(true, Ordering::SeqCst);
    Ok(())
}

fn choose(app: AppHandle, c: docker::Choice) -> Result<(), String> {
    save_choice(&app, c)?;
    app.state::<Shell>().hold.store(false, Ordering::SeqCst);
    restart(app);
    Ok(())
}

/// End a wait for the engine, if one is going on, and start again once that attempt has stopped.
fn restart(app: AppHandle) {
    app.state::<Shell>().cancel.store(true, Ordering::SeqCst);
    std::thread::spawn(move || {
        while app.state::<Shell>().starting.load(Ordering::SeqCst) {
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        launch(app);
    });
}

// ---- commands of the UI (ui/src/host/tauri.ts) ----

/// About → engine → Change: back to the start screen, with the list of contexts open. Choosing one
/// (or Cancel) starts again from there.
#[tauri::command]
fn choose_context(app: AppHandle, shell: State<'_, Shell>) {
    {
        let mut h = shell.history.lock().unwrap();
        h.clear();
        h.push(Status::Choose);
    }
    if let (Some(w), Some(url)) = (app.get_webview_window("main"), shell.splash.lock().unwrap().clone()) {
        let _ = w.navigate(url);
    }
}

/// How a command meant for the app's engine starts (the AI access bridge, so the assistant reaches
/// the same engine): `docker`, `docker --context <chosen>` (unless DOCKER_HOST wins over it), or
/// `wsl.exe -d <distro> --exec docker`.
#[tauri::command]
fn app_engine() -> Vec<String> {
    engine_prefix(&docker::choice(), docker::docker_host().is_some())
}

fn engine_prefix(choice: &docker::Choice, docker_host: bool) -> Vec<String> {
    let v: Vec<&str> = match choice {
        docker::Choice::Wsl(d) => vec!["wsl.exe", "-d", d, "--exec", "docker"],
        docker::Choice::Context(Some(c)) if !docker_host => vec!["docker", "--context", c],
        docker::Choice::Context(_) => vec!["docker"],
    };
    v.into_iter().map(String::from).collect()
}

/// About → Pierside's engine → Settings → Use from your terminal: the context, the pipe, the CLI.
#[tauri::command]
async fn cli_context_status(app: AppHandle) -> Result<cli_context::Status, String> {
    let dir = app.path().app_config_dir().ok();
    tauri::async_runtime::spawn_blocking(move || {
        let s = dir.as_deref().map(settings::load).unwrap_or_default();
        let st = cli_context::status(s.cli_context_offered);
        // Only while it is there: gone, it says nothing about what the user had chosen (`ensure_context`).
        if let Some(dir) = dir.filter(|_| st.context == "ready" && s.cli_context_current != Some(st.current)) {
            let _ = settings::change(&dir, |s| s.cli_context_current = Some(st.current));
        }
        st
    })
    .await
    .map_err(|e| e.to_string())
}

/// `cli_context::ensure`; when the context was gone although it was the terminal's current one (an installer run
/// by hand uninstalls the version before it, which takes the context away), the one-time prompt comes again.
fn ensure_context(app: &AppHandle, dk: &std::path::Path) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    let s = settings::load(&dir);
    let again = cli_context::found(dk) == Ok(cli_context::Found::Missing)
        && cli_context::offer_again(s.cli_context_offered, s.cli_context_current, cli_context::current_name().as_deref());
    cli_context::ensure(dk)?;
    let current = cli_context::is_current();
    settings::change(&dir, |s| {
        s.cli_context_current = Some(current);
        if again {
            s.cli_context_offered = false;
        }
    })
}

/// The switch: on makes the context (and serves the pipe while the app runs on the own engine),
/// off stops the pipe and removes the context (only ours).
#[tauri::command]
async fn cli_context_set(app: AppHandle, enabled: bool) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    settings::change(&dir, |s| {
        s.cli_context = enabled;
        if !enabled {
            s.cli_context_current = Some(false); // the user took it away
        }
    })?;
    cli_context::set_enabled(enabled);
    let own = own_engine::is_own(&docker::choice());
    if enabled && own {
        cli_pipe::serve();
    } else {
        cli_pipe::stop();
    }
    tauri::async_runtime::spawn_blocking(move || {
        if enabled {
            let _ = cli_download::ensure(own && docker::find_own().is_none());
            let dk = docker::find().ok_or("There is no docker CLI to make the context with yet.")?;
            cli_context::ensure(&dk)?;
            *app.state::<Shell>().terminal.lock().unwrap() = control::Setup::Done;
            Ok(())
        } else {
            docker::find().map(|dk| cli_context::remove(&dk)).unwrap_or(Ok(()))
        }
    })
    .await
    .map_err(|e| e.to_string())?
}

/// "Make it your terminal's default" / the one-time prompt's Switch now: `docker context use pierside`.
#[tauri::command]
async fn cli_context_use(app: AppHandle) -> Result<(), String> {
    cli_context_answered(app.clone())?;
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    tauri::async_runtime::spawn_blocking(move || {
        let dk = docker::find().ok_or("The docker CLI isn't there yet.")?;
        cli_context::use_ours(&dk)?;
        let _ = settings::change(&dir, |s| s.cli_context_current = Some(true));
        Ok(())
    })
    .await
    .map_err(|e| e.to_string())?
}

/// The one-time prompt was answered (Not now, or Switch now).
#[tauri::command]
fn cli_context_answered(app: AppHandle) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    settings::change(&dir, |s| s.cli_context_offered = true)
}

/// Download (or try again) the docker CLI for terminals.
#[tauri::command]
async fn cli_download(app: AppHandle) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        cli_download::ensure(true)?;
        if let Some(dk) = docker::find() {
            if cli_context::enabled() {
                ensure_context(&app, &dk)?;
                *app.state::<Shell>().terminal.lock().unwrap() = control::Setup::Done;
            }
        }
        Ok(())
    })
    .await
    .map_err(|e| e.to_string())?
}

/// About → Pierside's engine: installed, running, version, disk, network rules.
#[tauri::command]
async fn own_engine_status() -> Result<own_engine::Status, String> {
    tauri::async_runtime::spawn_blocking(own_engine::status).await.map_err(|e| e.to_string())
}

/// About → Remove Pierside's engine (the UI asked first): deletes it with all its containers, images
/// and volumes. When the app uses it, the UI runs on it: the window goes back to the start screen,
/// which shows the removal and then the list of engines.
#[tauri::command]
async fn own_engine_remove(app: AppHandle) -> Result<(), String> {
    if !own_engine::is_own(&docker::choice()) {
        return tauri::async_runtime::spawn_blocking(own_engine::remove).await.map_err(|e| e.to_string())?;
    }
    let shell = app.state::<Shell>();
    {
        let mut h = shell.history.lock().unwrap();
        h.clear();
        h.push(Status::Step(backend::Step::new("Removing Pierside's engine")));
    }
    shell.port.store(0, Ordering::SeqCst);
    if let (Some(w), Some(url)) = (app.get_webview_window("main"), shell.splash.lock().unwrap().clone()) {
        let _ = w.navigate(url);
    }
    let app2 = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let shell = app2.state::<Shell>();
        shell.keep_distro(None); // stops it cleanly
        let done = own_engine::remove().and_then(|()| {
            let dir = app2.path().app_config_dir().map_err(|e| e.to_string())?;
            settings::change(&dir, |s| s.set(&docker::Choice::Context(None)))?;
            docker::set_choice(docker::Choice::Context(None));
            Ok(())
        });
        shell.history.lock().unwrap().clear();
        shell.report(
            &app2,
            match done {
                Ok(()) => Status::Choose,
                Err(e) => Status::Failed(backend::Problem {
                    title: "Pierside's engine couldn't be removed".into(),
                    detail: e,
                    hint: Some("Try again from About, or remove it in a terminal: wsl --unregister pierside-engine".into()),
                    installed: None, retry: false, undo: false,
                }),
            },
        );
    })
    .await
    .map_err(|e| e.to_string())
}

/// About → Pierside's engine → Settings: daemon.json, the address pool, the disk, WSL's limits.
#[tauri::command]
async fn own_engine_settings() -> Result<own_engine::Settings, String> {
    tauri::async_runtime::spawn_blocking(own_engine::settings).await.map_err(|e| e.to_string())?
}

/// Saves the engine's daemon.json (checked by Pierside, then by dockerd) and, with `pool`, a new
/// address pool (checked first: no route overlaps it, the engine has no networks of its own).
/// "saved": the app uses another engine, they apply at the engine's next start. "restarting": the app
/// runs on it, so the window goes to the start screen while dockerd restarts (the settings go back
/// when it doesn't start), then on as at any start; the outcome comes from own_engine_take_result.
#[tauri::command]
async fn own_engine_settings_apply(app: AppHandle, daemon: String, pool: Option<String>) -> Result<String, String> {
    if app.state::<Shell>().starting.load(Ordering::SeqCst) {
        return Err("Pierside is starting; try again in a moment.".into());
    }
    let checked = pool.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(p) = &checked {
            own_engine::check_pool_change(p)?;
        }
        own_engine::save_settings(&daemon)
    })
    .await
    .map_err(|e| e.to_string())??;
    if !own_engine::is_own(&docker::choice()) {
        return Ok("saved".into());
    }
    engine_job(&app, "Restarting Pierside's engine with the new settings", move |app, report| own_engine::restart_with(pool.as_deref(), report, &|| ending(app)))?;
    Ok("restarting".into())
}

/// The start screen, after a start that failed with settings not tried out yet: the ones before go back in.
#[tauri::command]
fn own_engine_settings_undo(app: AppHandle) -> Result<(), String> {
    engine_job(&app, "Putting the earlier settings back", |app, report| own_engine::undo_settings(report, &|| ending(app)))
}

/// Compacts the engine's disk (ext4.vhdx): free space trimmed, the distro stopped (`shutdown_wsl`:
/// all of WSL, only when the user asked after an "in use"), diskpart elevated (Windows asks), then
/// started again. When the app runs on it this goes through the start screen and returns None (the
/// outcome comes from own_engine_take_result); else the outcome.
#[tauri::command]
async fn own_engine_compact(app: AppHandle, shutdown_wsl: bool) -> Result<Option<own_engine::Outcome>, String> {
    if !cfg!(windows) {
        return Err("Pierside's engine is for Windows".into());
    }
    let own = own_engine::is_own(&docker::choice());
    let job = move |app: &AppHandle, report: &dyn Fn(&str)| -> own_engine::Outcome {
        use own_engine::{CompactError, Outcome};
        let v = own_engine::vhdx();
        let size = || std::fs::metadata(&v).map(|m| m.len()).unwrap_or(0);
        let before = size();
        report("Freeing unused space in Pierside's engine");
        own_engine::trim();
        report("Stopping Pierside's engine");
        if own {
            app.state::<Shell>().keep_distro(None); // stops dockerd cleanly
        }
        if let Err(e) = own_engine::stop() {
            return Outcome::CompactFailed { error: e };
        }
        if let Err(e) = own_engine::terminate(shutdown_wsl) {
            return Outcome::CompactFailed { error: e };
        }
        if !own_engine::wait_released(&v, std::time::Duration::from_secs(20)) {
            return Outcome::CompactInUse;
        }
        report("Compacting the engine's disk (Windows asks for permission)");
        match own_engine::compact_disk(&v) {
            Ok(()) => Outcome::Compacted { before, after: size() },
            Err(CompactError::Refused) => Outcome::CompactRefused,
            Err(CompactError::Failed(e)) => Outcome::CompactFailed { error: e },
        }
    };
    if own {
        engine_job(&app, "Preparing to compact Pierside's engine", move |app, report| Some(job(app, report)))?;
        return Ok(None);
    }
    tauri::async_runtime::spawn_blocking(move || job(&app, &|_| {})).await.map(Some).map_err(|e| e.to_string())
}

/// The outcome of the last settings change or compaction that went through the start screen, once.
#[tauri::command]
fn own_engine_take_result() -> Option<own_engine::Outcome> {
    own_engine::take_result()
}

/// Opens .wslconfig in Notepad (Pierside never writes it: its limits apply to every WSL distro).
#[tauri::command]
fn own_engine_open_wslconfig(app: AppHandle) -> Result<(), String> {
    let p = wslconfig::path().ok_or("The user profile folder is unknown")?;
    if !p.is_file() {
        return Err(format!("There is no {} yet: WSL uses its defaults.", p.display()));
    }
    app.opener().open_path(p.to_string_lossy(), Some("notepad")).map_err(|e| e.to_string())
}

/// The app is quitting, or Windows ends the session: the own engine is stopped, and must not come up again.
fn ending(app: &AppHandle) -> bool {
    app.state::<Shell>().quitting.load(Ordering::SeqCst) || docker::session_ending()
}

/// Sends the window to the start screen with `first` as its step and runs `job` there (no other start
/// meanwhile), keeps its outcome for the UI (own_engine_take_result; None: the app is ending), then starts as usual.
fn engine_job(
    app: &AppHandle,
    first: &str,
    job: impl FnOnce(&AppHandle, &dyn Fn(&str)) -> Option<own_engine::Outcome> + Send + 'static,
) -> Result<(), String> {
    let shell = app.state::<Shell>();
    if shell.starting.swap(true, Ordering::SeqCst) {
        return Err("Pierside is starting; try again in a moment.".into());
    }
    {
        let mut h = shell.history.lock().unwrap();
        h.clear();
        h.push(Status::Step(backend::Step::new(first)));
    }
    shell.port.store(0, Ordering::SeqCst);
    if let (Some(w), Some(url)) = (app.get_webview_window("main"), shell.splash.lock().unwrap().clone()) {
        let _ = w.navigate(url);
    }
    let app2 = app.clone();
    std::thread::spawn(move || {
        let shell = app2.state::<Shell>();
        let report = |t: &str| {
            let hint = "The engine's containers get the time they ask for to stop, up to 5 minutes.";
            shell.report(&app2, Status::Step(backend::Step::new(t).slow(40, hint, false)))
        };
        if let Some(outcome) = job(&app2, &report) {
            own_engine::record(&outcome);
        }
        shell.starting.store(false, Ordering::SeqCst);
        launch(app2.clone());
    });
    Ok(())
}

/// The session ended (the backend restarted, so its token changed): back to the start screen,
/// which finds the backend again and opens a new session.
/// "light" / "dark" -> the window's theme; anything else = the system's.
fn window_theme_of(mode: Option<&str>) -> Option<tauri::Theme> {
    match mode {
        Some("light") => Some(tauri::Theme::Light),
        Some("dark") => Some(tauri::Theme::Dark),
        _ => None,
    }
}

/// The UI's colours (About → Appearance; None = the system's): the window's frame follows them now,
/// and the next start opens the window, and the start screen in it, with them.
#[tauri::command]
fn window_theme(app: AppHandle, mode: Option<String>) {
    let theme = window_theme_of(mode.as_deref());
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.set_theme(theme);
    }
    if let Ok(dir) = app.path().app_config_dir() {
        let mode = theme.map(|t| if t == tauri::Theme::Dark { "dark" } else { "light" }.to_string());
        let _ = settings::change(&dir, |s| s.theme = mode);
    }
}

/// The start screen's colours: the UI's last choice ("light" / "dark"), or None for the system's.
#[tauri::command]
fn saved_theme(app: AppHandle) -> Option<String> {
    app.path().app_config_dir().ok().and_then(|dir| settings::load(&dir).theme)
}

#[tauri::command]
fn reconnect(app: AppHandle) {
    reconnect_now(&app);
}

/// Back to the start screen, then find the backend again (a new session).
fn reconnect_now(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if let (Some(w), Some(url)) = (app.get_webview_window("main"), shell.splash.lock().unwrap().clone()) {
        let _ = w.navigate(url);
    }
    launch(app.clone());
}

/// Off the main thread, like its end: asking a distro for its paths takes up to 20 s.
#[tauri::command]
async fn docker_cli(app: AppHandle, args: Vec<String>, cwd: Option<String>, on_event: Channel<bridge::CliEvent>) -> Result<u32, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let shell = app.state::<Shell>();
        bridge::start(shell.runs.clone(), shell.cli(), args, cwd, on_event)
    })
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn docker_cli_kill(app: AppHandle, id: u32) {
    let _ = tauri::async_runtime::spawn_blocking(move || app.state::<Shell>().runs.kill(id)).await;
}

/// The Claude Code / Devin CLI setup helper (hostbin.rs); off the main thread, it may take a while.
#[tauri::command]
async fn run_host_binary(name: String, args: Vec<String>) -> Result<hostbin::Ran, String> {
    tauri::async_runtime::spawn_blocking(move || hostbin::run(&name, &args)).await.map_err(|e| e.to_string())?
}

/// Whether the system can show a desktop notification. Linux: a notification service on the session
/// bus (every desktop has one; WSLg doesn't). Elsewhere there always is one.
#[tauri::command]
async fn notifications_available() -> Result<(), String> {
    #[cfg(target_os = "linux")]
    {
        tauri::async_runtime::spawn_blocking(|| notify_rust::get_server_information().map(|_| ()).map_err(|e| e.to_string()))
            .await
            .map_err(|e| e.to_string())?
    }
    #[cfg(not(target_os = "linux"))]
    {
        Ok(())
    }
}

#[derive(Serialize)]
struct LicenseFile {
    name: String,
    text: String,
}

/// The licence texts bundled with the app (bundle.resources: licenses/), for About → Open-source
/// licenses. Only the files in that folder, by name.
#[tauri::command]
async fn app_licenses(app: AppHandle) -> Result<Vec<LicenseFile>, String> {
    let dir = app.path().resource_dir().map_err(|e| e.to_string())?.join("licenses");
    let mut out = Vec::new();
    for entry in std::fs::read_dir(&dir).map_err(|e| format!("{}: {e}", dir.display()))? {
        let path = entry.map_err(|e| e.to_string())?.path();
        if !path.is_file() {
            continue;
        }
        let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let bytes = std::fs::read(&path).map_err(|e| format!("{name}: {e}"))?;
        out.push(LicenseFile { name, text: String::from_utf8_lossy(&bytes).into_owned() });
    }
    out.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(out)
}

#[tauri::command]
async fn update_check(app: AppHandle) -> Result<Option<update::Available>, String> {
    update::check(app).await
}

#[tauri::command]
async fn update_install(app: AppHandle) -> Result<(), String> {
    update::install(app).await
}

/// What the app itself has to tell the user, once (notices.rs).
#[tauri::command]
fn app_notices() -> Vec<notices::Notice> {
    notices::take()
}

/// The page's edits that aren't saved and its running uploads, whenever they change: quitting asks about them.
/// Not async, so that the calls stay in the page's order.
#[tauri::command]
fn unsaved_work(app: AppHandle, edits: Vec<String>, uploads: Vec<String>) {
    *app.state::<Shell>().unsaved.lock().unwrap() = unsaved::Unsaved::new(&edits, &uploads);
}

/// Why the update Pierside was closed for wasn't installed (update::refused), once.
#[tauri::command]
fn update_take_error() -> Option<String> {
    update::take_error()
}

/// About → "Start Pierside when you sign in" and "Start minimized".
#[tauri::command]
async fn autostart_get(app: AppHandle) -> Result<autostart::State, String> {
    tauri::async_runtime::spawn_blocking(move || autostart::get(&app)).await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn autostart_set(app: AppHandle, enabled: bool, minimized: bool) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || autostart::set(&app, &autostart::State { enabled, minimized })).await.map_err(|e| e.to_string())?
}

/// About → "When I close the window".
#[derive(Serialize)]
struct CloseBehavior {
    /// None: not asked yet.
    choice: Option<tray::OnClose>,
}

/// None where closing always quits (no tray there, tray.rs).
#[tauri::command]
fn close_behavior_get(app: AppHandle) -> Result<Option<CloseBehavior>, String> {
    if !tray::SUPPORTED {
        return Ok(None);
    }
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    Ok(Some(CloseBehavior { choice: settings::load(&dir).on_close }))
}

#[tauri::command]
async fn close_behavior_set(app: AppHandle, choice: tray::OnClose) -> Result<(), String> {
    save_on_close(&app, choice)
}

/// The icon first: without one, closing must not hide the window.
fn save_on_close(app: &AppHandle, choice: tray::OnClose) -> Result<(), String> {
    if !tray::SUPPORTED {
        return Err("Pierside has no tray icon on this system".into());
    }
    tray::apply(app, choice == tray::OnClose::Tray)?;
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    settings::change(&dir, |s| s.on_close = Some(choice))
}

/// The window's close button, Alt+F4, the taskbar's Close window (Windows; the close itself was stopped).
fn close_requested(app: &AppHandle) {
    let s = app.path().app_config_dir().map(|d| settings::load(&d)).unwrap_or_default();
    let on_splash = app.get_webview_window("main").and_then(|w| w.url().ok()).is_none_or(|u| is_splash(&u));
    match tray::on_close(s.on_close, s.started_once == Some(true), on_splash) {
        tray::Close::Hide => tray::hide(app),
        tray::Close::Quit => quit_asking(app),
        tray::Close::Ask => ask_on_close(app),
    }
}

/// Quits, after a question when the page has something that would be lost (the window's close, the tray's
/// Quit). `pierside stop`, an update and Windows ending the session use `quit` itself: nobody can answer there,
/// or the page has asked already.
pub(crate) fn quit_asking(app: &AppHandle) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind, MessageDialogResult};
    const QUIT: &str = "Quit anyway";
    let shell = app.state::<Shell>();
    let losing = shell.unsaved.lock().unwrap().losing();
    let Some(losing) = losing.filter(|_| !shell.quitting.load(Ordering::SeqCst)) else {
        quit(app);
        return;
    };
    tray::show(app); // from the tray: the window has what is asked about
    if shell.asking.swap(true, Ordering::SeqCst) {
        return;
    }
    let mut dialog = app
        .dialog()
        .message(format!("{losing}\n\nQuitting Pierside now loses this."))
        .title("Quit and lose this?")
        .kind(MessageDialogKind::Warning)
        .buttons(MessageDialogButtons::OkCancelCustom(QUIT.into(), "Cancel".into()));
    if let Some(w) = app.get_webview_window("main") {
        dialog = dialog.parent(&w);
    }
    let app = app.clone();
    dialog.show_with_result(move |r| {
        app.state::<Shell>().asking.store(false, Ordering::SeqCst);
        if matches!(&r, MessageDialogResult::Ok) || matches!(&r, MessageDialogResult::Custom(b) if b == QUIT) {
            quit(&app);
        }
    });
}

/// The first close: keep running in the tray, or quit. Cancel keeps the window and asks again next time.
fn ask_on_close(app: &AppHandle) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogResult};
    const KEEP: &str = "Keep running";
    const QUIT: &str = "Quit";
    if app.state::<Shell>().asking.swap(true, Ordering::SeqCst) {
        return;
    }
    let effect = match docker::choice() {
        c if own_engine::is_own(&c) => "Quitting stops Pierside's engine and every container on it.".to_string(),
        docker::Choice::Wsl(d) => {
            format!("After quitting, WSL stops the distro \"{d}\" and its containers, unless something else is using it.")
        }
        docker::Choice::Context(_) => "Your containers keep running either way.".to_string(),
    };
    let losing = app.state::<Shell>().unsaved.lock().unwrap().losing();
    let losing = losing.map(|l| format!("{l}\n\nQuitting loses this; keeping Pierside running doesn't.\n\n")).unwrap_or_default();
    let mut dialog = app
        .dialog()
        .message(format!(
            "{losing}{effect}\n\nPierside can keep running in the tray, next to the clock, and go on sending the desktop notifications you switched on.\n\nYou can change this later in About."
        ))
        .title("Keep Pierside running?")
        .buttons(MessageDialogButtons::YesNoCancelCustom(KEEP.into(), QUIT.into(), "Cancel".into()));
    if let Some(w) = app.get_webview_window("main") {
        dialog = dialog.parent(&w);
    }
    let app = app.clone();
    dialog.show_with_result(move |r| {
        app.state::<Shell>().asking.store(false, Ordering::SeqCst);
        let choice = match r {
            MessageDialogResult::Custom(b) if b == KEEP => tray::OnClose::Tray,
            MessageDialogResult::Yes => tray::OnClose::Tray,
            MessageDialogResult::Custom(b) if b == QUIT => tray::OnClose::Quit,
            MessageDialogResult::No => tray::OnClose::Quit,
            _ => return,
        };
        if let Err(e) = save_on_close(&app, choice) {
            eprintln!("closing the window: {e}");
        }
        match choice {
            tray::OnClose::Tray => tray::hide(&app), // into the taskbar if there is no icon
            tray::OnClose::Quit => quit(&app),
        }
    });
}

/// The window in front; while the app is ending, it comes back once that is done.
pub(crate) fn bring_up(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if shell.quitting.load(Ordering::SeqCst) {
        shell.reopen.store(true, Ordering::SeqCst);
    } else {
        tray::show(app);
    }
}

/// Ends the app. The window goes at once; Pierside's own engine may take a while to stop its
/// containers, so that happens off the main thread, with the tray icon (if any) saying so.
pub(crate) fn quit(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if shell.quitting.swap(true, Ordering::SeqCst) {
        return;
    }
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.hide();
    }
    tray::stopping(app);
    let app = app.clone();
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        // A start under way sees `quitting` and ends; its engine is then stopped below.
        for _ in 0..100 {
            if !shell.starting.load(Ordering::SeqCst) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        stop_all(&app);
        // What was starting the own engine then stops what came up after that. Ending before it has would
        // take the distro away from the engine's containers.
        let since = std::time::Instant::now();
        while own_engine::is_own(&docker::choice()) && shell.starting.load(Ordering::SeqCst) && !docker::session_ending() && since.elapsed() < own_engine::STOP_WAIT {
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        if shell.reopen.load(Ordering::SeqCst) {
            std::env::set_var(autostart::REOPENED, "1");
            app.request_restart();
        } else {
            app.exit(0);
        }
    });
}

/// What ends with the app: docker commands started from the UI, and the WSL distro it holds
/// (Pierside's own engine is stopped cleanly). The backend container elsewhere keeps running.
pub(crate) fn stop_all<R: tauri::Runtime>(app: &AppHandle<R>) {
    let shell = app.state::<Shell>();
    shell.quitting.store(true, Ordering::SeqCst);
    shell.runs.kill_all();
    shell.keep_distro(None);
}

/// PIERSIDE_PROBE=1 (development): once the UI has loaded, call what the page is granted and post the
/// answers to the backend's /diag (read it with the token, dev/README.md). Checks the IPC on a new
/// platform or webview without clicking through the UI.
const PROBE: &str = r#"
(async () => {
  const t = window.__TAURI__;
  const out = { kind: 'probe', tauri: !!t };
  if (t) {
    const call = (cmd, args) => t.core.invoke(cmd, args).then((v) => JSON.stringify(v), (e) => 'ERR ' + e);
    out.updateCheck = await call('update_check');
    out.notification = await call('plugin:notification|is_permission_granted');
    out.notificationsAvailable = await call('notifications_available');
    out.notAllowed = await call('plugin:dialog|message', { message: 'x' });
    out.docker = await new Promise((resolve) => {
      const ch = new t.core.Channel();
      const lines = [];
      ch.onmessage = (e) => { if (e.type === 'line') lines.push(e.m); else if (e.type === 'close') resolve({ code: e.code, lines }); };
      t.core.invoke('docker_cli', { args: ['version', '--format', '{{.Client.Version}}'], cwd: null, onEvent: ch }).catch((e) => resolve('ERR ' + e));
    });
    out.setupHelper = await call('run_host_binary', { name: 'pierside-mcp-setup', args: ['find'] });
  }
  await fetch('/diag', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(out) });
})();
"#;

/// Run on every page the window loads (the start screen and the UI): the window is an app, not a
/// browser. No browser menu on right click, except in text fields, editors and on selected text
/// (cut / copy / paste); no Print / Save page (Ctrl+P, Ctrl+S) unless the page used the key itself;
/// Back / Forward (Alt+arrows, the browser keys, the mouse's side buttons) only between the UI's own
/// pages (hash routes), never onto the start screen. `navigation.entries()` lists only the run of
/// same-origin entries around the current one, and the start screen is another origin, so its ends
/// are the UI's ends. Without the Navigation API (WebKitGTK), and on the start screen, never.
const WINDOW_SCRIPT: &str = r#"
(() => {
  const editable = (t) => {
    const el = t instanceof Element ? t : t && t.parentElement;
    if (!el) return false;
    const field = el.closest('input, textarea');
    if (field) return !field.disabled && !field.readOnly;
    return !!el.isContentEditable;
  };
  const selected = () => {
    const s = window.getSelection();
    return !!s && !s.isCollapsed && s.toString().length > 0;
  };
  window.addEventListener('contextmenu', (e) => {
    if (e.defaultPrevented || editable(e.target) || selected()) return;
    e.preventDefault();
  });
  const inUi = () => location.host !== 'tauri.localhost' && location.protocol !== 'tauri:';
  // May the window go one step back (-1) or forward (+1)?
  const mayGo = (step) => {
    const nav = window.navigation;
    if (!inUi() || !nav || !nav.currentEntry) return false;
    const i = nav.currentEntry.index;
    return step < 0 ? i > 0 : i >= 0 && i < nav.entries().length - 1;
  };
  window.addEventListener('keydown', (e) => {
    if (e.defaultPrevented) return;
    const k = (e.key || '').toLowerCase();
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (k === 'p' || k === 's')) {
      e.preventDefault();
      return;
    }
    let step = 0;
    if (e.altKey && !e.ctrlKey && !e.shiftKey && !e.metaKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) step = e.key === 'ArrowLeft' ? -1 : 1;
    else if (e.key === 'BrowserBack' || e.key === 'BrowserForward') step = e.key === 'BrowserBack' ? -1 : 1;
    if (step && !mayGo(step)) e.preventDefault();
  });
  const sideButton = (e) => {
    if ((e.button === 3 || e.button === 4) && !mayGo(e.button === 3 ? -1 : 1)) e.preventDefault();
  };
  window.addEventListener('mousedown', sideButton, true);
  window.addEventListener('mouseup', sideButton, true);
})();
"#;

/// Only the start screen and the backend's own address stay in the window.
/// Addresses the window doesn't show go to the browser, or the mail program: only those kinds. Windows
/// would start anything for the others (`file:` a program, a program's own scheme that program).
fn for_outside(url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https" | "mailto")
}

fn open_outside(app: &AppHandle, url: &Url) {
    if for_outside(url) {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

fn allowed_in_window(url: &Url, port: u16) -> bool {
    match url.scheme() {
        "tauri" | "about" | "data" => true,
        "http" | "https" => {
            let host = url.host_str().unwrap_or("");
            // Never `localhost`: the webview tries [::1] first, where another program can listen.
            is_splash(url) || (url.scheme() == "http" && host == "127.0.0.1" && port != 0 && url.port() == Some(port))
        }
        _ => false,
    }
}

/// A development build (`tauri dev`) serves the start screen from the Tauri CLI's own server
/// (`http://127.0.0.1:<port>`, the config has no devUrl) instead of `tauri.localhost`: that address
/// is the start screen too, never in a release build.
static DEV_SPLASH: std::sync::OnceLock<Option<Url>> = std::sync::OnceLock::new();

fn is_dev_splash(url: &Url) -> bool {
    DEV_SPLASH.get().and_then(Option::as_ref).is_some_and(|d| d.origin() == url.origin())
}

/// The start screen's own address, built in (release) or the CLI's server (development).
fn is_splash(url: &Url) -> bool {
    // With a port `tauri.localhost` is any program on this computer.
    url.scheme() == "tauri" || (url.host_str() == Some("tauri.localhost") && url.port().is_none()) || is_dev_splash(url)
}

/// A page of the backend is about to load (a reload, mostly): is it still ours at that port? After the
/// backend stopped, another program could have taken it, and its page would get what ours may do.
fn still_ours(app: &AppHandle, url: &Url) -> bool {
    let shell = app.state::<Shell>();
    if !matches!(url.scheme(), "http" | "https") || is_splash(url) || shell.proven.swap(false, Ordering::SeqCst) {
        return true;
    }
    let b = shell.backend.lock().unwrap().clone();
    match b {
        // Short: this runs on the main thread. An older backend can't prove itself.
        Some(b) => b.still(std::time::Duration::from_secs(2)) == backend::Identity::Ours,
        None => false,
    }
}

/// What the window keeps between starts: size, place, maximized (not visibility or decorations).
fn window_flags() -> tauri_plugin_window_state::StateFlags {
    use tauri_plugin_window_state::StateFlags;
    StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED
}

/// `pierside-app --uninstall-cleanup`, run by the uninstaller (nsis/hooks.nsh) before Tauri starts.
pub fn uninstall_cleanup() {
    cli_download::uninstall_cleanup();
}

/// `pierside-app --install-command`, run by the installer (nsis/hooks.nsh) before Tauri starts.
pub fn install_command() {
    user_path::install_command();
}

pub fn run() {
    app_started(); // PIERSIDE_TIMING counts from here
    let context = tauri::generate_context!();
    let _ = DEV_SPLASH.set(if cfg!(debug_assertions) { context.config().build.dev_url.clone() } else { None });
    // The app's version picks the backend image (0.0.0, a build that isn't a release: :edge).
    let version = context.package_info().version.to_string();
    let shell = Shell {
        backend: Mutex::new(None),
        proven: AtomicBool::new(false),
        keepalive: Mutex::new(None),
        image: backend::image(&version),
        port: Arc::new(AtomicU16::new(0)),
        starting: AtomicBool::new(false),
        cancel: AtomicBool::new(false),
        use_installed: AtomicBool::new(false),
        picked: AtomicBool::new(false),
        hold: AtomicBool::new(false),
        attempt: AtomicU64::new(0),
        told: Mutex::new(None),
        history: Mutex::new(Vec::new()),
        splash: Mutex::new(None),
        runs: Arc::new(bridge::Runs::default()),
        quitting: AtomicBool::new(false),
        reopen: AtomicBool::new(false),
        asking: AtomicBool::new(false),
        unsaved: Mutex::default(),
        exec_restarted: AtomicBool::new(false),
        terminal: Mutex::new(control::Setup::Unknown),
    };
    let app = tauri::Builder::default()
        // First, so a second start ends before it does anything else.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            bring_up(app);
        }))
        .plugin(tauri_plugin_window_state::Builder::new().with_state_flags(window_flags()).skip_initial_state("main").build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(shell)
        .invoke_handler(tauri::generate_handler![
            start,
            status,
            start_engine,
            start_installed,
            contexts,
            choosing,
            backend_logs,
            use_context,
            use_wsl,
            use_own_engine,
            install_wsl,
            own_engine_status,
            own_engine_remove,
            own_engine_settings,
            own_engine_settings_apply,
            own_engine_settings_undo,
            own_engine_compact,
            own_engine_take_result,
            own_engine_open_wslconfig,
            cli_context_status,
            cli_context_set,
            cli_context_use,
            cli_context_answered,
            cli_download,
            choose_context,
            app_engine,
            reconnect,
            docker_cli,
            docker_cli_kill,
            run_host_binary,
            notifications_available,
            app_licenses,
            update_check,
            update_install,
            update_take_error,
            app_notices,
            unsaved_work,
            autostart_get,
            autostart_set,
            close_behavior_get,
            close_behavior_set,
            window_theme,
            saved_theme
        ])
        .setup(|app| {
            let port = app.state::<Shell>().port.clone();
            let nav_app = app.handle().clone();
            let new_app = app.handle().clone();
            let config = app.path().app_config_dir().ok();
            if let Some(told) = config.as_deref().and_then(settings::check) {
                notices::add("warning", told);
            }
            let version = app.package_info().version.to_string();
            // The first start after an update shows the window: it gets the arguments of the start before it, and who
            // has just pressed Update waits for Pierside to come back. (A .deb is updated without Pierside.)
            let updated = config.as_deref().is_some_and(|dir| settings::updated(dir, &version)) && update::by_itself(&version);
            let stored = config.as_deref().map(settings::load).unwrap_or_default();
            let w = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("Pierside")
                // The UI's last choice of colours, so the start screen and the frame match it.
                .theme(window_theme_of(stored.theme.as_deref()))
                .inner_size(1440.0, 900.0)
                .min_inner_size(900.0, 600.0)
                .initialization_script(WINDOW_SCRIPT)
                // Reading the clipboard (the terminals' paste, the editor's) without WebView2 asking for
                // permission once per run. Only our own pages stay in the window (allowed_in_window).
                .enable_clipboard_access()
                .on_navigation(move |url| {
                    if allowed_in_window(url, port.load(Ordering::SeqCst)) {
                        if still_ours(&nav_app, url) {
                            return true;
                        }
                        let app = nav_app.clone();
                        std::thread::spawn(move || reconnect_now(&app)); // finds it again, or says why not
                        return false;
                    }
                    if std::env::var_os("PIERSIDE_TIMING").is_some() {
                        eprintln!("        window: {} goes to the browser", url.origin().ascii_serialization());
                    }
                    open_outside(&nav_app, url);
                    false
                })
                .on_page_load(|w, payload| {
                    // The start screen's own address, for going back to it (reconnect, choose_context).
                    // Taken from its load: right after build() the hidden window is still at about:blank.
                    let url = payload.url();
                    if matches!(payload.event(), tauri::webview::PageLoadEvent::Started) {
                        // What the page before had open is gone.
                        *w.app_handle().state::<Shell>().unsaved.lock().unwrap() = Default::default();
                    }
                    if is_splash(url) {
                        let shell = w.app_handle().state::<Shell>();
                        // Its list of engines is closed in a page that has just loaded (F5 with the list open): a
                        // start that waits for the choice would wait for ever.
                        if matches!(payload.event(), tauri::webview::PageLoadEvent::Started) {
                            shell.hold.store(false, Ordering::SeqCst);
                        }
                        let mut splash = shell.splash.lock().unwrap();
                        if splash.is_none() {
                            *splash = Some(url.clone());
                        }
                    }
                    let probing = std::env::var_os("PIERSIDE_PROBE").is_some();
                    let ui = payload.url().path().starts_with("/app") && !is_splash(payload.url());
                    if probing && ui && matches!(payload.event(), tauri::webview::PageLoadEvent::Finished) {
                        let _ = w.eval(PROBE);
                    }
                })
                .on_new_window(move |url, _features| {
                    open_outside(&new_app, &url);
                    NewWindowResponse::Deny
                })
                .visible(false)
                .build()?;
            menu::only_editing_items(&w);
            sessionend::watch(&w);
            // Hidden until the saved size and place are applied, so it doesn't open at the default and jump.
            let _ = w.restore_state(window_flags());
            let in_tray = tray::SUPPORTED && stored.on_close == Some(tray::OnClose::Tray);
            if in_tray {
                if let Err(e) = tray::apply(app.handle(), true) {
                    eprintln!("{e}");
                }
            }
            if tray::SUPPORTED {
                let closing = app.handle().clone();
                w.on_window_event(move |e| {
                    if let tauri::WindowEvent::CloseRequested { api, .. } = e {
                        api.prevent_close();
                        close_requested(&closing);
                    }
                });
                // A click on a notification (Windows reports it while it is on screen).
                use tauri_plugin_notification::NotificationExt;
                let clicked = app.handle().clone();
                let _ = app.notification().on_action(move |_| bring_up(&clicked));
            } else {
                // Closing quits; only what would be lost is asked about first.
                let closing = app.handle().clone();
                w.on_window_event(move |e| {
                    if let tauri::WindowEvent::CloseRequested { api, .. } = e {
                        if closing.state::<Shell>().unsaved.lock().unwrap().losing().is_some() {
                            api.prevent_close();
                            quit_asking(&closing);
                        }
                    }
                });
            }
            // A start at sign-in stays in the tray or the taskbar (About → Start minimized), and so does
            // `pierside start --minimized`.
            if !updated && ((autostart::at_sign_in() && stored.start_minimized) || autostart::asked_minimized()) {
                if in_tray {
                    tray::hide(app.handle());
                } else {
                    let _ = w.minimize();
                    let _ = w.show();
                }
            } else {
                let _ = w.show();
            }
            sessionend::first_in_line();
            update::read_error();
            docker::set_choice(stored.choice());
            cli_context::set_enabled(stored.cli_context);
            // %LOCALAPPDATA%\<identifier>\engine: Pierside's own engine (its disk, download, record).
            if let Ok(dir) = app.path().app_local_data_dir() {
                own_engine::set_dir(dir.join("engine"));
            }
            std::thread::spawn(move || autostart::refresh(&version));
            // A docker CLI downloaded before: updated when this build carries another version, and
            // kept on PATH.
            cli_download::take_back();
            if cli_download::installed_docker().is_some() {
                std::thread::spawn(|| {
                    let _ = cli_download::ensure(false);
                });
            }
            control::serve(app.handle());
            launch(app.handle().clone());
            Ok(())
        })
        .build(context)
        .expect("error while building Pierside");
    app.run(|app, event| {
        if let RunEvent::Exit = event {
            // On Windows every end of our own goes through `quit` or the updater's stop_all first, so
            // this is Windows ending the session (WM_ENDSESSION; tao exits the process afterwards), or an
            // installer closing only this app the same way: then everything is ended as by a quit.
            let unasked = cfg!(windows) && !app.state::<Shell>().quitting.load(Ordering::SeqCst) && !sessionend::only_this_app();
            if unasked || docker::session_ending() {
                docker::session_ends();
                sessionend::begin(app);
            }
            // Already done after `quit`; nothing is left to stop then.
            stop_all(app);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_web_and_mail_addresses_leave_the_window() {
        let ok = |u: &str| for_outside(&u.parse().unwrap());
        assert!(ok("https://example.com/x") && ok("http://192.168.1.1/") && ok("mailto:a@b.c"));
        for no in ["file:///C:/Windows/System32/calc.exe", "ms-settings:privacy", "vscode://x", "javascript:alert(1)", "about:blank", "data:text/html,x"] {
            assert!(!ok(no), "{no}");
        }
    }

    #[test]
    fn bridge_command_reaches_the_apps_engine() {
        use docker::Choice;
        assert_eq!(engine_prefix(&Choice::Context(None), false), ["docker"]);
        assert_eq!(engine_prefix(&Choice::Context(Some("x".into())), false), ["docker", "--context", "x"]);
        assert_eq!(engine_prefix(&Choice::Context(Some("x".into())), true), ["docker"], "DOCKER_HOST wins");
        assert_eq!(engine_prefix(&Choice::Wsl("Ubuntu".into()), false), ["wsl.exe", "-d", "Ubuntu", "--exec", "docker"]);
    }

    #[test]
    fn navigation_guard() {
        let ok = |u: &str, p| allowed_in_window(&u.parse().unwrap(), p);
        assert!(ok("http://tauri.localhost/index.html", 0));
        assert!(!ok("http://tauri.localhost:32772/", 32772), "another program, not the start screen");
        assert!(ok("http://127.0.0.1:32772/app/#/containers", 32772));
        assert!(!ok("http://localhost:32772/app/", 32772), "[::1] may be another program");
        assert!(!ok("http://127.0.0.1:32773/app/", 32772), "another local port");
        assert!(!ok("http://127.0.0.1:32772/app/", 0), "no backend yet");
        assert!(!ok("https://github.com/Hemi131/Pierside", 32772));
        assert!(!ok("file:///C:/Windows/win.ini", 32772));
        // A development build's start screen (the CLI's server), only that origin.
        let _ = DEV_SPLASH.set(Some("http://127.0.0.1:1430".parse().unwrap()));
        assert!(ok("http://127.0.0.1:1430/index.html", 0));
        assert!(!ok("http://127.0.0.1:1431/", 0), "another local port");
        assert!(!ok("http://localhost.evil.example:32772/", 32772));
    }
}
