//! The named pipe `\\.\pipe\pierside_engine`: the user's docker CLI reaches Pierside's own engine
//! through it (the docker context `pierside`, cli_context.rs), as Docker Desktop's CLI reaches its VM
//! through `docker_engine`. Served by the app while it holds the own engine (`Shell::keep_distro`);
//! each connection is relayed to dockerd's socket in the distro by `docker system dial-stdio` (the
//! engine's own docker CLI, what an `ssh://` context runs on its server), so the engine needs nothing
//! new and the CLI's hijacked streams (exec -it, attach, logs -f) work as they do over SSH.
//!
//! Only the user who runs Pierside (and SYSTEM) may open the pipe: Windows' default pipe ACL lets
//! everyone read. Remote clients are refused. The first instance is created with
//! FILE_FLAG_FIRST_PIPE_INSTANCE: when another program holds the name already, the pipe isn't served
//! (and that is reported). Any user of the computer can take the name while Pierside doesn't serve it,
//! and the docker CLI doesn't check whose pipe it is: so the context points here only while the pipe is
//! served, else at a name nobody has (cli_context::follow, called here under the server's lock).

use serde::Serialize;

/// The pipe as Windows names it, and as a docker context's endpoint.
/// (A live test uses a name of its own: the installed app serves the real one.)
pub const PIPE: &str = if cfg!(test) { r"\\.\pipe\pierside_engine_live_test" } else { r"\\.\pipe\pierside_engine" };
pub const ENDPOINT: &str = if cfg!(test) { "npipe:////./pipe/pierside_engine_live_test" } else { "npipe:////./pipe/pierside_engine" };

/// Whether the pipe is served now.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "state", rename_all = "camelCase")]
pub enum PipeState {
    Serving,
    /// The app doesn't hold Pierside's engine now (another engine, or the switch is off).
    NotServing,
    /// The pipe couldn't be made: another program has the name, or Windows refused (its words).
    Failed { reason: String },
}

/// The security descriptor of the pipe: full access for the user running Pierside and for SYSTEM,
/// nobody else (`P`: protected, nothing inherited).
pub fn sddl(user_sid: &str) -> String {
    format!("D:P(A;;GA;;;{user_sid})(A;;GA;;;SY)")
}

#[cfg(windows)]
pub use imp::{serve, state, stop};

#[cfg(not(windows))]
pub fn serve() {}
#[cfg(not(windows))]
pub fn stop() {}
#[cfg(not(windows))]
pub fn state() -> PipeState {
    PipeState::NotServing
}

#[cfg(windows)]
mod imp {
    use super::{sddl, PipeState, PIPE};
    use crate::{cli_context, docker, own_engine, wsl};
    use std::ffi::c_void;
    use std::process::Stdio;
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    use tokio::net::windows::named_pipe::{NamedPipeServer, ServerOptions};
    use tokio::sync::watch;

    struct Server {
        stop: watch::Sender<bool>,
    }

    static SERVER: Mutex<Option<Server>> = Mutex::new(None);
    static STATE: Mutex<Option<PipeState>> = Mutex::new(None);

    pub fn state() -> PipeState {
        STATE.lock().unwrap().clone().unwrap_or(PipeState::NotServing)
    }

    fn set_state(s: PipeState) {
        *STATE.lock().unwrap() = Some(s);
    }

    /// Serve the pipe (nothing when it is served already). Off the caller's thread.
    pub fn serve() {
        let mut server = SERVER.lock().unwrap();
        if server.as_ref().is_some_and(|s| !s.stop.is_closed()) {
            return;
        }
        let (tx, rx) = watch::channel(false);
        *server = Some(Server { stop: tx });
        tauri::async_runtime::spawn(async move {
            let ours = rx.clone();
            let reason = match accept_loop(rx).await {
                Ok(()) => None,
                Err(e) => {
                    point_context(&ours, false);
                    Some(e)
                }
            };
            set_state(match reason {
                Some(reason) => PipeState::Failed { reason },
                None => PipeState::NotServing,
            });
        });
    }

    /// The context follows this server, unless it was stopped meanwhile (`stop` had the last word then).
    fn point_context(server: &watch::Receiver<bool>, served: bool) {
        let _lock = SERVER.lock().unwrap();
        if !*server.borrow() {
            cli_context::follow(served);
        }
    }

    /// Stop serving: no new connections, the open ones are ended (their relays killed).
    pub fn stop() {
        {
            let mut server = SERVER.lock().unwrap();
            // First: from the moment the name is free, nothing may point at it.
            cli_context::follow(false);
            if let Some(s) = server.take() {
                let _ = s.stop.send(true);
            }
        }
        if state() == PipeState::Serving {
            set_state(PipeState::NotServing);
        }
    }

    /// A security descriptor made from SDDL, freed when dropped.
    struct Descriptor(*mut c_void);
    // Only read by CreateNamedPipeW, from whichever thread runs the accept loop.
    unsafe impl Send for Descriptor {}
    unsafe impl Sync for Descriptor {}

    impl Drop for Descriptor {
        fn drop(&mut self) {
            unsafe {
                windows_sys::Win32::Foundation::LocalFree(self.0);
            }
        }
    }

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    /// The SID of the user this process runs as, as text (S-1-5-21-…).
    fn user_sid() -> Result<String, String> {
        use windows_sys::Win32::Foundation::{CloseHandle, LocalFree, HANDLE};
        use windows_sys::Win32::Security::Authorization::ConvertSidToStringSidW;
        use windows_sys::Win32::Security::{GetTokenInformation, TokenUser, TOKEN_QUERY, TOKEN_USER};
        use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
        unsafe {
            let mut token: HANDLE = std::ptr::null_mut();
            if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
                return Err(format!("can't read this process's token: {}", std::io::Error::last_os_error()));
            }
            let mut len = 0u32;
            GetTokenInformation(token, TokenUser, std::ptr::null_mut(), 0, &mut len);
            let mut buf = vec![0u8; len as usize];
            let ok = GetTokenInformation(token, TokenUser, buf.as_mut_ptr().cast(), len, &mut len);
            CloseHandle(token);
            if ok == 0 {
                return Err(format!("can't read this process's user: {}", std::io::Error::last_os_error()));
            }
            let user = &*(buf.as_ptr() as *const TOKEN_USER);
            let mut text: *mut u16 = std::ptr::null_mut();
            if ConvertSidToStringSidW(user.User.Sid, &mut text) == 0 {
                return Err(format!("can't name this process's user: {}", std::io::Error::last_os_error()));
            }
            let mut n = 0;
            while *text.add(n) != 0 {
                n += 1;
            }
            let sid = String::from_utf16_lossy(std::slice::from_raw_parts(text, n));
            LocalFree(text.cast());
            Ok(sid)
        }
    }

    fn descriptor() -> Result<Descriptor, String> {
        use windows_sys::Win32::Security::Authorization::ConvertStringSecurityDescriptorToSecurityDescriptorW;
        let text = wide(&sddl(&user_sid()?));
        let mut sd: *mut c_void = std::ptr::null_mut();
        // SDDL_REVISION_1
        let ok = unsafe { ConvertStringSecurityDescriptorToSecurityDescriptorW(text.as_ptr(), 1, &mut sd, std::ptr::null_mut()) };
        if ok == 0 {
            return Err(format!("can't make the pipe's access rules: {}", std::io::Error::last_os_error()));
        }
        Ok(Descriptor(sd))
    }

    fn create(sd: &Descriptor, first: bool) -> std::io::Result<NamedPipeServer> {
        use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
        let mut sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: 0,
        };
        // Message mode, as dockerd's own pipe on Windows: only then does the docker CLI (go-winio)
        // half-close its side, with a zero-byte message, when its stdin ends (`docker run -i … <
        // file`); a byte-mode pipe can't say that, and the container would wait for more input.
        unsafe {
            ServerOptions::new()
                .pipe_mode(tokio::net::windows::named_pipe::PipeMode::Message)
                .first_pipe_instance(first)
                .reject_remote_clients(true)
                .create_with_security_attributes_raw(PIPE, (&mut sa as *mut SECURITY_ATTRIBUTES).cast())
        }
    }

    /// Err: why the pipe couldn't be served.
    async fn accept_loop(mut stop: watch::Receiver<bool>) -> Result<(), String> {
        let sd = descriptor()?;
        let mut server = create(&sd, true).map_err(|e| match e.raw_os_error() {
            // ERROR_ACCESS_DENIED / ERROR_PIPE_BUSY: another program holds the name.
            Some(5) | Some(231) => format!("another program already serves {PIPE}"),
            _ => format!("can't create {PIPE}: {e}"),
        })?;
        set_state(PipeState::Serving);
        point_context(&stop, true);
        loop {
            tokio::select! {
                _ = stop.changed() => return Ok(()),
                c = server.connect() => {
                    if let Err(e) = c {
                        // A client that came and went before the connection was made: go on.
                        if e.raw_os_error() != Some(232) {
                            eprintln!("pierside pipe: {e}");
                        }
                        server = create(&sd, false).map_err(|e| format!("can't create {PIPE}: {e}"))?;
                        continue;
                    }
                    let connected = server;
                    server = create(&sd, false).map_err(|e| format!("can't create {PIPE}: {e}"))?;
                    tauri::async_runtime::spawn(relay(connected, stop.clone()));
                }
            }
        }
    }

    /// One client: `docker system dial-stdio` in the distro, bytes copied both ways until either side
    /// ends (or the pipe stops being served), then the relay is ended inside the distro too: killing
    /// wsl.exe would leave its process there.
    async fn relay(pipe: NamedPipeServer, mut stop: watch::Receiver<bool>) {
        if docker::session_ending() {
            return; // the client sees the pipe close
        }
        let Some(wsl) = wsl::exe() else { return };
        let mut cmd = tokio::process::Command::new(&wsl);
        cmd.args(docker::wsl_args(own_engine::DISTRO, None, &["system", "dial-stdio"], true))
            .env("WSL_UTF8", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        let mut child = match cmd.spawn() {
            Ok(c) => c,
            Err(e) => {
                eprintln!("pierside pipe: can't run wsl.exe: {e}");
                return;
            }
        };
        let (Some(mut stdin), Some(mut stdout), Some(stderr)) = (child.stdin.take(), child.stdout.take(), child.stderr.take()) else {
            return;
        };
        // The relay's process group in the distro (its first stderr line), to end it there.
        let pgid = Arc::new(AtomicU32::new(0));
        let pg = pgid.clone();
        tauri::async_runtime::spawn(async move {
            let mut lines = BufReader::new(stderr).lines();
            while let Ok(Some(l)) = lines.next_line().await {
                if let Some(n) = l.strip_prefix(docker::WSL_PGID).and_then(|n| n.trim().parse().ok()) {
                    pg.store(n, Ordering::SeqCst);
                }
            }
        });
        let (mut from_client, mut to_client) = tokio::io::split(pipe);
        // The client's bytes until it half-closes (a zero-byte message: the first read of 0) or goes
        // (the pipe broken: also 0); either way dial-stdio's stdin closes, which half-closes the
        // socket to dockerd. Then a read that ends only when the client is gone: a half-closed client
        // still gets everything the engine sends (`docker run -i` with its stdin at an end).
        let up = async {
            let _ = tokio::io::copy(&mut from_client, &mut stdin).await;
            let _ = stdin.shutdown().await;
            drop(stdin);
            let mut buf = [0u8; 1];
            let _ = tokio::io::AsyncReadExt::read(&mut from_client, &mut buf).await;
        };
        let down = async {
            let _ = tokio::io::copy(&mut stdout, &mut to_client).await;
            let _ = to_client.flush().await;
        };
        tokio::pin!(up, down);
        tokio::select! {
            _ = stop.changed() => {}
            _ = &mut down => {}
            _ = &mut up => {}
        }
        if tokio::time::timeout(Duration::from_secs(2), child.wait()).await.is_err() {
            let n = pgid.load(Ordering::SeqCst);
            if n > 0 {
                docker::kill_wsl(&docker::Cli::Wsl { wsl, distro: own_engine::DISTRO.into() }, n);
            }
            let _ = child.kill().await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_user_and_system() {
        assert_eq!(sddl("S-1-5-21-1-2-3-1001"), "D:P(A;;GA;;;S-1-5-21-1-2-3-1001)(A;;GA;;;SY)");
        assert_eq!(ENDPOINT.trim_start_matches("npipe://").replace('/', "\\"), PIPE);
    }
}
