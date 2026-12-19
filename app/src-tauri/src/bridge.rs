//! The docker CLI for the UI (host.dockerCli in ui/src/host/tauri.ts): local Compose and the
//! Docker console. Output goes back line by line over a channel; killing a run ends its whole
//! process tree (compose is a child of docker.exe).

use serde::Serialize;
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read};
use std::process::Stdio;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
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

#[derive(Default)]
pub struct Runs {
    next: AtomicU32,
    runs: Mutex<HashMap<u32, Run>>, // run id -> run
}

impl Runs {
    pub fn kill(&self, id: u32) {
        if let Some(r) = self.runs.lock().unwrap().get(&id) {
            end(r);
        }
    }
    pub fn kill_all(&self) {
        self.runs.lock().unwrap().values().for_each(end);
    }
    fn set_pgid(&self, id: u32, pgid: u32) {
        if let Some(r) = self.runs.lock().unwrap().get_mut(&id) {
            r.pgid = Some(pgid);
        }
    }
}

fn end(r: &Run) {
    if let Some(g) = r.pgid {
        docker::kill_wsl(&r.cli, g);
    }
    docker::kill_tree(r.pid);
}

/// A tracked WSL run's first stderr line: its process group (docker::WSL_PGID).
fn pgid_line(line: &str) -> Option<u32> {
    line.strip_prefix(docker::WSL_PGID)?.trim().parse().ok()
}

fn pump<R: Read + Send + 'static>(pipe: Option<R>, s: &'static str, ch: Channel<CliEvent>, on_pgid: Option<Box<dyn Fn(u32) + Send>>) -> Option<thread::JoinHandle<()>> {
    let pipe = pipe?;
    Some(thread::spawn(move || {
        let mut r = BufReader::new(pipe);
        let mut buf = Vec::new();
        let mut first = true;
        loop {
            buf.clear();
            match r.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&buf);
                    let m = line.trim_end_matches(['\n', '\r']).to_string();
                    if std::mem::take(&mut first) {
                        if let (Some(f), Some(g)) = (&on_pgid, pgid_line(&m)) {
                            f(g);
                            continue;
                        }
                    }
                    let _ = ch.send(CliEvent::Line { s, m });
                }
            }
        }
    }))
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
    thread::spawn(move || {
        let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(-1);
        // Every line before the close.
        out.map(|h| h.join());
        err.map(|h| h.join());
        runs.runs.lock().unwrap().remove(&id);
        let _ = ch.send(CliEvent::Close { code });
    });
    id
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_process_group_line() {
        assert_eq!(pgid_line("\u{1}pierside-pgid:4711"), Some(4711));
        assert_eq!(pgid_line("pierside-pgid:4711"), None, "only with the marker byte");
        assert_eq!(pgid_line("\u{1}pierside-pgid:x"), None);
    }
}
