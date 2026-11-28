//! The docker CLI for the UI (host.dockerCli in ui/src/host/tauri.ts): local Compose and the
//! Docker console. Output goes back line by line over a channel; killing a run ends its whole
//! process tree (compose is a child of docker.exe).

use serde::Serialize;
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read};
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use tauri::ipc::Channel;

use crate::docker;

#[derive(Clone, Serialize)]
#[serde(tag = "type", rename_all = "camelCase")]
pub enum CliEvent {
    Line { s: &'static str, m: String },
    Error { message: String },
    Close { code: i32 },
}

#[derive(Default)]
pub struct Runs {
    next: AtomicU32,
    pids: Mutex<HashMap<u32, u32>>, // run id -> process id
}

impl Runs {
    pub fn kill(&self, id: u32) {
        if let Some(pid) = self.pids.lock().unwrap().get(&id).copied() {
            docker::kill_tree(pid);
        }
    }
    pub fn kill_all(&self) {
        let pids: Vec<u32> = self.pids.lock().unwrap().values().copied().collect();
        pids.into_iter().for_each(docker::kill_tree);
    }
}

fn pump<R: Read + Send + 'static>(pipe: Option<R>, s: &'static str, ch: Channel<CliEvent>) -> Option<thread::JoinHandle<()>> {
    let pipe = pipe?;
    Some(thread::spawn(move || {
        let mut r = BufReader::new(pipe);
        let mut buf = Vec::new();
        loop {
            buf.clear();
            match r.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&buf);
                    let m = line.trim_end_matches(['\n', '\r']).to_string();
                    let _ = ch.send(CliEvent::Line { s, m });
                }
            }
        }
    }))
}

/// Start `docker <args>` (in `cwd` if it exists). Returns the run's id for `kill`.
pub fn start(runs: Arc<Runs>, dk: Option<PathBuf>, args: Vec<String>, cwd: Option<String>, ch: Channel<CliEvent>) -> u32 {
    let id = runs.next.fetch_add(1, Ordering::Relaxed) + 1;
    let Some(dk) = dk else {
        let _ = ch.send(CliEvent::Error { message: "The docker CLI wasn't found on this computer".into() });
        let _ = ch.send(CliEvent::Close { code: -1 });
        return id;
    };
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mut cmd = docker::command(&dk, &refs);
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    if let Some(dir) = cwd.filter(|d| !d.is_empty() && std::path::Path::new(d).is_dir()) {
        cmd.current_dir(dir);
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            let _ = ch.send(CliEvent::Error { message: format!("can't run docker: {e}") });
            let _ = ch.send(CliEvent::Close { code: -1 });
            return id;
        }
    };
    runs.pids.lock().unwrap().insert(id, child.id());
    let out = pump(child.stdout.take(), "stdout", ch.clone());
    let err = pump(child.stderr.take(), "stderr", ch.clone());
    thread::spawn(move || {
        let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(-1);
        // Every line before the close.
        out.map(|h| h.join());
        err.map(|h| h.join());
        runs.pids.lock().unwrap().remove(&id);
        let _ = ch.send(CliEvent::Close { code });
    });
    id
}
