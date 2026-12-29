//! The app's side of the `pierside` command (cli/): the pipe `\\.\pipe\pierside_app_<user SID>`, served
//! from the start until the process ends. Only this user (and SYSTEM) may open it, never from another
//! computer; one JSON line in, one out (pierside_cli). The commands do what the window and the tray do
//! (`bring_up`, `reconnect_now`, `quit`), and nothing secret is answered.

// Linux has no command yet: only the tests use this there.
#![cfg_attr(not(windows), allow(dead_code))]

use pierside_cli::{Phase, Problem, Terminal};

use std::time::Duration;

use crate::backend::Identity;
use crate::cli_pipe::PipeState;
use crate::Status;

/// How far the user's terminal is set up for Pierside's own engine (`launch`, in the background).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Setup {
    /// Not started by this run (switched on later in the settings: done there).
    Unknown,
    Running,
    Done,
    Failed(String),
}

/// Where the app is, from what the start reported last (`history`).
pub fn phase(quitting: bool, starting: bool, list_open: bool, last: Option<&Status>) -> Phase {
    if quitting {
        return Phase::Stopping;
    }
    if list_open {
        return Phase::Choose;
    }
    match last {
        Some(Status::Waiting(_)) => Phase::Waiting,
        // Still there from before: a new start has begun.
        _ if starting => Phase::Starting,
        Some(Status::Choose) => Phase::Choose,
        Some(Status::Failed(_)) => Phase::Failed,
        Some(Status::Ready) => Phase::Ready,
        _ => Phase::Starting,
    }
}

/// The docker context `pierside`: only while the app runs on its own engine, with the switch on.
pub fn terminal(own: bool, enabled: bool, pipe: PipeState, setup: Setup) -> Option<Terminal> {
    if !own || !enabled {
        return None;
    }
    Some(match (pipe, setup) {
        (_, Setup::Failed(reason)) | (PipeState::Failed { reason }, _) => Terminal::Failed { reason },
        (PipeState::NotServing, _) | (_, Setup::Running) => Terminal::Pending,
        (PipeState::Serving, _) => Terminal::Ready { context: crate::cli_context::NAME.into() },
    })
}

/// A ready app whose backend no longer answers.
fn lost() -> Problem {
    Problem {
        title: "Pierside's backend doesn't answer".into(),
        detail: "The engine or Pierside's container has stopped.".into(),
        hint: Some("pierside start tries again.".into()),
        retry: false,
    }
}

/// Whether the backend is there. One that is only slow is: `pierside start` reloads the window of one that
/// isn't. A port nobody listens on says so at once, so only a slow one takes both tries (within the
/// command's limit, win::ANSWER).
fn answers(ask: &dyn Fn(Duration) -> Identity) -> bool {
    match ask(Duration::from_secs(2)) {
        Identity::Silent => ask(Duration::from_secs(5)) == Identity::Ours,
        i => i == Identity::Ours,
    }
}

#[cfg(windows)]
pub use imp::serve;
#[cfg(not(windows))]
pub fn serve(_: &tauri::AppHandle) {}

#[cfg(windows)]
mod imp {
    use super::{answers, lost, phase, terminal};
    use crate::{backend, bring_up, cli_context, cli_pipe, docker, own_engine, quit, reconnect_now, Shell, Status};
    use pierside_cli::win::{pipe_name, sddl_owned, user_sid, Descriptor};
    use pierside_cli::{parse_request, Command, Phase, Problem, Reply, MAX_REQUEST};
    use std::ffi::c_void;
    use std::sync::atomic::Ordering;
    use std::sync::Arc;
    use std::time::Duration;
    use tauri::{AppHandle, Manager};
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
    use tokio::net::windows::named_pipe::{NamedPipeServer, ServerOptions};

    /// How long a client has to send its line, and to read the answer.
    const CLIENT: Duration = Duration::from_secs(5);

    type Answer = Arc<dyn Fn(Command) -> Reply + Send + Sync>;

    pub fn serve(app: &AppHandle) {
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            let answer: Answer = Arc::new(move |c| answer(&app, c));
            // It only comes back when the pipe can't be made: the name is taken for a moment, or Windows
            // refuses one. Without the pipe every `pierside` command fails until the app is restarted.
            loop {
                let e = match user_sid() {
                    Ok(sid) => serve_at(&pipe_name(&sid), &sid, answer.clone()).await,
                    Err(e) => e,
                };
                eprintln!("pierside command: {e}");
                tokio::time::sleep(AGAIN).await;
            }
        });
    }

    const AGAIN: Duration = Duration::from_secs(2);

    pub(super) async fn serve_at(name: &str, sid: &str, answer: Answer) -> String {
        accept_loop(name, sid, answer).await.err().unwrap_or_default()
    }

    fn create(name: &str, sd: &Descriptor, first: bool) -> Result<NamedPipeServer, String> {
        use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
        let mut sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.as_ptr(),
            bInheritHandle: 0,
        };
        unsafe {
            ServerOptions::new()
                .first_pipe_instance(first)
                .reject_remote_clients(true)
                .create_with_security_attributes_raw(name, (&mut sa as *mut SECURITY_ATTRIBUTES).cast::<c_void>())
        }
        .map_err(|e| format!("can't create {name}: {e}"))
    }

    pub(super) async fn accept_loop(name: &str, sid: &str, answer: Answer) -> Result<(), String> {
        let sd = Descriptor::new(&sddl_owned(sid))?;
        let mut server = create(name, &sd, true)?;
        loop {
            let connected = server.connect().await;
            // The next one before this one is answered: the name is never free meanwhile.
            let next = create(name, &sd, false)?;
            let client = std::mem::replace(&mut server, next);
            if connected.is_ok() {
                tokio::spawn(one(client, answer.clone()));
            }
        }
    }

    async fn one(pipe: NamedPipeServer, answer: Answer) {
        let (from, mut to) = tokio::io::split(pipe);
        let mut from = BufReader::new(from.take(MAX_REQUEST));
        let mut line = String::new();
        if !matches!(tokio::time::timeout(CLIENT, from.read_line(&mut line)).await, Ok(Ok(n)) if n > 0) {
            return;
        }
        let reply = match parse_request(&line) {
            Ok(c) => match tokio::task::spawn_blocking(move || answer(c)).await {
                Ok(r) => r,
                Err(_) => return,
            },
            Err(e) => Reply::error(e),
        };
        let Ok(mut text) = serde_json::to_string(&reply) else { return };
        text.push('\n');
        let _ = tokio::time::timeout(CLIENT, async {
            to.write_all(text.as_bytes()).await?;
            // Until the client has read it and gone.
            from.read_line(&mut line).await
        })
        .await;
    }

    fn answer(app: &AppHandle, c: Command) -> Reply {
        match c {
            Command::Status => {}
            Command::Show => bring_up(app),
            Command::Start => {
                if status(app).phase == Phase::Failed {
                    reconnect_now(app);
                }
            }
            Command::Stop => quit(app),
        }
        Reply::status(status(app))
    }

    fn status(app: &AppHandle) -> pierside_cli::Status {
        let shell = app.state::<Shell>();
        let history = shell.history.lock().unwrap().clone();
        let mut phase = phase(
            shell.quitting.load(Ordering::SeqCst),
            shell.starting.load(Ordering::SeqCst),
            shell.hold.load(Ordering::SeqCst),
            history.last(),
        );
        let mut problem = None;
        if phase == Phase::Ready {
            let b = shell.backend.lock().unwrap().clone();
            let there = b.is_some_and(|b| answers(&|limit| b.still(limit)));
            if !there {
                phase = Phase::Failed;
                problem = Some(lost());
            }
        }
        let mut step = None;
        match (phase, history.last()) {
            (Phase::Failed, Some(Status::Failed(p))) => {
                problem = Some(Problem { title: p.title.clone(), detail: p.detail.clone(), hint: p.hint.clone(), retry: p.retry })
            }
            (Phase::Starting, Some(Status::Step(s))) => step = Some(s.text.clone()),
            (Phase::Waiting, Some(Status::Waiting(w))) => step = Some(w.title.clone()),
            _ => {}
        }
        let engine = history.iter().rev().find_map(|s| match s {
            Status::Engine(e) => Some(e.label.clone()),
            _ => None,
        });
        let setup = shell.terminal.lock().unwrap().clone();
        pierside_cli::Status {
            phase,
            version: app.package_info().version.to_string(),
            engine,
            step,
            problem,
            terminal: terminal(own_engine::is_own(&docker::choice()), cli_context::enabled(), cli_pipe::state(), setup),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend;

    fn failed() -> Status {
        Status::Failed(backend::Problem { title: "t".into(), detail: "d".into(), hint: None, installed: None, retry: false, undo: false })
    }

    #[test]
    fn phases() {
        let step = Status::Step(backend::Step::new("x"));
        assert_eq!(phase(false, true, false, None), Phase::Starting);
        assert_eq!(phase(false, true, false, Some(&step)), Phase::Starting);
        assert_eq!(phase(false, false, false, Some(&failed())), Phase::Failed);
        assert_eq!(phase(false, true, false, Some(&failed())), Phase::Starting, "a retry just began");
        assert_eq!(phase(false, true, false, Some(&Status::Ready)), Phase::Starting, "a reconnect just began");
        assert_eq!(phase(false, false, false, Some(&Status::Ready)), Phase::Ready);
        assert_eq!(phase(false, false, false, Some(&Status::Choose)), Phase::Choose);
        assert_eq!(phase(false, true, true, Some(&step)), Phase::Choose, "the list is open during a start");
        assert_eq!(phase(true, true, true, Some(&Status::Ready)), Phase::Stopping);
    }

    #[test]
    fn a_slow_backend_is_there() {
        let after = |needs: u64, then: Identity| answers(&|limit| if limit.as_secs() >= needs { then } else { Identity::Silent });
        assert!(after(1, Identity::Ours) && after(4, Identity::Ours));
        assert!(!after(60, Identity::Ours) && !after(1, Identity::Foreign) && !after(4, Identity::Foreign));
    }

    #[test]
    fn terminals() {
        use PipeState::{NotServing, Serving};
        let ready = Some(Terminal::Ready { context: "pierside".into() });
        assert_eq!(terminal(false, true, Serving, Setup::Done), None, "another engine");
        assert_eq!(terminal(true, false, NotServing, Setup::Unknown), None, "switched off");
        assert_eq!(terminal(true, true, Serving, Setup::Done), ready);
        assert_eq!(terminal(true, true, Serving, Setup::Unknown), ready);
        assert_eq!(terminal(true, true, Serving, Setup::Running), Some(Terminal::Pending));
        assert_eq!(terminal(true, true, NotServing, Setup::Done), Some(Terminal::Pending));
        assert_eq!(terminal(true, true, PipeState::Failed { reason: "x".into() }, Setup::Running), Some(Terminal::Failed { reason: "x".into() }));
        assert_eq!(terminal(true, true, Serving, Setup::Failed("y".into())), Some(Terminal::Failed { reason: "y".into() }));
    }

    /// The command's own client against the server, on a pipe of the test's.
    #[cfg(windows)]
    #[test]
    fn asked_over_the_pipe() {
        use pierside_cli::win::{ask_at, user_sid};
        use pierside_cli::{Command, Reply};
        use std::time::Duration;
        let sid = user_sid().unwrap();
        let name = format!(r"\\.\pipe\pierside_app_test_{}", std::process::id());
        let (served, s) = (name.clone(), sid.clone());
        let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().unwrap();
        rt.spawn(async move {
            let answer = |c| match c {
                Command::Stop => Reply::error("no".into()),
                Command::Show => {
                    std::thread::sleep(Duration::from_secs(2));
                    Reply::error("late".into())
                }
                _ => Reply::status(pierside_cli::Status { phase: Phase::Ready, version: "1".into(), engine: Some("ž".into()), step: None, problem: None, terminal: None }),
            };
            imp::accept_loop(&served, &s, std::sync::Arc::new(answer)).await
        });
        let limit = Duration::from_secs(10);
        while ask_at(&name, &sid, Command::Status, limit).unwrap().is_none() {
            std::thread::sleep(Duration::from_millis(10));
        }
        // Which process serves it (`pierside stop` waits for its end, from any session of Windows).
        let me = pierside_cli::win::process_at(&name, &sid).expect("this test's own process");
        assert!(!me.ended(Duration::from_millis(50)));
        assert!(pierside_cli::win::process_at(&name, "S-1-5-18").is_none(), "another user's");
        assert!(pierside_cli::win::process_at(&format!("{name}_none"), &sid).is_none());
        let mut short = std::process::Command::new("cmd").args(["/c", "ping -n 2 127.0.0.1 >nul"]).spawn().unwrap();
        let p = pierside_cli::win::Process::of(short.id()).unwrap();
        assert!(!p.ended(Duration::ZERO) && p.ended(Duration::from_secs(20)));
        short.wait().unwrap();
        // One after another and side by side.
        let many: Vec<_> = (0..8)
            .map(|_| {
                let (n, s) = (name.clone(), sid.clone());
                std::thread::spawn(move || ask_at(&n, &s, Command::Status, limit).unwrap().unwrap())
            })
            .collect();
        for t in many {
            assert_eq!(t.join().unwrap().engine.as_deref(), Some("ž"));
        }
        assert_eq!(ask_at(&name, &sid, Command::Stop, limit), Err("no".into()));
        assert!(ask_at(&name, "S-1-5-18", Command::Status, limit).unwrap_err().contains("Another user"));
        assert!(ask_at(&name, &sid, Command::Show, Duration::from_millis(300)).unwrap_err().contains("doesn't answer"));
        // Not a request: an answer that says so, and the server goes on.
        use std::io::{Read, Write};
        let mut f = std::fs::OpenOptions::new().read(true).write(true).open(&name).unwrap();
        f.write_all(b"{\"v\":9}\n").unwrap();
        let mut b = [0u8; 512];
        let n = f.read(&mut b).unwrap();
        assert!(String::from_utf8_lossy(&b[..n]).contains("different versions"));
        assert!(ask_at(&name, &sid, Command::Status, limit).unwrap().is_some());
        // B13-6: a name that is taken is tried again (`serve` comes back here).
        let again = rt.block_on(imp::serve_at(&name, &sid, std::sync::Arc::new(|_| Reply::error("x".into()))));
        assert!(again.contains("can't create"), "{again}");
        rt.shutdown_background();
    }
}
