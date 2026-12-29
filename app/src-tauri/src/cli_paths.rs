//! Windows folders in what the user's docker CLI asks Pierside's own engine for. The CLI sends a
//! host path as it was typed (`C:\app\data`; Compose makes `./data` one), and a Linux dockerd refuses
//! it. The engine sees Windows' drives under /mnt, so the relay (cli_pipe.rs, cli_http.rs) hands the
//! requests that carry such paths through `rewrite`.

use crate::wsl;
use serde_json::Value;

/// Where the own distro mounts Windows' drives (app/engine/wsl.conf).
const ROOT: &str = "/mnt/";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Create {
    Container,
    Volume,
}

/// Whether a POST to `target` makes a container or a volume (`/v1.52/containers/create?name=x`).
pub fn create(target: &str) -> Option<Create> {
    let path = target.split('?').next().unwrap_or("");
    let mut parts: Vec<&str> = path.split('/').skip(1).collect();
    let version = |p: &str| p.strip_prefix('v').is_some_and(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit() || b == b'.'));
    if parts.first().is_some_and(|p| version(p)) {
        parts.remove(0);
    }
    match parts[..] {
        ["containers", "create"] => Some(Create::Container),
        ["volumes", "create"] => Some(Create::Volume),
        _ => None,
    }
}

/// The body with its Windows host paths as the distro `distro` sees them, or None when there is
/// nothing to change (then the client's own bytes go on). `mounted`: whether the engine has that
/// drive. A path on another one goes on in a form the engine refuses with words that say why
/// (`no_drive`): dockerd would make an empty /mnt/z/... inside the distro instead, and the container
/// would write there; as it was typed, the refusal is only "invalid mode: /d".
pub fn rewrite(what: Create, body: &[u8], distro: &str, mounted: &dyn Fn(char) -> bool) -> Option<Vec<u8>> {
    let mut v: Value = serde_json::from_slice(body).ok()?;
    let path = |p: &str| -> Option<String> {
        let bash = git_bash(p);
        let windows = bash.as_deref().unwrap_or(p);
        if let Some(d) = drive(windows) {
            if !mounted(d) {
                return None;
            }
        }
        Some(wsl::to_linux(windows, distro, ROOT)).filter(|n| n != p)
    };
    let mut changed = false;
    let mut set = |v: Option<&mut Value>, new: &dyn Fn(&str) -> Option<String>| {
        if let Some(v) = v {
            if let Some(n) = v.as_str().and_then(new) {
                *v = Value::String(n);
                changed = true;
            }
        }
    };
    match what {
        Create::Container => {
            let host = v.get_mut("HostConfig")?;
            let mut refused = Vec::new();
            if let Some(binds) = host.get_mut("Binds").and_then(Value::as_array_mut) {
                binds.retain(|b| {
                    let no = b.as_str().and_then(|b| no_drive_bind(b, mounted));
                    let keep = no.is_none();
                    refused.extend(no);
                    keep
                });
            }
            let moved = !refused.is_empty();
            if moved {
                // Only a bind from Mounts has to be there; one from Binds is made.
                match host.get_mut("Mounts").and_then(Value::as_array_mut) {
                    Some(m) => m.extend(refused),
                    None => host["Mounts"] = Value::Array(refused),
                }
            }
            for b in host.get_mut("Binds").and_then(Value::as_array_mut).into_iter().flatten() {
                set(Some(b), &|b| {
                    // <source>:<destination>[:<options>]; a drive's own colon isn't the separator.
                    let from = if drive(b).is_some() { 2 } else { 0 };
                    let at = from + b[from..].find(':')?;
                    Some(format!("{}{}", path(&b[..at])?, &b[at..]))
                });
            }
            for m in host.get_mut("Mounts").and_then(Value::as_array_mut).into_iter().flatten() {
                match m.get("Type").and_then(Value::as_str) {
                    Some("bind") => set(m.get_mut("Source"), &|p| no_drive(p, mounted).or_else(|| path(p))),
                    Some("volume") => {
                        let config = m.pointer_mut("/VolumeOptions/DriverConfig");
                        set(config.and_then(|c| bind_device(c, "Name", "Options")), &path);
                    }
                    _ => {}
                }
            }
            changed |= moved;
        }
        Create::Volume => set(bind_device(&mut v, "Driver", "DriverOpts"), &path),
    }
    changed.then(|| serde_json::to_vec(&v).ok()).flatten()
}

/// A folder on a drive the engine hasn't, as a path that is never there: dockerd's "bind source path does
/// not exist: ..." then says it (verified, 29.10). Not Git Bash's `/z/x`: with no such drive that can be
/// a folder of the engine's own.
fn no_drive(p: &str, mounted: &dyn Fn(char) -> bool) -> Option<String> {
    let d = drive(p).filter(|&d| !mounted(d))?;
    Some(format!("/Pierside's engine doesn't have drive {}: (it has Windows' fixed drives, as they were when it started)", d.to_ascii_uppercase()))
}

/// Such an entry of `Binds`, as a bind of `Mounts`.
fn no_drive_bind(b: &str, mounted: &dyn Fn(char) -> bool) -> Option<Value> {
    let from = if drive(b).is_some() { 2 } else { 0 };
    let at = from + b[from..].find(':')?;
    let source = no_drive(&b[..at], mounted)?;
    let target = b[at + 1..].split(':').next().unwrap_or("");
    Some(serde_json::json!({ "Type": "bind", "Source": source, "Target": target }))
}

/// The folder of a local volume that is a bind mount (`type=none,o=bind,device=C:\x`).
fn bind_device<'a>(v: &'a mut Value, driver: &str, options: &str) -> Option<&'a mut Value> {
    if !matches!(v.get(driver).and_then(Value::as_str), None | Some("") | Some("local")) {
        return None;
    }
    let o = v.get_mut(options)?;
    let bind = o.get("o").and_then(Value::as_str)?.split(',').any(|f| matches!(f.trim(), "bind" | "rbind"));
    if bind { o.get_mut("device") } else { None }
}

/// Git Bash's way to write a Windows path (`/c/x`, `/c`, and `//c/x`, which it leaves alone in arguments)
/// as Windows writes it. dockerd would make an empty folder /c/x inside the distro. One that leaves
/// `/c` again (`/c/../srv`) is a path of the engine.
fn git_bash(p: &str) -> Option<String> {
    let rest = p.strip_prefix("//").or_else(|| p.strip_prefix('/'))?;
    let (drive, rest) = rest.split_once('/').unwrap_or((rest, ""));
    if drive.len() != 1 || !drive.as_bytes()[0].is_ascii_alphabetic() {
        return None;
    }
    let mut depth = 0;
    for part in rest.split('/') {
        depth += match part {
            "" | "." => 0,
            ".." => -1,
            _ => 1,
        };
        if depth < 0 {
            return None;
        }
    }
    Some(format!("{drive}:/{rest}"))
}

/// The drive of an absolute Windows path (`C:\x`, `c:/x`), in lower case.
fn drive(p: &str) -> Option<char> {
    match p.as_bytes() {
        [d, b':', b'\\' | b'/', ..] if d.is_ascii_alphabetic() => Some((*d as char).to_ascii_lowercase()),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn run(what: Create, v: Value) -> Option<Value> {
        rewrite(what, v.to_string().as_bytes(), "pierside-engine", &|d| d != 'z').map(|b| serde_json::from_slice(&b).unwrap())
    }

    fn bind(b: &str) -> Option<String> {
        run(Create::Container, json!({ "HostConfig": { "Binds": [b] } })).map(|v| v["HostConfig"]["Binds"][0].as_str().unwrap().to_string())
    }

    #[test]
    fn which_requests() {
        for t in ["/containers/create", "/v1.52/containers/create", "/v1.52/containers/create?name=a%2Fb&platform=x"] {
            assert_eq!(create(t), Some(Create::Container), "{t}");
        }
        assert_eq!(create("/v1.24/volumes/create"), Some(Create::Volume));
        for t in ["/v1.52/containers/json", "/v1.52/networks/create", "/containers/create/x", "/x/containers/create", "/v/containers/create", "*", ""] {
            assert_eq!(create(t), None, "{t}");
        }
    }

    #[test]
    fn binds() {
        for (from, to) in [
            (r"C:\Users\me\my app:/d", "/mnt/c/Users/me/my app:/d"),
            (r"C:\a\tests:/t:ro", "/mnt/c/a/tests:/t:ro"),
            ("d:/work/x:/d:rw,z", "/mnt/d/work/x:/d:rw,z"),
            (r"C:\:/c", "/mnt/c:/c"),
            (r"C:\a\:/d/", "/mnt/c/a:/d/"),
            (r"C:\žluťoučký kůň:/d", "/mnt/c/žluťoučký kůň:/d"),
            (r"\\wsl.localhost\pierside-engine\srv\x:/d", "/srv/x:/d"),
            (r"C:\..\..\etc:/d", "/mnt/c/etc:/d"),
            ("/c/Users/me/my app:/d:ro", "/mnt/c/Users/me/my app:/d:ro"),
            ("//c/Users/me:/d", "/mnt/c/Users/me:/d"),
            ("/C/a/../b/:/d", "/mnt/c/b:/d"),
            ("/c:/d", "/mnt/c:/d"),
            ("/c/:/d", "/mnt/c:/d"),
        ] {
            assert_eq!(bind(from).as_deref(), Some(to), "{from}");
        }
        for same in ["/srv:/d", "data:/d", "c:/d", "/var/run/docker.sock:/var/run/docker.sock", r"\\nas\share:/d", r"C:\only", "/z/share:/d", "/c/../srv:/d", "/c/a/../../srv:/d", "/cc/x:/d", "/1/x:/d", "///c/x:/d", "/mnt/c/x:/d", "/ž/x:/d", "/:/d", "/ěščřžýáíéúůěščřž:/d", ""] {
            assert_eq!(bind(same), None, "{same}");
        }
        // A drive the engine hasn't: refused with the reason, and the others are as they were.
        let v = run(Create::Container, json!({ "HostConfig": { "Binds": [r"Z:\share:/d:ro", r"C:\a:/a", "data:/v"], "Mounts": null } })).unwrap();
        assert_eq!(v["HostConfig"]["Binds"], json!(["/mnt/c/a:/a", "data:/v"]));
        let m = &v["HostConfig"]["Mounts"];
        assert_eq!((m.as_array().unwrap().len(), &m[0]["Type"], &m[0]["Target"]), (1, &json!("bind"), &json!("/d")));
        assert!(m[0]["Source"].as_str().unwrap().contains("drive Z:"));
        let v = run(Create::Container, json!({ "HostConfig": { "Binds": ["z:/x:/d"], "Mounts": [{ "Type": "tmpfs", "Target": "/t" }] } })).unwrap();
        assert_eq!((v["HostConfig"]["Binds"].clone(), v["HostConfig"]["Mounts"].as_array().unwrap().len()), (json!([]), 2));
    }

    /// RUSTSEC-2026-0650: a label from somebody else's Compose file whose text is JSON in JSON, which
    /// serde_json before 1.0.157 parsed on and on until the stack was full, and the app with it.
    #[test]
    fn a_label_that_is_raw_json() {
        let layer = |inside: &str| {
            let text = format!("{}{inside}{}", "[".repeat(120), "]".repeat(120));
            format!(r#"{{"$serde_json::private::RawValue":"{}"}}"#, text.replace('\\', "\\u005c").replace('"', "\\u0022"))
        };
        let mut label = "1".to_string();
        while label.len() < 50_000 {
            label = layer(&label);
        }
        let body = format!(r#"{{"Labels":{label},"HostConfig":{{"Binds":["C:\\a:/b"]}}}}"#).into_bytes();
        let relay = std::thread::Builder::new().stack_size(2 << 20).spawn(move || rewrite(Create::Container, &body, "pierside-engine", &|_| true));
        relay.unwrap().join().unwrap();
    }

    #[test]
    fn mounts_and_nothing_else() {
        let v = json!({
            "Image": "alpine", "Labels": { "com.docker.compose.project.working_dir": r"C:\app" }, "Cmd": [r"C:\x:/y"],
            "HostConfig": { "Memory": 9007199254740993u64, "Binds": null, "Mounts": [
                { "Type": "bind", "Source": "C:/app/secret.txt", "Target": "/run/secrets/x", "ReadOnly": true },
                { "Type": "bind", "Source": r"Z:\gone", "Target": "/z" },
                { "Type": "volume", "Source": "data", "Target": "/v" },
                { "Type": "volume", "Target": "/w", "VolumeOptions": { "DriverConfig": { "Name": "local", "Options": { "type": "none", "o": "bind,ro", "device": r"C:\w" } } } },
                { "Type": "tmpfs", "Target": "/t" }
            ] }
        });
        let mut want = v.clone();
        want["HostConfig"]["Mounts"][0]["Source"] = json!("/mnt/c/app/secret.txt");
        want["HostConfig"]["Mounts"][1]["Source"] = json!(no_drive("Z:/", &|_| false).unwrap());
        want["HostConfig"]["Mounts"][3]["VolumeOptions"]["DriverConfig"]["Options"]["device"] = json!("/mnt/c/w");
        assert_eq!(run(Create::Container, v), Some(want));
    }

    #[test]
    fn volumes() {
        let v = |driver: Value, o: &str| json!({ "Name": "x", "Driver": driver, "DriverOpts": { "type": "none", "o": o, "device": r"C:\data" } });
        for d in [json!("local"), json!(""), Value::Null] {
            assert_eq!(run(Create::Volume, v(d, "bind")).unwrap()["DriverOpts"]["device"], "/mnt/c/data");
        }
        assert_eq!(run(Create::Volume, v(json!("nfs"), "bind")), None);
        assert_eq!(run(Create::Volume, v(json!("local"), "addr=1.2.3.4,rw")), None);
        assert_eq!(run(Create::Volume, json!({ "Name": "x" })), None);
    }

    #[test]
    fn what_the_engine_should_judge() {
        for bad in ["", "{", "[]", "null", r#"{"HostConfig":7}"#, r#"{"HostConfig":{"Binds":"C:\\a:/b","Mounts":[1,{"Type":"bind"}]}}"#] {
            assert_eq!(rewrite(Create::Container, bad.as_bytes(), "pierside-engine", &|_| true), None, "{bad}");
        }
    }
}
