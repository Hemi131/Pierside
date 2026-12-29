//! What the `pierside` command (main.rs) and the app (src/control.rs) share: the messages on the
//! app's control pipe, and on Windows the pipe's name and access rules (win.rs).
//!
//! One JSON line each way, then the connection ends. Nothing secret goes over it: no token, path or
//! setting.

use serde::{Deserialize, Serialize};

#[cfg(windows)]
pub mod win;

/// Raised when a message changes so that the other side would misunderstand it. The command and the
/// app come from one installer, so they differ only while an update is under way.
pub const PROTOCOL: u32 = 1;

/// The app's argument: open in the tray or the taskbar.
pub const MINIMIZED: &str = "--minimized";

/// The longest request and answer.
pub const MAX_REQUEST: u64 = 4096;
pub const MAX_REPLY: u64 = 65536;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Command {
    Status,
    /// The window in front.
    Show,
    /// Try again after a failed start (else nothing).
    Start,
    Stop,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Request {
    pub v: u32,
    pub command: Command,
}

/// Read a request; Err: what to answer.
pub fn parse_request(line: &str) -> Result<Command, String> {
    #[derive(Deserialize)]
    struct Version {
        v: u32,
    }
    match serde_json::from_str::<Version>(line) {
        Ok(Version { v: PROTOCOL }) => {}
        Ok(_) => return Err(OTHER_VERSION.into()),
        Err(_) => return Err("Pierside didn't understand the request.".into()),
    }
    serde_json::from_str::<Request>(line).map(|r| r.command).map_err(|_| "Pierside didn't understand the request.".into())
}

const OTHER_VERSION: &str = "This command and the running Pierside are of different versions. Quit Pierside and start it again; if that doesn't help, install the newest version.";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Phase {
    Starting,
    /// For an engine that isn't running yet.
    Waiting,
    /// The list of engines is open: the user has to choose one.
    Choose,
    Failed,
    Ready,
    Stopping,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Problem {
    pub title: String,
    pub detail: String,
    pub hint: Option<String>,
    /// The start screen tries again by itself.
    pub retry: bool,
}

/// Pierside's own engine in the user's terminal (the docker context `pierside`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "lowercase")]
pub enum Terminal {
    Pending,
    Ready { context: String },
    Failed { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Status {
    pub phase: Phase,
    pub version: String,
    /// The engine's name, as the start screen shows it.
    pub engine: Option<String>,
    /// What the start is doing.
    pub step: Option<String>,
    pub problem: Option<Problem>,
    /// None: another engine, or switched off in the settings.
    pub terminal: Option<Terminal>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Reply {
    pub v: u32,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub status: Option<Status>,
}

impl Reply {
    pub fn status(s: Status) -> Reply {
        Reply { v: PROTOCOL, error: None, status: Some(s) }
    }
    pub fn error(e: String) -> Reply {
        Reply { v: PROTOCOL, error: Some(e), status: None }
    }
}

pub fn parse_reply(line: &str) -> Result<Status, String> {
    #[derive(Deserialize)]
    struct Version {
        v: u32,
    }
    match serde_json::from_str::<Version>(line) {
        Ok(Version { v: PROTOCOL }) => {}
        Ok(_) => return Err(OTHER_VERSION.into()),
        Err(_) => return Err("Pierside's answer wasn't understood.".into()),
    }
    let r: Reply = serde_json::from_str(line).map_err(|_| "Pierside's answer wasn't understood.".to_string())?;
    match (r.error, r.status) {
        (Some(e), _) => Err(e),
        (None, Some(s)) => Ok(s),
        (None, None) => Err("Pierside's answer was empty.".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_that_differ_say_so() {
        let line = serde_json::to_string(&Request { v: PROTOCOL, command: Command::Stop }).unwrap();
        assert_eq!(parse_request(&line), Ok(Command::Stop));
        // Also when the rest of the message is unknown.
        assert!(parse_request(r#"{"v":2,"do":"x"}"#).unwrap_err().contains("different versions"));
        assert!(parse_request(r#"{"v":1,"command":"rm"}"#).unwrap_err().contains("didn't understand"));
        assert!(parse_request("x").is_err());
        assert!(parse_reply(r#"{"v":2,"status":{"phase":"new"}}"#).unwrap_err().contains("different versions"));
        assert_eq!(parse_reply(&serde_json::to_string(&Reply::error("no".into())).unwrap()), Err("no".into()));
        assert!(parse_reply(r#"{"v":1}"#).is_err());
    }
}
