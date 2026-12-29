//! Windows: the control pipe's name and access rules, asking the app over it, and starting the app.

use crate::{parse_reply, Command, Request, Status, MAX_REPLY, PROTOCOL};
use std::ffi::c_void;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{CloseHandle, LocalFree, ERROR_FILE_NOT_FOUND, ERROR_PIPE_BUSY, HANDLE};

pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn os_error() -> std::io::Error {
    std::io::Error::last_os_error()
}

/// A SID as text (S-1-5-21-…).
unsafe fn sid_text(sid: *mut c_void) -> Result<String, String> {
    use windows_sys::Win32::Security::Authorization::ConvertSidToStringSidW;
    let mut text: *mut u16 = std::ptr::null_mut();
    if ConvertSidToStringSidW(sid, &mut text) == 0 {
        return Err(format!("can't name this user: {}", os_error()));
    }
    let mut n = 0;
    while *text.add(n) != 0 {
        n += 1;
    }
    let sid = String::from_utf16_lossy(std::slice::from_raw_parts(text, n));
    LocalFree(text.cast());
    Ok(sid)
}

/// The SID of the user this process runs as.
pub fn user_sid() -> Result<String, String> {
    use windows_sys::Win32::Security::{GetTokenInformation, TokenUser, TOKEN_QUERY, TOKEN_USER};
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    unsafe {
        let mut token: HANDLE = std::ptr::null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
            return Err(format!("can't read this process's token: {}", os_error()));
        }
        let mut len = 0u32;
        GetTokenInformation(token, TokenUser, std::ptr::null_mut(), 0, &mut len);
        // u64s: aligned for TOKEN_USER's pointer.
        let mut buf = vec![0u64; (len as usize).div_ceil(8)];
        let ok = GetTokenInformation(token, TokenUser, buf.as_mut_ptr().cast(), len, &mut len);
        let e = os_error();
        CloseHandle(token);
        if ok == 0 {
            return Err(format!("can't read this process's user: {e}"));
        }
        sid_text((*(buf.as_ptr() as *const TOKEN_USER)).User.Sid)
    }
}

/// The access rules of a pipe of Pierside's: full access for the user running it and for SYSTEM,
/// nobody else (`P`: protected, nothing inherited).
pub fn sddl(user_sid: &str) -> String {
    format!("D:P(A;;GA;;;{user_sid})(A;;GA;;;SY)")
}

/// The same with the user as the owner, which only a program of that user (or an administrator) can
/// set: the command knows by it that the pipe is the user's (`owner`), also when the app runs elevated.
pub fn sddl_owned(user_sid: &str) -> String {
    format!("O:{user_sid}{}", sddl(user_sid))
}

/// A security descriptor made from SDDL, freed when dropped.
pub struct Descriptor(*mut c_void);
// Only read by CreateNamedPipeW, from whichever thread runs the accept loop.
unsafe impl Send for Descriptor {}
unsafe impl Sync for Descriptor {}

impl Descriptor {
    pub fn new(sddl: &str) -> Result<Descriptor, String> {
        use windows_sys::Win32::Security::Authorization::ConvertStringSecurityDescriptorToSecurityDescriptorW;
        let text = wide(sddl);
        let mut sd: *mut c_void = std::ptr::null_mut();
        // SDDL_REVISION_1
        let ok = unsafe { ConvertStringSecurityDescriptorToSecurityDescriptorW(text.as_ptr(), 1, &mut sd, std::ptr::null_mut()) };
        if ok == 0 {
            return Err(format!("can't make the pipe's access rules: {}", os_error()));
        }
        Ok(Descriptor(sd))
    }

    pub fn as_ptr(&self) -> *mut c_void {
        self.0
    }
}

impl Drop for Descriptor {
    fn drop(&mut self) {
        unsafe {
            LocalFree(self.0);
        }
    }
}

/// The control pipe of this user's Pierside.
pub fn pipe_name(user_sid: &str) -> String {
    format!(r"\\.\pipe\pierside_app_{user_sid}")
}

/// Who owns the pipe behind this handle.
fn owner(pipe: HANDLE) -> Result<String, String> {
    use windows_sys::Win32::Security::Authorization::{GetSecurityInfo, SE_KERNEL_OBJECT};
    use windows_sys::Win32::Security::OWNER_SECURITY_INFORMATION;
    unsafe {
        let mut sid: *mut c_void = std::ptr::null_mut();
        let mut sd: *mut c_void = std::ptr::null_mut();
        let e = GetSecurityInfo(
            pipe,
            SE_KERNEL_OBJECT,
            OWNER_SECURITY_INFORMATION,
            &mut sid,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut sd,
        );
        if e != 0 {
            return Err(format!("can't read who serves the pipe: {}", std::io::Error::from_raw_os_error(e as i32)));
        }
        let text = sid_text(sid);
        LocalFree(sd);
        text
    }
}

/// The app's process, as the control pipe names it: the mutex `app_runs` looks at belongs to one session of
/// Windows (another has its own), and is let go before the process ends.
pub struct Process(HANDLE);

impl Process {
    pub fn of(pid: u32) -> Option<Process> {
        use windows_sys::Win32::System::Threading::OpenProcess;
        const SYNCHRONIZE: u32 = 0x0010_0000;
        let h = unsafe { OpenProcess(SYNCHRONIZE, 0, pid) };
        (!h.is_null()).then_some(Process(h))
    }

    /// Whether it has ended, waiting at most this long for it.
    pub fn ended(&self, limit: Duration) -> bool {
        use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
        use windows_sys::Win32::System::Threading::WaitForSingleObject;
        unsafe { WaitForSingleObject(self.0, limit.as_millis().min(u32::MAX as u128 - 1) as u32) == WAIT_OBJECT_0 }
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// Who serves this user's control pipe. None: nobody, or a program this one may not look at (an app that
/// runs as administrator).
pub fn app_process() -> Option<Process> {
    let sid = user_sid().ok()?;
    process_at(&pipe_name(&sid), &sid)
}

pub fn process_at(pipe: &str, sid: &str) -> Option<Process> {
    let file = connect(pipe).ok()??;
    let handle = file.as_raw_handle() as HANDLE;
    (owner(handle).ok()? == sid).then(|| server_pid(handle).and_then(Process::of))?
}

fn server_pid(pipe: HANDLE) -> Option<u32> {
    use windows_sys::Win32::System::Pipes::GetNamedPipeServerProcessId;
    let mut pid = 0u32;
    (unsafe { GetNamedPipeServerProcessId(pipe, &mut pid) } != 0).then_some(pid)
}

/// How long the app has for an answer (`status` may wait 7 s for the backend).
const ANSWER: Duration = Duration::from_secs(10);

/// Send one command to the app. Ok(None): nobody serves the pipe.
pub fn ask(command: Command) -> Result<Option<Status>, String> {
    let sid = user_sid()?;
    ask_at(&pipe_name(&sid), &sid, command, ANSWER)
}

/// `ask` at a pipe of this name, which has to be this user's. On a thread: a read from a pipe has no
/// time limit of its own.
pub fn ask_at(pipe: &str, sid: &str, command: Command, limit: Duration) -> Result<Option<Status>, String> {
    let (tx, rx) = std::sync::mpsc::channel();
    let (pipe, sid) = (pipe.to_string(), sid.to_string());
    std::thread::spawn(move || {
        let _ = tx.send(exchange(&pipe, &sid, command));
    });
    rx.recv_timeout(limit).unwrap_or_else(|_| Err("Pierside is running but doesn't answer.".into()))
}

/// Ok(None): nobody serves the pipe.
fn connect(pipe: &str) -> Result<Option<std::fs::File>, String> {
    use std::os::windows::fs::OpenOptionsExt;
    /// SECURITY_IDENTIFICATION: whoever serves the pipe can't act as this user.
    const IDENTIFICATION: u32 = 0x0001_0000;
    let until = Instant::now() + Duration::from_secs(5);
    loop {
        match std::fs::OpenOptions::new().read(true).write(true).security_qos_flags(IDENTIFICATION).open(pipe) {
            Ok(f) => return Ok(Some(f)),
            Err(e) if e.raw_os_error() == Some(ERROR_FILE_NOT_FOUND as i32) => return Ok(None),
            Err(e) if e.raw_os_error() == Some(ERROR_PIPE_BUSY as i32) && Instant::now() < until => {
                std::thread::sleep(Duration::from_millis(30));
            }
            Err(e) => return Err(format!("Pierside can't be reached: {e}")),
        }
    }
}

fn exchange(pipe: &str, sid: &str, command: Command) -> Result<Option<Status>, String> {
    use windows_sys::Win32::UI::WindowsAndMessaging::AllowSetForegroundWindow;
    let Some(mut file) = connect(pipe)? else { return Ok(None) };
    let handle = file.as_raw_handle() as HANDLE;
    if owner(handle)? != sid {
        return Err("Another user's program answers in Pierside's place, so nothing was sent to it.".into());
    }
    if command == Command::Show {
        // The right to bring its window to the front, which this program has from the terminal.
        if let Some(pid) = server_pid(handle) {
            unsafe {
                AllowSetForegroundWindow(pid);
            }
        }
    }
    let gone = |e: std::io::Error| format!("Pierside ended the connection: {e}");
    let mut line = serde_json::to_string(&Request { v: PROTOCOL, command }).map_err(|e| e.to_string())?;
    line.push('\n');
    file.write_all(line.as_bytes()).map_err(gone)?;
    let mut answer = String::new();
    BufReader::new(file.take(MAX_REPLY)).read_line(&mut answer).map_err(gone)?;
    if answer.is_empty() {
        return Err("Pierside ended the connection.".into());
    }
    parse_reply(&answer).map(Some)
}

/// The app runs, whether or not it serves the pipe (yet): the name tauri-plugin-single-instance holds
/// (`<identifier>-sim`) until the process ends.
pub fn app_runs() -> bool {
    use windows_sys::Win32::Foundation::ERROR_ACCESS_DENIED;
    use windows_sys::Win32::System::Threading::OpenMutexW;
    const SYNCHRONIZE: u32 = 0x0010_0000;
    let name = wide("dev.pierside.desktop-sim");
    unsafe {
        let h = OpenMutexW(SYNCHRONIZE, 0, name.as_ptr());
        if h.is_null() {
            // It is there, but an elevated Pierside's.
            return os_error().raw_os_error() == Some(ERROR_ACCESS_DENIED as i32);
        }
        CloseHandle(h);
        true
    }
}

/// The app's program: the command is in `bin` below it (a development build: beside it).
pub fn app_program() -> Result<PathBuf, String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let dir = exe.parent().ok_or("this program's folder is unknown")?;
    let mut places = [dir.parent(), Some(dir)].into_iter().flatten().map(|d| d.join("pierside-app.exe"));
    let found = places.find(|p| p.is_file());
    found.ok_or_else(|| "Pierside's app isn't where this command expects it. Install Pierside again.".into())
}

/// The environment Windows gives this user's programs, as from the Start menu: what is set only in
/// this terminal (DOCKER_HOST, DOCKER_CONTEXT) must not choose the app's engine.
pub fn user_environment() -> Result<Vec<(String, String)>, String> {
    use windows_sys::Win32::Security::{TOKEN_DUPLICATE, TOKEN_QUERY};
    use windows_sys::Win32::System::Environment::{CreateEnvironmentBlock, DestroyEnvironmentBlock};
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    let mut vars = Vec::new();
    unsafe {
        let mut token: HANDLE = std::ptr::null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY | TOKEN_DUPLICATE, &mut token) == 0 {
            return Err(format!("can't read this process's token: {}", os_error()));
        }
        let mut block: *mut c_void = std::ptr::null_mut();
        let ok = CreateEnvironmentBlock(&mut block, token, 0);
        let e = os_error();
        CloseHandle(token);
        if ok == 0 {
            return Err(format!("can't read your environment: {e}"));
        }
        let mut p = block as *const u16;
        while *p != 0 {
            let mut n = 0;
            while *p.add(n) != 0 {
                n += 1;
            }
            let entry = String::from_utf16_lossy(std::slice::from_raw_parts(p, n));
            // Not at 0: `=C:=C:\…`, the current folders of drives.
            if let Some(i) = entry.char_indices().skip(1).find(|(_, c)| *c == '=').map(|(i, _)| i) {
                if !entry.starts_with('=') {
                    vars.push((entry[..i].to_string(), entry[i + 1..].to_string()));
                }
            }
            p = p.add(n + 1);
        }
        DestroyEnvironmentBlock(block);
    }
    Ok(vars)
}

/// Start the app so that it has nothing of this terminal: its environment, folder, console, pipes
/// (`$x = pierside start` would wait for them to close) and, where allowed, its job (some terminals
/// end everything in it when they close).
pub fn start_app(app: &Path, minimized: bool) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::Foundation::{SetHandleInformation, ERROR_ACCESS_DENIED, HANDLE_FLAG_INHERIT};
    use windows_sys::Win32::System::Console::{GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE};
    use windows_sys::Win32::System::Threading::{CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, DETACHED_PROCESS};
    unsafe {
        for h in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
            SetHandleInformation(GetStdHandle(h), HANDLE_FLAG_INHERIT, 0);
        }
    }
    let env = user_environment()?;
    let run = |flags: u32| {
        let mut c = std::process::Command::new(app);
        if minimized {
            c.arg(crate::MINIMIZED);
        }
        if let Some(dir) = app.parent() {
            c.current_dir(dir);
        }
        c.env_clear().envs(env.iter().map(|(k, v)| (k, v)));
        c.stdin(std::process::Stdio::null()).stdout(std::process::Stdio::null()).stderr(std::process::Stdio::null());
        c.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | flags).spawn()
    };
    match run(CREATE_BREAKAWAY_FROM_JOB) {
        // The job doesn't let its programs out.
        Err(e) if e.raw_os_error() == Some(ERROR_ACCESS_DENIED as i32) => run(0),
        r => r,
    }
    .map(|_| ())
    .map_err(|e| format!("Pierside couldn't be started: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_and_rules() {
        assert_eq!(sddl("S-1-5-21-1-2-3-1001"), "D:P(A;;GA;;;S-1-5-21-1-2-3-1001)(A;;GA;;;SY)");
        let sid = user_sid().unwrap();
        assert!(sid.starts_with("S-1-"), "{sid}");
        Descriptor::new(&sddl_owned(&sid)).unwrap();
        assert!(Descriptor::new("nonsense").is_err());
    }

    #[test]
    fn nobody_serves() {
        let sid = user_sid().unwrap();
        let name = format!(r"\\.\pipe\pierside_app_none_{}", std::process::id());
        assert_eq!(ask_at(&name, &sid, Command::Status, ANSWER), Ok(None));
    }

    #[test]
    fn the_users_own_environment() {
        std::env::set_var("PIERSIDE_ONLY_HERE", "1");
        let env = user_environment().unwrap();
        let has = |k: &str| env.iter().any(|(n, v)| n.eq_ignore_ascii_case(k) && !v.is_empty());
        assert!(has("PATH") && has("LOCALAPPDATA") && has("SystemRoot"));
        assert!(!has("PIERSIDE_ONLY_HERE"));
    }
}
