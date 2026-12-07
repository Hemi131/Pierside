"""Licences of what is compiled into the image's Python packages besides their own code (C libraries,
Rust crates): /licenses/backend-native.txt. pip-licenses (licenses.sh) only sees each package's own licence.

Run in the image build (Dockerfile), stdlib only:
  python native.py check
      Fails when a package with compiled code isn't in native-packages.txt (or one listed there has
      none), when a "vendored" one ships no licence of a vendored library, or a named text is missing.
  python native.py sdists <dir>
      Downloads the sdist of every "rust" package at its installed version from PyPI (sha256 checked)
      into <dir>, with <dir>/list ("<name> <version> <file>" per line) for the native-licenses stage,
      which runs cargo about on each sdist's Cargo.lock into <rust dir>/<name>-<version>.txt.
  python native.py write <rust dir> <out>
      Writes the licence file; fails when a "rust" package has no cargo about output for the version
      installed here.
"""

import hashlib
import json
import re
import sys
import urllib.request
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).resolve().parent
TABLE = HERE / "native-packages.txt"
TEXTS = HERE / "licenses-native"
KINDS = {"own", "vendored", "rust"}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def table() -> dict[str, list[str]]:
    out = {}
    for line in TABLE.read_text(encoding="utf-8").splitlines():
        parts = line.split("#", 1)[0].split()
        if parts:
            out[norm(parts[0])] = parts[1:]
    return out


def compiled() -> dict[str, metadata.Distribution]:
    """Installed distributions that carry compiled code (an ELF shared object)."""
    found = {}
    for dist in metadata.distributions():
        if any(f.name.endswith(".so") or ".so." in f.name for f in dist.files or []):
            found[norm(dist.metadata["Name"])] = dist
    return found


def vendored_licences(dist: metadata.Distribution) -> list[tuple[str, str]]:
    """Licence files the wheel ships for vendored code: dist-info/licenses/<folder>/..."""
    out = []
    for f in dist.files or []:
        parts = f.parts
        if len(parts) > 3 and parts[0].endswith(".dist-info") and parts[1] == "licenses":
            out.append(("/".join(parts[2:]), f.read_text(encoding="utf-8")))
    return sorted(out)


def check() -> None:
    rows, found = table(), compiled()
    errors = []
    for name in sorted(set(found) - set(rows)):
        errors.append(f"{name} has compiled code but isn't in {TABLE.name}: what does its wheel contain?")
    for name in sorted(set(rows) - set(found)):
        errors.append(f"{name} is in {TABLE.name} but isn't installed with compiled code: remove its line")
    for name, kinds in sorted(rows.items()):
        if not kinds:
            errors.append(f"{name}: no entry kind in {TABLE.name}")
        for kind in kinds:
            if kind == "vendored":
                if name in found and not vendored_licences(found[name]):
                    errors.append(f"{name}: marked vendored, but its wheel has no dist-info/licenses/<folder>/ file")
            elif kind not in KINDS and not (TEXTS / f"{kind}.txt").is_file():
                errors.append(f"{name}: {TEXTS.name}/{kind}.txt is missing")
    if errors:
        sys.exit("\n".join(errors))
    print(f"{TABLE.name}: {len(found)} packages with compiled code, all listed")


def sdists(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    found, lines = compiled(), []
    for name, kinds in sorted(table().items()):
        if "rust" not in kinds:
            continue
        version = found[name].version
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as r:
            urls = [u for u in json.load(r)["urls"] if u["packagetype"] == "sdist"]
        if not urls:
            sys.exit(f"{name} {version}: no sdist on PyPI, so no Cargo.lock to read the crates from")
        url = urls[0]
        with urllib.request.urlopen(url["url"], timeout=300) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != url["digests"]["sha256"]:
            sys.exit(f"{url['filename']}: sha256 differs from PyPI's")
        (out / url["filename"]).write_bytes(data)
        lines.append(f"{name} {version} {url['filename']}\n")
    (out / "list").write_text("".join(lines), encoding="utf-8")
    print(f"{out}: {len(lines)} sdists")


def write(rust: Path, out: Path) -> None:
    found = compiled()
    sep = "-" * 78
    parts = [
        "Code compiled into the image's Python packages besides their own\n\n"
        "The packages' own licences are in backend.txt. Their wheels (from PyPI, unmodified) also\n"
        "contain the libraries below, compiled in.\n"
    ]
    for name, kinds in sorted(table().items()):
        if kinds == ["own"]:
            continue
        dist = found[name]
        body = [f"{sep}\n{dist.metadata['Name']} {dist.version}\n"]
        for kind in kinds:
            if kind == "own":
                continue
            if kind == "vendored":
                for path, text in vendored_licences(dist):
                    body.append(f"--- {path} (shipped in the wheel)\n\n{text.strip()}\n")
            elif kind == "rust":
                f = rust / f"{name}-{dist.version}.txt"
                if not f.is_file():
                    sys.exit(f"{f} is missing: the sdists stage saw another version of {name}")
                body.append(f.read_text(encoding="utf-8").strip() + "\n")
            else:
                body.append((TEXTS / f"{kind}.txt").read_text(encoding="utf-8").strip() + "\n")
        parts.append("\n".join(body))
    out.write_text("\n".join(parts), encoding="utf-8")
    print(f"{out}: {out.stat().st_size} bytes")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["check"]:
        check()
    elif len(args) == 2 and args[0] == "sdists":
        sdists(Path(args[1]))
    elif len(args) == 3 and args[0] == "write":
        write(Path(args[1]), Path(args[2]))
    else:
        sys.exit(__doc__)
