//! What the app itself has to tell the user, shown as a notification by the page (`AppNotices` in
//! Layout). Kept until a page takes it: it may come up while the start screen or no page is there.

use serde::Serialize;
use std::sync::Mutex;
use tauri::{AppHandle, Emitter};

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Notice {
    pub severity: &'static str,
    pub text: String,
}

static WAITING: Mutex<Vec<Notice>> = Mutex::new(Vec::new());

/// For the next page that asks.
pub fn add(severity: &'static str, text: String) {
    let n = Notice { severity, text };
    let mut w = WAITING.lock().unwrap();
    if !w.contains(&n) {
        w.push(n);
    }
}

/// Also for a page that is open now (it then asks).
pub fn tell(app: &AppHandle, severity: &'static str, text: String) {
    add(severity, text);
    let _ = app.emit("app-notice", ());
}

pub fn take() -> Vec<Notice> {
    std::mem::take(&mut *WAITING.lock().unwrap())
}

/// Tests that take the notices run one after another.
#[cfg(test)]
pub static TESTING: Mutex<()> = Mutex::new(());

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn said_once() {
        let _alone = TESTING.lock().unwrap();
        add("warning", "notices test: a".into());
        add("warning", "notices test: a".into());
        let mine = |v: Vec<Notice>| v.into_iter().filter(|n| n.text.starts_with("notices test")).count();
        assert_eq!(mine(take()), 1);
        assert_eq!(mine(take()), 0);
    }
}
