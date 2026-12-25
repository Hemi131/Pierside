"""Reconstruct an approximate `docker run` command from container + image inspect data.

It is pasted into a shell, and labels, variables and commands can be anybody's text, so every value is
quoted for the shell it is meant for: a POSIX one (`sh`), or PowerShell on Windows. The PowerShell form
is one line that starts with `& {`, which cmd.exe refuses as a whole instead of running parts of it.
"""

import re
import shlex
from typing import Any

from app.services.docker_client import query_json

_SKIP_LABEL_PREFIXES = ("com.docker.compose.", "org.opencontainers.", "desktop.docker.io/")


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def quote_sh(s: str) -> str:
    """For bash, zsh, ksh, ... Control characters (a terminal acts on them in a paste) as $'\\x1b';
    line breaks and tabs are fine inside plain quotes."""
    if not _CONTROL.search(s.replace("\n", "").replace("\t", "")):
        return shlex.quote(s)
    body = s.replace("\\", "\\\\").replace("'", "\\'")
    return "$'" + _CONTROL.sub(lambda m: "".join(f"\\{b:03o}" for b in m[0].encode()), body) + "'"


def quote_powershell(s: str) -> str:
    """For PowerShell, with $PSNativeCommandArgumentPassing = 'Legacy' (what 5.1 always does): it hands a
    word with its double quotes to the program as it stands, so they are written as Windows programs
    read them."""
    if re.fullmatch(r"(?!-)[A-Za-z0-9_./:=-]+|--?[A-Za-z][A-Za-z-]*", s):
        return s
    return _powershell_string(_windows_word(s))


def _windows_word(s: str) -> str:
    if s and not re.search(r'[\s"]', s) and not _CONTROL.search(s):
        return s
    return '"' + re.sub(r'(\\*)("|$)', lambda m: m[1] * 2 + ('\\"' if m[2] else ""), s) + '"'


def _powershell_splits(s: str) -> bool:
    """Windows PowerShell counts double quotes without knowing \\" and puts its own around a word with a
    space after an even number of them: `x" --privileged "y` would then arrive as several arguments."""
    word = _windows_word(s)
    return any(c.isspace() and word[:i].count('"') % 2 == 0 for i, c in enumerate(word))


def _powershell_line(args: list[str]) -> str:
    """`docker <args>`; as one string, which PowerShell passes on untouched, when a word needs it."""
    if any(_powershell_splits(a) for a in args):
        return "Start-Process -NoNewWindow -Wait docker " + _powershell_string(" ".join(_windows_word(a) for a in args))
    return "docker " + " ".join(quote_powershell(a) for a in args)


def _powershell_string(word: str) -> str:
    """PowerShell takes ‘ ’ ‚ ‛ for ' too: each is doubled. Control characters become [char]N."""
    parts = []
    for text, control in re.findall(rf"([^{_CONTROL.pattern[1:-1]}]*)({_CONTROL.pattern}?)", word):
        if text:
            parts.append("'" + re.sub("['\u2018\u2019\u201a\u201b]", lambda m: m[0] * 2, text) + "'")
        if control:
            parts.append(f"[char]{ord(control)}")
    if len(parts) == 1:
        return parts[0]
    return "(" + "+".join(parts if parts[0].startswith("'") else ["''", *parts]) + ")"


async def docker_run_command(cid: str, query=query_json, redact: bool = False, shell: str = "sh") -> str:
    """`query`: how to ask the engine (the MCP server passes its own engine's client). `redact`:
    environment values become *** (masked before quoting, so a value with spaces is hidden whole). `shell`: "sh" or "powershell"."""
    c = await query(f"containers/{cid}/json")
    cfg: dict[str, Any] = c.get("Config") or {}
    host: dict[str, Any] = c.get("HostConfig") or {}
    try:
        img = await query(f"images/{c.get('Image')}/json")
        icfg = img.get("Config") or {}
    except Exception:
        icfg = {}

    parts = [["run", "-d"]]
    name = (c.get("Name") or "").lstrip("/")
    if name:
        parts.append(["--name", name])

    rp = host.get("RestartPolicy") or {}
    if rp.get("Name") and rp["Name"] != "no":
        v = rp["Name"] + (f":{rp['MaximumRetryCount']}" if rp["Name"] == "on-failure" and rp.get("MaximumRetryCount") else "")
        parts.append(["--restart", v])
    if host.get("AutoRemove"):
        parts.append(["--rm"])
    if host.get("Init"):
        parts.append(["--init"])
    if host.get("Privileged"):
        parts.append(["--privileged"])

    net = host.get("NetworkMode")
    if net and net not in ("default", "bridge"):
        parts.append(["--network", net])
    # `docker run` takes one network: its aliases go with --network-alias, the other networks the
    # container is on become `docker network connect` lines after the command.
    networks = (c.get("NetworkSettings") or {}).get("Networks") or {}
    special = net in ("host", "none") or (net or "").startswith("container:")
    primary = "bridge" if net in (None, "", "default") else net
    own = {name, (c.get("Id") or "")[:12]}  # aliases Docker adds by itself

    def aliases(network: str) -> list[str]:
        if network == "bridge":
            return []  # the default bridge has no aliases
        return [a for a in (networks.get(network) or {}).get("Aliases") or [] if a and a not in own]

    if not special:
        parts += [["--network-alias", a] for a in aliases(primary)]
    connect = [] if special else [n for n in networks if n != primary]

    for cport, bindings in sorted((host.get("PortBindings") or {}).items()):
        port, _, proto = cport.partition("/")
        suffix = "" if proto in ("", "tcp") else f"/{proto}"
        for b in bindings or [{}]:
            hip, hport = b.get("HostIp") or "", b.get("HostPort") or ""
            if ":" in hip:
                hip = f"[{hip}]"  # IPv6
            # ip:hostPort:port, ip::port (any host port), hostPort:port, or port alone
            spec = f"{hip}:{hport}:" if hip else f"{hport}:" if hport else ""
            parts.append(["-p", spec + port + suffix])  # quoted when it has [ ] (IPv6): zsh would glob it

    for m in c.get("Mounts") or []:
        src = m.get("Name") if m.get("Type") == "volume" else m.get("Source")
        if not src:
            continue
        ro = "" if m.get("RW", True) else ":ro"
        parts.append(["-v", f"{src}:{m.get('Destination')}{ro}"])

    image_env = set(icfg.get("Env") or [])
    for e in cfg.get("Env") or []:
        if e not in image_env:
            if redact and "=" in e:
                e = e.partition("=")[0] + "=***"
            parts.append(["-e", e])

    image_labels = icfg.get("Labels") or {}
    for k, v in (cfg.get("Labels") or {}).items():
        if k.startswith(_SKIP_LABEL_PREFIXES) or image_labels.get(k) == v:
            continue
        parts.append(["--label", f"{k}={v}"])

    if cfg.get("User") and cfg.get("User") != icfg.get("User"):
        parts.append(["--user", cfg["User"]])
    if cfg.get("WorkingDir") and cfg.get("WorkingDir") != icfg.get("WorkingDir"):
        parts.append(["-w", cfg["WorkingDir"]])
    if cfg.get("Tty"):
        parts.append(["-t"])
    if cfg.get("OpenStdin"):
        parts.append(["-i"])

    # --entrypoint takes one word: the entrypoint's other words go after the image, before the command.
    # Setting it also drops the image's default command, so then the whole command is written out.
    entry = cfg.get("Entrypoint") or []
    cmd = cfg.get("Cmd") or []
    args: list[str] = []
    if entry != (icfg.get("Entrypoint") or []):
        parts.append(["--entrypoint", entry[0] if entry else ''])
        args = entry[1:] + cmd
    elif cmd and cmd != (icfg.get("Cmd") or []):
        args = cmd

    parts.append([cfg.get("Image") or c.get("Image") or ""])
    if args:
        parts.append(args)

    commands = [parts]
    for network in connect:
        flags = [x for a in aliases(network) for x in ("--alias", a)]
        commands.append([["network", "connect", *flags, network, name or c.get("Id") or ""]])
    if shell == "powershell":
        lines = "; ".join(_powershell_line([word for part in cmdline for word in part]) for cmdline in commands)
        return "& { $PSNativeCommandArgumentPassing = 'Legacy'; " + lines + " }"
    return "\n".join("docker " + " \\\n  ".join(" ".join(map(quote_sh, part)) for part in cmdline) for cmdline in commands)
