//! The docker CLI for the UI (host.dockerCli in ui/src/host/tauri.ts): local Compose and the
//! Docker console. Output goes back line by line over a channel; killing a run ends its whole
//! process tree (compose is a child of docker.exe).

use serde::Serialize;
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tauri::ipc::Channel;

use crate::docker::{self, Cli};
use crate::wsl;

#[derive(Clone, Serialize)]
#[serde(tag = "type", rename_all = "camelCase")]
pub enum CliEvent {
    Line { s: &'static str, m: String },
    Error { message: String },
    Close { code: i32 },
}

/// One run: the docker (or wsl.exe) process here, and in WSL the process group inside the distro
/// (killing wsl.exe doesn't end it).
struct Run {
    pid: u32,
    cli: Cli,
    pgid: Option<u32>,
}

/// How long the end of a WSL run waits for its process group: a distro that starts takes a while.
const PGID_WAIT: Duration = Duration::from_secs(3);

#[derive(Default)]
pub struct Runs {
    next: AtomicU32,
    runs: Mutex<HashMap<u32, Run>>, // run id -> run
    /// `kill_all` was called: a run that was just starting ends too.
    ended: AtomicBool,
}

impl Runs {
    pub fn kill(&self, id: u32) {
        let Some((pid, cli)) = self.runs.lock().unwrap().get(&id).map(|r| (r.pid, r.cli.clone())) else { return };
        if cli.wsl_distro().is_some() {
            match self.pgid(id, PGID_WAIT) {
                Group::Known(g) => docker::kill_wsl(&cli, g),
                Group::Gone => return, // ended by itself; its pid may be another program's by now
                Group::Unknown => {}
            }
        }
        if self.ended.load(Ordering::SeqCst) {
            docker::end_tree(pid);
        } else {
            docker::kill_tree(pid);
        }
    }
    /// Every run, side by side.
    pub fn kill_all(&self) {
        self.ended.store(true, Ordering::SeqCst);
        let ids: Vec<u32> = self.runs.lock().unwrap().keys().copied().collect();
        thread::scope(|s| {
            for id in ids {
                s.spawn(move || self.kill(id));
            }
        });
    }
    /// A WSL run's process group, waiting for it when the run has only just started: without it, killing
    /// wsl.exe would leave docker running in the distro.
    fn pgid(&self, id: u32, limit: Duration) -> Group {
        let until = Instant::now() + limit;
        loop {
            match self.runs.lock().unwrap().get(&id) {
                None => return Group::Gone,
                Some(Run { pgid: Some(g), .. }) => return Group::Known(*g),
                Some(_) => {}
            }
            if Instant::now() >= until || docker::session_ending() {
                return Group::Unknown;
            }
            thread::sleep(Duration::from_millis(20));
        }
    }
    fn set_pgid(&self, id: u32, pgid: u32) {
        if let Some(r) = self.runs.lock().unwrap().get_mut(&id) {
            r.pgid = Some(pgid);
        }
    }
}

#[derive(Debug, PartialEq)]
enum Group {
    Known(u32),
    /// Not said within the time.
    Unknown,
    /// The run has ended.
    Gone,
}

/// A tracked WSL run's first stderr line: its process group (docker::WSL_PGID).
fn pgid_line(line: &str) -> Option<u32> {
    line.strip_prefix(docker::WSL_PGID)?.trim().parse().ok()
}

fn pump<R: Read + Send + 'static>(pipe: Option<R>, s: &'static str, ch: Channel<CliEvent>, on_pgid: Option<Box<dyn Fn(u32) + Send>>) -> Option<thread::JoinHandle<()>> {
    let pipe = pipe?;
    Some(thread::spawn(move || {
        let mut first = true;
        lines(BufReader::new(pipe), LINE_MAX, |m| {
            if std::mem::take(&mut first) {
                if let (Some(f), Some(g)) = (&on_pgid, pgid_line(&m)) {
                    f(g);
                    return;
                }
            }
            let _ = ch.send(CliEvent::Line { s, m });
        });
    }))
}

/// A line longer than this arrives in pieces: a container may write for ever without a line break.
const LINE_MAX: u64 = 1024 * 1024;

fn lines(mut r: impl BufRead, max: u64, mut on: impl FnMut(String)) {
    let mut buf = Vec::new();
    loop {
        // What is there already: the start of a character the last piece ended in.
        let had = buf.len() as u64;
        match (&mut r).take(max - had).read_until(b'\n', &mut buf) {
            Ok(n) if n > 0 => {}
            _ => {
                if !buf.is_empty() {
                    on(String::from_utf8_lossy(&buf).into_owned());
                }
                return;
            }
        }
        let mut rest = Vec::new();
        if buf.last() != Some(&b'\n') && buf.len() as u64 == max {
            let back = buf.iter().rev().take(3).position(|b| b & 0xC0 != 0x80); // the last one's first byte
            if let Some(from) = back.map(|n| buf.len() - 1 - n).filter(|&f| f > 0) {
                if std::str::from_utf8(&buf[from..]).is_err_and(|e| e.error_len().is_none()) {
                    rest = buf.split_off(from);
                }
            }
        }
        on(String::from_utf8_lossy(&buf).trim_end_matches(['\n', '\r']).to_string());
        buf = rest;
    }
}

/// Start `docker <args>` (in `cwd` if it exists). Returns the run's id for `kill`.
pub fn start(runs: Arc<Runs>, dk: Option<Cli>, args: Vec<String>, cwd: Option<String>, ch: Channel<CliEvent>) -> u32 {
    let id = runs.next.fetch_add(1, Ordering::Relaxed) + 1;
    let Some(dk) = dk else {
        let _ = ch.send(CliEvent::Error { message: "The docker CLI wasn't found on this computer".into() });
        let _ = ch.send(CliEvent::Close { code: -1 });
        return id;
    };
    if docker::session_ending() {
        let _ = ch.send(CliEvent::Error { message: docker::SESSION_ENDING.into() });
        let _ = ch.send(CliEvent::Close { code: -1 });
        return id;
    }
    // WSL: Compose files and folders picked on Windows, as the distro sees them.
    let (args, cwd) = wsl::translate(&dk, &args, cwd);
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mut cmd = docker::command_in(&dk, &refs, cwd.as_deref());
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            let _ = ch.send(CliEvent::Error { message: format!("can't run docker: {e}") });
            let _ = ch.send(CliEvent::Close { code: -1 });
            return id;
        }
    };
    let wsl = dk.wsl_distro().is_some();
    runs.runs.lock().unwrap().insert(id, Run { pid: child.id(), cli: dk, pgid: None });
    let out = pump(child.stdout.take(), "stdout", ch.clone(), None);
    let on_pgid: Option<Box<dyn Fn(u32) + Send>> = if wsl {
        let runs = runs.clone();
        Some(Box::new(move |g| runs.set_pgid(id, g)))
    } else {
        None
    };
    let err = pump(child.stderr.take(), "stderr", ch.clone(), on_pgid);
    let all = runs.clone();
    thread::spawn(move || {
        let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(-1);
        // Every line before the close.
        out.map(|h| h.join());
        err.map(|h| h.join());
        runs.runs.lock().unwrap().remove(&id);
        let _ = ch.send(CliEvent::Close { code });
    });
    if all.ended.load(Ordering::SeqCst) {
        all.kill(id);
    }
    id
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_without_an_end_comes_in_pieces() {
        let cut = |text: &[u8], max| {
            let mut got = Vec::new();
            lines(text, max, |l| got.push(l));
            got
        };
        assert_eq!(cut(b"a\r\n\nbc\nd", 100), ["a", "", "bc", "d"]);
        assert_eq!(cut(b"abcdefgh\nij", 4), ["abcd", "efgh", "", "ij"]);
        // Never in the middle of a character, wherever it falls.
        for text in ["aaž€😀bž€😀c€€€", "😀😀😀😀"] {
            for max in 5..12 {
                let got = cut(text.as_bytes(), max);
                assert_eq!(got.concat(), text, "{max}");
                assert!(got.iter().all(|l| l.len() as u64 <= max), "{max}: {got:?}");
            }
        }
        // Bytes that are no text go on as such, and never stop it.
        assert_eq!(cut(&[0x80; 10], 4).len(), 3);
        // The real size: what is held stays at one piece.
        let mut longest = 0;
        lines(BufReader::new(std::io::repeat(b'x').take(3 * LINE_MAX + 5)), LINE_MAX, |l| longest = longest.max(l.len()));
        assert_eq!(longest as u64, LINE_MAX);
    }

    /// B1-7: a program that ignores TERM ends before `kill_all` is back, as the app then ends.
    #[cfg(unix)]
    #[test]
    fn nothing_outlives_the_app() {
        use std::os::unix::process::CommandExt;
        let runs = Arc::new(Runs::default());
        let mut child = std::process::Command::new("sh").args(["-c", "trap '' TERM; echo on; while :; do sleep 0.1; done"]).stdout(Stdio::piped()).process_group(0).spawn().unwrap();
        let mut said = String::new();
        BufReader::new(child.stdout.take().unwrap()).read_line(&mut said).unwrap(); // the trap is set
        runs.runs.lock().unwrap().insert(1, Run { pid: child.id(), cli: Cli::Native("docker".into()), pgid: None });
        runs.kill_all();
        thread::sleep(Duration::from_millis(100));
        assert!(child.try_wait().unwrap().is_some());
    }

    #[test]
    fn a_run_stopped_at_once_waits_for_its_process_group() {
        let runs = Arc::new(Runs::default());
        let run = || Run { pid: 0, cli: Cli::Wsl { wsl: "wsl.exe".into(), distro: "x".into() }, pgid: None };
        for id in [1, 2, 3] {
            runs.runs.lock().unwrap().insert(id, run());
        }
        let later = runs.clone();
        let t = thread::spawn(move || {
            thread::sleep(Duration::from_millis(150));
            later.set_pgid(1, 4711);
            later.runs.lock().unwrap().remove(&2);
        });
        let long = Duration::from_secs(10);
        assert_eq!(runs.pgid(1, long), Group::Known(4711));
        assert_eq!(runs.pgid(2, long), Group::Gone);
        assert_eq!(runs.pgid(3, Duration::from_millis(50)), Group::Unknown);
        t.join().unwrap();
    }

    /// On a real distro: PIERSIDE_LIVE_DISTRO=<distro with docker> cargo test live_run_stopped -- --ignored
    /// Only a `docker events` of its own, stopped in the moment it starts.
    #[test]
    #[ignore]
    fn live_run_stopped_at_once_leaves_nothing() {
        let distro = std::env::var("PIERSIDE_LIVE_DISTRO").expect("PIERSIDE_LIVE_DISTRO");
        let cli = Cli::Wsl { wsl: wsl::exe().unwrap(), distro };
        let mark = format!("label=pierside-test-bridge={}", std::process::id());
        let left = || {
            let mut c = std::process::Command::new(wsl::exe().unwrap());
            c.args(["-d", cli.wsl_distro().unwrap(), "--exec", "sh", "-c", "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' <$f; echo; done 2>/dev/null; true"]);
            docker::run_program(c, Duration::from_secs(20)).stdout.lines().filter(|l| l.contains(&mark)).count()
        };
        let runs = Arc::new(Runs::default());
        let id = start(runs.clone(), Some(cli.clone()), vec!["events".into(), "--filter".into(), mark.clone()], None, Channel::new(|_| Ok(())));
        thread::sleep(Duration::from_secs(2));
        assert_eq!(left(), 1, "a run is seen");
        runs.kill(id);
        // The moment docker starts before its process group has reached the app.
        for after in (0..300).step_by(15) {
            let ch = Channel::new(|_| Ok(()));
            let id = start(runs.clone(), Some(cli.clone()), vec!["events".into(), "--filter".into(), mark.clone()], None, ch);
            thread::sleep(Duration::from_millis(after));
            runs.kill(id);
        }
        thread::sleep(Duration::from_secs(4));
        assert_eq!(left(), 0);
    }

    #[test]
    fn reads_the_process_group_line() {
        assert_eq!(pgid_line("\u{1}pierside-pgid:4711"), Some(4711));
        assert_eq!(pgid_line("pierside-pgid:4711"), None, "only with the marker byte");
        assert_eq!(pgid_line("\u{1}pierside-pgid:x"), None);
    }
}
