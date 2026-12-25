"""Download the complete source of Debian / Ubuntu packages, for a release asset next to the binaries that
carry them (GPL / LGPL: the source from the same place as the binaries).

  python3 deb_sources.py <list> <out dir>
      <list>: one "<source package> <source version>" per line (dpkg-query's ${source:Package}
      ${source:Version}); every file of each source package (.dsc, .orig.tar.*, .debian.tar.* / .diff.gz)
      goes into <out dir>. First `apt-get source --download-only` (needs deb-src entries and apt-get
      update), then the archive's history for a version the mirror no longer has: snapshot.debian.org
      for Debian, Launchpad for Ubuntu. Fails when any package can't be found.
  python3 deb_sources.py --installed <out dir>
      The source packages of everything installed on this system (the image, run in it), with the
      ones its packages name in Built-Using (compiled in statically), apart from the compilers.
  python3 deb_sources.py --check <debian.txt> <out dir>
      Fails unless every source package the image's licence file names (licenses.sh) is in <out dir>.

Used by CI for the image (pierside-image-<version>-sources.tar) and the AppImage's bundled libraries
(app/licenses.py sources). Standard library only: it runs in the image's own Python.
"""

import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path


def _get(url: str, tries: int = 4) -> bytes:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "deb-sources"})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read()
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(5 * (attempt + 1))
    raise AssertionError


def _distro() -> str:
    for line in Path("/etc/os-release").read_text().splitlines():
        if line.startswith("ID="):
            return line[3:].strip('"')
    return ""


# Compilers named in Built-Using: what they link in (Rust's std, GCC's runtime) is under permissive licences or
# GCC's runtime library exception, which ask for no source; rustc's source alone would be several hundred MB.
TOOLCHAINS = ("rustc", "gcc-")


# What the other architecture's busybox in the image was built with (Dockerfile): it isn't installed.
OTHER_BUSYBOX = Path("/opt/pierside/busybox/built-using")


def built_using(field: str) -> set[tuple[str, str]]:
    """Source packages compiled statically into a binary package: 'name (= version), ...'."""
    out = set()
    for part in field.split(","):
        name, _, rest = part.strip().partition(" ")
        version = rest.strip().removeprefix("(=").removesuffix(")").strip()
        if name and version and not name.startswith(TOOLCHAINS):
            out.add((name, version))
    return out


def sources_of(packages: list[str] | None = None) -> list[tuple[str, str]]:
    """The source packages of these installed binary packages (None: all installed), and the ones compiled
    statically into them."""
    fmt = "${source:Package}\t${source:Version}\t${Built-Using}\t${Static-Built-Using}\n"
    out = subprocess.run(
        ["dpkg-query", "-W", f"-f={fmt}", *(packages or [])], capture_output=True, text=True, check=True
    ).stdout
    found = set()
    for line in out.splitlines():
        src, version, built, static = (line.split("\t") + ["", ""])[:4]
        found.add((src, version))
        found |= built_using(built) | built_using(static)
    if packages is None and OTHER_BUSYBOX.is_file():
        found |= built_using(OTHER_BUSYBOX.read_text())
    return sorted(found)


def _apt(src: str, version: str, out: Path) -> bool:
    r = subprocess.run(
        ["apt-get", "source", "--download-only", "-qq", f"{src}={version}"], cwd=out, capture_output=True, text=True
    )
    return r.returncode == 0


def _snapshot(src: str, version: str, out: Path) -> None:
    """snapshot.debian.org keeps every source package Debian ever published."""
    q = urllib.parse.quote
    info = json.loads(_get(f"https://snapshot.debian.org/mr/package/{q(src)}/{q(version)}/srcfiles?fileinfo=1"))
    for h in info["result"]:
        name = info["fileinfo"][h["hash"]][0]["name"]
        data = _get(f"https://snapshot.debian.org/file/{h['hash']}")
        if hashlib.sha1(data).hexdigest() != h["hash"]:
            sys.exit(f"{name}: checksum differs from snapshot.debian.org's")
        (out / name).write_bytes(data)


def _launchpad(src: str, version: str, out: Path) -> None:
    """Launchpad keeps every source package Ubuntu ever published."""
    q = urllib.parse.quote
    found = json.loads(
        _get(
            "https://api.launchpad.net/1.0/ubuntu/+archive/primary?ws.op=getPublishedSources"
            f"&source_name={q(src)}&version={q(version)}&exact_match=true"
        )
    )
    if not found["entries"]:
        sys.exit(f"{src} {version}: not on Launchpad")
    urls = json.loads(_get(found["entries"][0]["self_link"] + "?ws.op=sourceFileUrls"))
    for url in urls:
        (out / urllib.parse.unquote(url.rsplit("/", 1)[1])).write_bytes(_get(url))


def download(packages: list[tuple[str, str]], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    distro = _distro()
    for src, version in packages:
        if _apt(src, version, out):
            how = "apt"
        elif distro == "debian":
            _snapshot(src, version, out)
            how = "snapshot.debian.org"
        elif distro == "ubuntu":
            _launchpad(src, version, out)
            how = "launchpad"
        else:
            sys.exit(f"{src} {version}: apt-get source failed, and no archive history for {distro!r}")
        print(f"{src} {version} ({how})", flush=True)
    lines = "".join(f"{s} {v}\n" for s, v in packages)
    (out / "PACKAGES.txt").write_text(lines, encoding="utf-8")
    print(f"{out}: {len(packages)} source packages")


def missing(licences: str, out: Path) -> list[str]:
    """The source packages debian.txt names ('busybox-static 1:1.37 (source: busybox 1:1.37)', and
    'Built-Using: ...' lines) whose .dsc isn't in this folder. A file's name has no epoch."""
    named = set(re.findall(r"^\S+ \S+ \(source: (\S+) (\S+)\)$", licences, re.M))
    if not named:
        return ["(no package found in the licence file)"]
    for field in re.findall(r"^  built using: (.+)$", licences, re.M):
        named |= built_using(field)
    return [f"{s} {v}" for s, v in sorted(named) if not (out / f"{s}_{v.split(':', 1)[-1]}.dsc").is_file()]


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--installed":
        download(sources_of(), Path(args[1]))
    elif len(args) == 3 and args[0] == "--check":
        gone = missing(Path(args[1]).read_text(encoding="utf-8"), Path(args[2]))
        if gone:
            sys.exit("the image has these, but their source is missing: " + ", ".join(gone))
        print("every source package the image names is there")
    elif len(args) == 2:
        rows = [line.split() for line in Path(args[0]).read_text().splitlines() if line.strip()]
        download(sorted({(r[0], r[1]) for r in rows}), Path(args[1]))
    else:
        sys.exit(__doc__)
