//! The named pipe `\\.\pipe\pierside_engine`: the user's docker CLI reaches Pierside's own engine
//! through it (the docker context `pierside`, cli_context.rs), as Docker Desktop's CLI reaches its VM
//! through `docker_engine`. Served by the app while it holds the own engine (`Shell::keep_distro`);
//! each connection is relayed to dockerd's socket in the distro by `docker system dial-stdio` (the
//! engine's own docker CLI, what an `ssh://` context runs on its server), so the engine needs nothing
//! new and the CLI's hijacked streams (exec -it, attach, logs -f) work as they do over SSH. On the way
//! the folders of Windows in a new container or volume become the engine's (cli_http.rs, cli_paths.rs).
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
    use super::{PipeState, PIPE};
    use crate::cli_paths::{self, Create};
    use crate::{cli_context, cli_http, docker, own_engine, wsl};
    use pierside_cli::win::{sddl, user_sid, Descriptor};
    use std::collections::BTreeSet;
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
    /// The drives of Windows the engine was seen to have, while the pipe is served.
    static MOUNTED: Mutex<BTreeSet<char>> = Mutex::new(BTreeSet::new());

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
        MOUNTED.lock().unwrap().clear();
        if state() == PipeState::Serving {
            set_state(PipeState::NotServing);
        }
    }

    /// Whether the engine has this drive of Windows. WSL mounts the fixed ones when the distro starts:
    /// not a network drive, nor one plugged in later. Unknown counts as no.
    fn mounted(drive: char) -> bool {
        if MOUNTED.lock().unwrap().contains(&drive) {
            return true;
        }
        let Some(wsl) = wsl::exe() else { return false };
        let mut cmd = std::process::Command::new(wsl);
        cmd.args(["-d", own_engine::DISTRO, "--exec", "mountpoint", "-q", &format!("/mnt/{drive}")]).env("WSL_UTF8", "1");
        let yes = docker::run_program(cmd, Duration::from_secs(20)).ok();
        if yes {
            MOUNTED.lock().unwrap().insert(drive);
        }
        yes
    }

    /// A create request's body with the engine's paths (None: nothing to change).
    async fn translate(what: Create, body: Vec<u8>) -> Option<Vec<u8>> {
        tauri::async_runtime::spawn_blocking(move || cli_paths::rewrite(what, &body, own_engine::DISTRO, &mounted)).await.ok().flatten()
    }

    pub(super) fn create(sd: &Descriptor, first: bool) -> std::io::Result<NamedPipeServer> {
        use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
        let mut sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.as_ptr(),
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

    /// The connections of a pipe that was just stopped (switched off and on again) end within this.
    pub(super) const NAME_FREE: Duration = Duration::from_secs(5);

    /// The first instance: the name is ours from here on. Ok(None): stopped meanwhile.
    pub(super) async fn take_name(sd: &Descriptor, stop: &mut watch::Receiver<bool>) -> Result<Option<NamedPipeServer>, String> {
        let until = tokio::time::Instant::now() + NAME_FREE;
        loop {
            // ERROR_ACCESS_DENIED / ERROR_PIPE_BUSY: somebody holds the name.
            let taken = match create(sd, true) {
                Ok(s) => return Ok(Some(s)),
                Err(e) => match e.raw_os_error() {
                    Some(5) | Some(231) => format!("another program already serves {PIPE}"),
                    _ => return Err(format!("can't create {PIPE}: {e}")),
                },
            };
            if tokio::time::Instant::now() >= until {
                return Err(taken);
            }
            tokio::select! {
                _ = stop.changed() => return Ok(None),
                _ = tokio::time::sleep(Duration::from_millis(100)) => {}
            }
        }
    }

    /// Err: why the pipe couldn't be served.
    async fn accept_loop(mut stop: watch::Receiver<bool>) -> Result<(), String> {
        let sd = Descriptor::new(&sddl(&user_sid()?))?;
        let Some(mut server) = take_name(&sd, &mut stop).await? else { return Ok(()) };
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
    /// ends (or the pipe stops being served), but for Windows' paths; then the relay is ended inside the distro too: killing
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
            let _ = cli_http::forward(&mut from_client, &mut stdin, translate).await;
            let _ = stdin.shutdown().await;
            drop(stdin);
            let mut buf = [0u8; 1];
            let _ = tokio::io::AsyncReadExt::read(&mut from_client, &mut buf).await;
        };
        let down = async {
            let _ = tokio::io::copy(&mut stdout, &mut to_client).await;
            let _ = to_client.flush().await;
        };
        let stopped = {
            tokio::pin!(up, down);
            tokio::select! {
                _ = stop.changed() => true,
                _ = &mut down => false,
                _ = &mut up => false,
            }
        }; // dial-stdio's stdin is closed here
        if stopped {
            // The client's end now, not after the wait below: the name isn't free before, and the switch
            // may be on again at once.
            drop((from_client, to_client));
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
    fn endpoint_is_the_pipe() {
        assert_eq!(ENDPOINT.trim_start_matches("npipe://").replace('/', "\\"), PIPE);
    }

    /// B13-2: the name is still held by a connection of the pipe that was just stopped.
    #[cfg(windows)]
    #[test]
    fn a_name_that_is_free_in_a_moment_is_taken() {
        use std::time::{Duration, Instant};
        let sd = || pierside_cli::win::Descriptor::new(&pierside_cli::win::sddl(&pierside_cli::win::user_sid().unwrap())).unwrap();
        let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().unwrap();
        rt.block_on(async {
            let (tx, mut rx) = tokio::sync::watch::channel(false);
            let before = imp::create(&sd(), true).unwrap();
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_millis(400)).await;
                drop(before);
            });
            let ours = imp::take_name(&sd(), &mut rx).await.unwrap().expect("not stopped");
            // One that stays: said after a while, and switching off doesn't wait for that.
            let t = Instant::now();
            assert!(imp::take_name(&sd(), &mut rx).await.unwrap_err().contains("another program"));
            assert!(t.elapsed() >= imp::NAME_FREE);
            tx.send(true).unwrap();
            assert!(imp::take_name(&sd(), &mut rx).await.unwrap().is_none());
            drop(ours);
        });
    }

    /// Live, Windows: folders of Windows through the relay (cli_http.rs, cli_paths.rs), and what it must
    /// not break, on the installed own engine while the app runs on it: a pipe of the test's own, the
    /// CLI's config in a temp folder, and only containers, volumes and images it made are removed.
    /// Every docker.exe on PATH, side by side; needs alpine:3.20 and httpd:2-alpine there. The times are
    /// next to those through the installed app's pipe.
    /// `cargo test live_cli_mounts -- --ignored --nocapture`
    #[cfg(windows)]
    #[test]
    #[ignore]
    fn live_cli_mounts() {
        use crate::docker;
        use std::io::{Read as _, Write as _};
        use std::path::{Path, PathBuf};
        use std::process::Stdio;
        use std::time::{Duration, Instant};
        const LONG: Duration = Duration::from_secs(120);
        const IMAGE: &str = "alpine:3.20";

        let dir = std::env::temp_dir().join(format!("pierside mounts ž {}", std::process::id()));
        std::fs::create_dir_all(dir.join("config")).unwrap();
        std::env::set_var("DOCKER_CONFIG", dir.join("config"));
        std::env::remove_var("DOCKER_HOST");
        std::env::remove_var("DOCKER_CONTEXT");
        let mut clis: Vec<PathBuf> = std::env::split_paths(&std::env::var_os("PATH").unwrap()).map(|p| p.join("docker.exe")).filter(|p| p.is_file()).collect();
        clis.dedup();
        assert!(!clis.is_empty(), "no docker.exe on PATH");
        let on = |exe: &Path, pipe: &str, args: &[&str]| docker::run_cli_default(exe, &[&["-H", pipe], args].concat(), LONG);
        let in_distro = |cmd: &str| {
            let mut c = std::process::Command::new(crate::wsl::exe().unwrap());
            c.args(["-d", crate::own_engine::DISTRO, "--exec", "sh", "-c", cmd]);
            docker::run_program(c, LONG).stdout
        };
        let relays = || in_distro("pgrep -f 'system dial-stdi[o]' | wc -l").trim().parse::<usize>().unwrap();
        let relays_before = relays();
        serve();
        for _ in 0..50 {
            if state() == PipeState::Serving {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        assert_eq!(state(), PipeState::Serving);

        let one = |exe: &Path, name: &str| {
            let dk = |args: &[&str]| on(exe, ENDPOINT, args);
            let says = |args: &[&str], want: &str| {
                let o = dk(args);
                assert_eq!(o.stdout.trim(), want, "{args:?}: {}", o.problem());
            };
            let p = dir.join(name);
            std::fs::create_dir_all(p.join("data")).unwrap();
            std::fs::write(p.join("data").join("f"), "from windows").unwrap();
            let data = p.join("data").to_string_lossy().into_owned();

            says(&["run", "--rm", "-v", &format!("{data}:/d:ro"), IMAGE, "cat", "/d/f"], "from windows");
            says(&["run", "--rm", "-v", &format!("{}:/d", data.replace('\\', "/")), IMAGE, "sh", "-c", "echo back > /d/out; cat /d/f"], "from windows");
            assert_eq!(std::fs::read_to_string(p.join("data").join("out")).unwrap().trim(), "back");
            says(&["run", "--rm", "--mount", &format!("type=bind,source={data},target=/d"), IMAGE, "cat", "/d/f"], "from windows");
            // As Git Bash writes it, and `..` past the drive: the drive's root, not the engine's.
            let bash = format!("/{}{}", data[..1].to_ascii_lowercase(), data[2..].replace('\\', "/"));
            says(&["run", "--rm", "-v", &format!("{bash}:/d:ro"), IMAGE, "cat", "/d/f"], "from windows");
            says(&["run", "--rm", "-v", &format!("/{bash}:/d:ro"), IMAGE, "cat", "/d/f"], "from windows");
            says(&["run", "--rm", "--mount", &format!("type=bind,source={bash},target=/d"), IMAGE, "cat", "/d/f"], "from windows");
            let up = format!(r"{}\..\..\..\..\..\..\..\..\..\..\..\..{}:/d:ro", &data, &data[2..]);
            says(&["run", "--rm", "-v", &up, IMAGE, "cat", "/d/f"], "from windows");
            let device = format!("device={data}");
            says(&["volume", "create", "-o", "type=none", "-o", "o=bind", "-o", &device, name], name);
            says(&["run", "--rm", "-v", &format!("{name}:/d"), IMAGE, "cat", "/d/f"], "from windows");
            assert!(dk(&["volume", "rm", name]).ok());

            // A drive the engine hasn't: refused, and not made in the distro.
            assert!(!dk(&["run", "--rm", "-v", r"Q:\x:/d", IMAGE, "true"]).ok());
            assert_eq!(in_distro("ls -d /mnt/q 2>/dev/null").trim(), "");

            // Compose: ./data and a secret from a file; a second up leaves the container alone.
            std::fs::write(
                p.join("compose.yaml"),
                format!("services:\n  s:\n    image: {IMAGE}\n    init: true\n    command: sleep 1d\n    volumes: [./data:/d, kept:/k]\n    secrets: [x]\nsecrets:\n  x: {{file: ./data/f}}\nvolumes:\n  kept:\n"),
            )
            .unwrap();
            let project = p.to_string_lossy().into_owned();
            let compose = |args: &[&str]| dk(&[&["compose", "--project-directory", &project, "-p", name], args].concat());
            let up = compose(&["up", "-d"]);
            assert!(up.ok(), "{}", up.problem());
            let id = compose(&["ps", "-q"]).stdout;
            assert_eq!(compose(&["exec", "-T", "s", "cat", "/d/f", "/run/secrets/x"]).stdout, "from windowsfrom windows");
            assert!(compose(&["up", "-d"]).ok());
            assert!(!id.trim().is_empty() && compose(&["ps", "-q"]).stdout == id, "recreated");

            // As before: exec, cp both ways, stdin to its end, a build.
            let c = id.trim();
            says(&["exec", c, "echo", "in-exec"], "in-exec");
            assert!(dk(&["cp", &format!(r"{data}\f"), &format!("{c}:/tmp/f")]).ok());
            says(&["exec", c, "cat", "/tmp/f"], "from windows");
            assert!(dk(&["cp", &format!("{c}:/tmp/f"), &format!(r"{project}\copied")]).ok());
            assert_eq!(std::fs::read_to_string(p.join("copied")).unwrap(), "from windows");
            let mut run = docker::cli_default_command(exe, &["-H", ENDPOINT, "run", "-i", "--rm", "-v", &format!("{data}:/d"), IMAGE, "sh", "-c", "cat | wc -c; cat /d/f"]);
            let mut child = run.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
            let pid = child.id();
            std::thread::spawn(move || {
                // Fails instead of hanging when stdin's end doesn't arrive.
                std::thread::sleep(Duration::from_secs(60));
                let _ = std::process::Command::new("taskkill").args(["/F", "/T", "/PID", &pid.to_string()]).output();
            });
            child.stdin.take().unwrap().write_all(&vec![b'x'; 3_000_000]).unwrap();
            let mut out = String::new();
            child.stdout.take().unwrap().read_to_string(&mut out).unwrap();
            assert!(child.wait().unwrap().success());
            assert_eq!(out, "3000000\nfrom windows");
            std::fs::write(p.join("Dockerfile"), format!("FROM {IMAGE}\nCOPY data/f /f\n")).unwrap();
            let tag = format!("{name}:t");
            let b = dk(&["build", "-q", "-t", &tag, &project]);
            assert!(b.ok(), "{}", b.problem());
            says(&["run", "--rm", &tag, "cat", "/f"], "from windows");
            assert!(dk(&["image", "rm", &tag]).ok());

            // A followed log, cut by the client.
            let mut follow = docker::cli_default_command(exe, &["-H", ENDPOINT, "logs", "-f", c]).stdout(Stdio::null()).stderr(Stdio::null()).spawn().unwrap();
            std::thread::sleep(Duration::from_secs(1));
            follow.kill().unwrap();
            let _ = follow.wait();
        };
        let names: Vec<String> = (0..clis.len()).map(|i| format!("pierside-mounts-{}-{i}", std::process::id())).collect();
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            std::thread::scope(|s| {
                for (exe, name) in clis.iter().zip(&names) {
                    println!("{name}: {}", exe.display());
                    s.spawn(|| one(exe, name));
                }
            });
            // The first through each pipe isn't counted; a large body, which isn't held.
            let tar = dir.join("image.tar").to_string_lossy().into_owned();
            let saved = on(&clis[0], ENDPOINT, &["save", "-o", &tar, "httpd:2-alpine"]);
            assert!(saved.ok(), "{}", saved.problem());
            for (what, args, n) in [("ps", vec!["ps"], 8), ("load", vec!["load", "-i", &tar], 3)] {
                for (which, pipe) in [("installed", "npipe:////./pipe/pierside_engine"), ("this", ENDPOINT)] {
                    let mut ms: Vec<u128> = (0..=n)
                        .map(|_| {
                            let t = Instant::now();
                            let o = on(&clis[0], pipe, &args);
                            assert!(o.ok(), "{}", o.problem());
                            t.elapsed().as_millis()
                        })
                        .skip(1)
                        .collect();
                    ms.sort();
                    println!("docker {what}, {which} relay: {ms:?} ms");
                }
            }
            for _ in 0..20 {
                if relays() <= relays_before {
                    return;
                }
                std::thread::sleep(Duration::from_millis(500));
            }
            panic!("relays left in the distro");
        }));
        for (exe, name) in clis.iter().zip(&names) {
            let _ = on(exe, ENDPOINT, &["compose", "-p", name, "down", "-v", "-t", "1"]);
            let _ = on(exe, ENDPOINT, &["volume", "rm", "-f", name]);
            let _ = on(exe, ENDPOINT, &["image", "rm", &format!("{name}:t")]);
        }
        stop();
        let _ = std::fs::remove_dir_all(&dir);
        if let Err(e) = result {
            std::panic::resume_unwind(e);
        }
    }
}
