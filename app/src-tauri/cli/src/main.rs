//! `pierside`: start, stop and ask about Pierside's desktop app from a terminal or a script (Windows).
//! Containers are docker's: `docker --context pierside …` for Pierside's own engine.

// Elsewhere only the tests use it (the app has no such command there yet).
#![cfg_attr(not(windows), allow(dead_code))]

use pierside_cli::{Phase, Problem, Status, Terminal};
use std::time::Duration;

const FAILED: i32 = 1;
const USAGE: i32 = 2;
const NOT_RUNNING: i32 = 3;
const NOT_READY: i32 = 4;

/// A first start downloads the engine and the backend.
const WAIT: Duration = Duration::from_secs(600);

const HELP: &str = "\
Start, stop and check Pierside from a terminal.

Usage:
  pierside start [--wait] [--timeout <seconds>] [--minimized]
  pierside stop
  pierside status [--json]
  pierside version

Commands:
  start     Start Pierside, or bring its window to the front
              --wait       return when its engine can be used
              --timeout    how long --wait waits (default 600 seconds)
              --minimized  start in the tray or the taskbar
  stop      Quit Pierside. Its own engine stops with it, with every container on it
  status    Show whether Pierside runs and which engine it uses
              --json       for scripts
  version   Show this command's version

Containers on Pierside's own engine: docker --context pierside ps

Exit codes: 0 done, 1 failed, 2 wrong usage, 3 not running, 4 not ready (yet)
";

#[derive(Debug, PartialEq, Eq)]
enum Cmd {
    Help,
    Version,
    Status { json: bool },
    Stop,
    Start { wait: Option<Duration>, minimized: bool },
}

fn parse(args: &[&str]) -> Result<Cmd, String> {
    let Some((&name, rest)) = args.split_first() else { return Ok(Cmd::Help) };
    if rest.iter().any(|a| matches!(*a, "-h" | "--help")) {
        return Ok(Cmd::Help);
    }
    let unknown = |a: &str| Err(format!("\"{name}\" doesn't know \"{a}\""));
    match name {
        "help" | "-h" | "--help" => Ok(Cmd::Help),
        "version" | "-V" | "--version" => rest.first().map_or(Ok(Cmd::Version), |a| unknown(a)),
        "stop" => rest.first().map_or(Ok(Cmd::Stop), |a| unknown(a)),
        "status" => match rest {
            [] => Ok(Cmd::Status { json: false }),
            ["--json"] => Ok(Cmd::Status { json: true }),
            [a, ..] => unknown(if *a == "--json" { rest[1] } else { a }),
        },
        "start" => {
            let (mut wait, mut minimized, mut timeout) = (false, false, None);
            let mut it = rest.iter();
            while let Some(&a) = it.next() {
                match a {
                    "--wait" => wait = true,
                    "--minimized" => minimized = true,
                    _ if a == "--timeout" || a.starts_with("--timeout=") => {
                        let v = a.strip_prefix("--timeout=").or_else(|| it.next().copied()).unwrap_or_default();
                        // A day at most: more is a mistake.
                        match v.parse::<u64>() {
                            Ok(n @ 1..=86400) => timeout = Some(Duration::from_secs(n)),
                            _ => return Err("--timeout needs a number of seconds (1 to 86400)".into()),
                        }
                    }
                    _ => return unknown(a),
                }
            }
            if timeout.is_some() && !wait {
                return Err("--timeout goes with --wait".into());
            }
            Ok(Cmd::Start { wait: wait.then(|| timeout.unwrap_or(WAIT)), minimized })
        }
        _ => Err(format!("There is no command \"{name}\"")),
    }
}

/// What `start --wait` makes of a status.
#[derive(Debug, PartialEq, Eq)]
enum Next {
    /// Not there yet, and what is being done.
    Wait(Option<String>),
    /// Usable, with a warning about the terminal's docker context, if any.
    Done(Option<String>),
    Fail(String),
    /// The user has to choose an engine in the window.
    Choose,
}

fn next(s: &Status) -> Next {
    match s.phase {
        Phase::Starting => Next::Wait(s.step.clone()),
        Phase::Waiting => Next::Wait(Some(s.step.clone().unwrap_or_else(|| "Waiting for the engine".into()))),
        Phase::Choose => Next::Choose,
        Phase::Stopping => Next::Fail("Pierside is quitting.".into()),
        Phase::Failed => match &s.problem {
            Some(p) if p.retry => Next::Wait(Some(format!("{} (Pierside tries again)", p.title))),
            Some(p) => Next::Fail(problem_text(p)),
            None => Next::Fail("Pierside couldn't start.".into()),
        },
        Phase::Ready => match &s.terminal {
            Some(Terminal::Pending) => Next::Wait(Some("Setting up docker for terminals".into())),
            Some(Terminal::Failed { reason }) => Next::Done(Some(format!("docker --context pierside can't be used: {reason}"))),
            Some(Terminal::Ready { .. }) | None => Next::Done(None),
        },
    }
}

fn problem_text(p: &Problem) -> String {
    let mut t = p.title.clone();
    for more in [Some(&p.detail), p.hint.as_ref()].into_iter().flatten().filter(|m| !m.trim().is_empty()) {
        t.push('\n');
        t.push_str(more.trim());
    }
    t
}

fn status_code(s: Option<&Status>) -> i32 {
    match s {
        None => NOT_RUNNING,
        Some(s) if matches!(next(s), Next::Done(_)) => 0,
        Some(_) => NOT_READY,
    }
}

fn status_text(s: &Status) -> String {
    let how = match s.phase {
        Phase::Starting => "is starting",
        Phase::Waiting => "is waiting for the engine",
        Phase::Choose => "is waiting for you to choose an engine in its window",
        Phase::Failed => "is running, but couldn't reach its engine",
        Phase::Ready => "is running",
        Phase::Stopping => "is quitting",
    };
    let mut t = format!("Pierside {how}.\nVersion:   {}\n", s.version);
    if let Some(e) = &s.engine {
        t.push_str(&format!("Engine:    {e}\n"));
    }
    if let Some(step) = &s.step {
        t.push_str(&format!("Now:       {step}\n"));
    }
    match &s.terminal {
        Some(Terminal::Ready { context }) if s.phase == Phase::Ready => t.push_str(&format!("Terminal:  docker --context {context}\n")),
        Some(Terminal::Failed { reason }) => t.push_str(&format!("Terminal:  not available: {reason}\n")),
        Some(Terminal::Pending) if s.phase == Phase::Ready => t.push_str("Terminal:  being set up\n"),
        _ => {}
    }
    if let Some(p) = &s.problem {
        t.push_str(&format!("\n{}\n", problem_text(p)));
    }
    t
}

fn status_json(s: Option<&Status>) -> String {
    let mut v = s.map_or_else(|| serde_json::json!({}), |s| serde_json::to_value(s).unwrap_or_default());
    v["running"] = s.is_some().into();
    format!("{v:#}\n")
}

/// Not `println!`, which panics when the reader has gone (`pierside status | head -1`).
fn out(t: &str) {
    use std::io::Write;
    let _ = std::io::stdout().write_all(t.as_bytes());
}

fn note(t: &str) {
    use std::io::Write;
    let _ = writeln!(std::io::stderr(), "{t}");
}

fn main() {
    let args: Vec<String> = std::env::args_os().skip(1).map(|a| a.to_string_lossy().into_owned()).collect();
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let code = match parse(&refs) {
        Ok(c) => run(c).unwrap_or_else(|e| {
            note(&e);
            FAILED
        }),
        Err(e) => {
            note(&format!("{e}. See: pierside help"));
            USAGE
        }
    };
    std::process::exit(code);
}

fn run(c: Cmd) -> Result<i32, String> {
    match c {
        Cmd::Help => out(HELP),
        // The release's version (make.ps1, build.yml, app/docker/Dockerfile).
        Cmd::Version => out(&format!("{}\n", option_env!("PIERSIDE_COMMAND_VERSION").filter(|v| !v.is_empty()).unwrap_or("0.0.0"))),
        #[cfg(windows)]
        Cmd::Status { json } => return app::status(json),
        #[cfg(windows)]
        Cmd::Stop => return app::stop(),
        #[cfg(windows)]
        Cmd::Start { wait, minimized } => return app::start(wait, minimized),
        #[cfg(not(windows))]
        _ => return Err("This command is for Windows.".into()),
    }
    Ok(0)
}

#[cfg(windows)]
mod app {
    use super::*;
    use pierside_cli::win::{app_process, app_program, app_runs, ask, start_app, Process};
    use pierside_cli::Command;
    use std::time::Instant;

    const POLL: Duration = Duration::from_millis(500);
    /// From the app's start until it answers (a cold disk, an antivirus).
    const APPEARS: Duration = Duration::from_secs(30);
    /// The engine gives its containers the time they ask for to stop (own_engine.rs STOP_WAIT).
    const STOPS: Duration = Duration::from_secs(360);

    /// The app's answer; None: it isn't running. One that runs but doesn't answer yet has just been
    /// started, or is about to end.
    fn reach(c: Command) -> Result<Option<Status>, String> {
        let until = Instant::now() + APPEARS;
        loop {
            if let Some(s) = ask(c)? {
                return Ok(Some(s));
            }
            if !app_runs() {
                return Ok(None);
            }
            if Instant::now() > until {
                return Err("Pierside is running but can't be reached by this command. Quit it from its tray icon or window, then start it again.".into());
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    pub fn status(json: bool) -> Result<i32, String> {
        let s = reach(Command::Status)?;
        out(&match (&s, json) {
            (s, true) => status_json(s.as_ref()),
            (Some(s), false) => status_text(s),
            (None, false) => "Pierside isn't running. Start it with: pierside start\n".into(),
        });
        Ok(status_code(s.as_ref()))
    }

    pub fn stop() -> Result<i32, String> {
        let app = app_process(); // while it still answers
        if reach(Command::Stop)?.is_none() {
            out("Pierside isn't running.\n");
            return Ok(0);
        }
        note("Pierside is quitting...");
        if !ended(app) {
            return Err(format!("Pierside is still quitting after {} seconds.", STOPS.as_secs()));
        }
        out("Pierside has quit.\n");
        Ok(0)
    }

    /// Until the app that is quitting has ended. true also when it was opened again meanwhile.
    fn ended(app: Option<Process>) -> bool {
        if let Some(app) = app {
            return app.ended(STOPS);
        }
        // Not known (it runs as administrator): by what it answers.
        let until = Instant::now() + STOPS;
        loop {
            match ask(Command::Status) {
                Ok(Some(s)) if s.phase != Phase::Stopping => return true,
                Ok(None) if !app_runs() => return true,
                _ => {}
            }
            if Instant::now() > until {
                return false;
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }

    pub fn start(wait: Option<Duration>, minimized: bool) -> Result<i32, String> {
        let until = wait.map(|w| Instant::now() + w);
        let mut app = app_process();
        let mut running = reach(Command::Status)?;
        if running.as_ref().is_some_and(|s| s.phase == Phase::Stopping) {
            note("Pierside is quitting; it starts again after that...");
            // (One that answers "stopping" after that is another that was opened and is quitting too.)
            while running.as_ref().is_some_and(|s| s.phase == Phase::Stopping) {
                if !ended(app.take()) {
                    return Err("Pierside is still quitting. Try again in a moment.".into());
                }
                app = app_process();
                running = reach(Command::Status)?;
            }
        }
        match running {
            None => {
                start_app(&app_program()?, minimized)?;
                appear()?;
            }
            Some(_) => {
                reach(Command::Start)?;
                if !minimized {
                    reach(Command::Show)?;
                }
            }
        }
        match until {
            Some(until) => wait_ready(until),
            None => {
                out(if running.is_some() { "Pierside is running.\n" } else { "Pierside is starting. To wait for it: pierside start --wait\n" });
                Ok(0)
            }
        }
    }

    /// Until the app just started can be asked: a `status` or `stop` right after `start` finds it.
    fn appear() -> Result<(), String> {
        let until = Instant::now() + APPEARS;
        while ask(Command::Status)?.is_none() {
            if Instant::now() > until {
                return Err("Pierside was started but doesn't answer.".into());
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Ok(())
    }

    fn wait_ready(until: Instant) -> Result<i32, String> {
        let (mut errors, mut said) = (0, None);
        loop {
            match ask(Command::Status) {
                Ok(Some(s)) => {
                    errors = 0;
                    match next(&s) {
                        Next::Done(warning) => {
                            if let Some(w) = warning {
                                note(&format!("Warning: {w}"));
                            }
                            out(&status_text(&s));
                            return Ok(0);
                        }
                        Next::Fail(e) => return Err(e),
                        Next::Choose => {
                            let _ = ask(Command::Show);
                            return Err("Pierside needs you to choose an engine first: do that in its window, then run this again.".into());
                        }
                        Next::Wait(step) => {
                            if step.is_some() && step != said {
                                note(&format!("{}...", step.as_deref().unwrap_or_default().trim_end_matches(['.', '…'])));
                                said = step;
                            }
                        }
                    }
                }
                Ok(None) => return Err("Pierside has ended.".into()),
                Err(e) => {
                    errors += 1;
                    if errors == 3 {
                        return Err(e);
                    }
                }
            }
            if Instant::now() > until {
                note("Pierside isn't ready yet; it goes on starting. See: pierside status");
                return Ok(NOT_READY);
            }
            std::thread::sleep(POLL);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn status(phase: Phase) -> Status {
        Status { phase, version: "2.9.0".into(), engine: Some("Pierside's engine".into()), step: None, problem: None, terminal: None }
    }

    #[test]
    fn arguments() {
        let start = |s: Option<u64>, minimized| Ok(Cmd::Start { wait: s.map(Duration::from_secs), minimized });
        assert_eq!(parse(&[]), Ok(Cmd::Help));
        assert_eq!(parse(&["start"]), start(None, false));
        assert_eq!(parse(&["start", "--minimized", "--wait"]), start(Some(600), true));
        assert_eq!(parse(&["start", "--wait", "--timeout", "5"]), start(Some(5), false));
        assert_eq!(parse(&["start", "--timeout=5", "--wait"]), start(Some(5), false));
        assert_eq!(parse(&["start", "--help"]), Ok(Cmd::Help));
        assert_eq!(parse(&["status", "--json"]), Ok(Cmd::Status { json: true }));
        for bad in [
            &["start", "--timeout", "5"][..],
            &["start", "--wait", "--timeout"],
            &["start", "--wait", "--timeout", "0"],
            &["start", "now"],
            &["stop", "--force"],
            &["status", "--json", "x"],
            &["open"],
        ] {
            assert!(parse(bad).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn waiting_ends_when_docker_works() {
        let mut s = status(Phase::Ready);
        assert_eq!(next(&s), Next::Done(None), "another engine: nothing to set up");
        s.terminal = Some(Terminal::Pending);
        assert!(matches!(next(&s), Next::Wait(Some(_))));
        assert_eq!(status_code(Some(&s)), NOT_READY);
        s.terminal = Some(Terminal::Failed { reason: "x".into() });
        assert!(matches!(next(&s), Next::Done(Some(_))));
        s.terminal = Some(Terminal::Ready { context: "pierside".into() });
        assert_eq!((next(&s), status_code(Some(&s)), status_code(None)), (Next::Done(None), 0, NOT_RUNNING));
        assert!(status_text(&s).contains("docker --context pierside"));
    }

    #[test]
    fn failures() {
        let mut s = status(Phase::Failed);
        let mut p = Problem { title: "T".into(), detail: "D".into(), hint: Some("H".into()), retry: false };
        s.problem = Some(p.clone());
        assert_eq!(next(&s), Next::Fail("T\nD\nH".into()));
        p.retry = true;
        s.problem = Some(p);
        assert!(matches!(next(&s), Next::Wait(Some(_))), "the start screen tries again");
        assert_eq!(next(&status(Phase::Choose)), Next::Choose);
    }

    #[test]
    fn json() {
        let v: serde_json::Value = serde_json::from_str(&status_json(None)).unwrap();
        assert_eq!(v, serde_json::json!({ "running": false }));
        let v: serde_json::Value = serde_json::from_str(&status_json(Some(&status(Phase::Ready)))).unwrap();
        assert_eq!((v["running"].as_bool(), v["phase"].as_str()), (Some(true), Some("ready")));
    }
}
