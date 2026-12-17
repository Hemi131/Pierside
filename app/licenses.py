"""The licence texts bundled with the desktop app (src-tauri/licenses/, bundle.resources).

  python app/licenses.py prepare [--strict]
      Pierside's LICENSE, NOTICE and THIRD_PARTY_NOTICES.md, the crates' licences (cargo about generate,
      src-tauri/about.toml and about.hbs), the Go licence of the setup helper (licenses-extra/go.txt) and,
      on Windows, the WebView2 loader's licence, the package list of Pierside's own engine
      (app/engine/out/engine-licenses.txt, when built) and the licences of the docker CLI it downloads
      for terminals (app/engine/out/cli-licenses.txt, when built). Without cargo-about a placeholder says so,
      unless --strict (CI), which fails instead.
  python app/licenses.py linux-libs <AppImage> [<version>]
      Lists what the AppImage carries besides Pierside's own files: each library and data file with its
      Ubuntu package, version, source package and the package's copyright file, and the AppImage tools
      (runtime, AppRun; licenses-extra/appimage.txt), into src-tauri/licenses/linux-libraries.txt. Run
      on the build machine (Ubuntu, dpkg), then bundle again so the AppImage contains the list.
  python app/licenses.py check <AppImage>
      Fails when the AppImage carries a file its linux-libraries.txt doesn't name.
  python app/licenses.py sources <AppImage> <out.tar>
      The complete source of everything linux-libraries.txt lists: the Ubuntu source packages (with
      their Built-Using; deb-src entries and apt-get update needed, ../backend/deb_sources.py) and the
      AppImage runtime's source at its commit with the libraries its build script downloads (libfuse,
      squashfuse). For the release (pierside-appimage-<version>-sources.tar).
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent
TAURI = APP / "src-tauri"
OUT = TAURI / "licenses"
ROOT = APP.parent
EXTRA = APP / "licenses-extra"
LIBS_FILE = "linux-libraries.txt"

sys.path.insert(0, str(ROOT / "backend"))
import deb_sources  # noqa: E402

# Pierside's own files in the AppImage.
OWN_FILES = {"usr/bin/pierside-app", "usr/bin/pierside-mcp-setup", "Pierside.png"}
OWN_DIRS = ("usr/lib/Pierside/", "usr/share/icons/", "usr/share/applications/")
# The copyright files linuxdeploy copies along with the libraries: the packages' own, listed with them.
COPYRIGHT_DIR = "usr/share/doc/"
# Made by the AppImage tools (licenses-extra/appimage.txt), from no Ubuntu package.
TOOL_FILES = {"AppRun", "AppRun.wrapped", "apprun-hooks/linuxdeploy-plugin-gtk.sh"}
# Caches the bundling tools generate from the listed files (glib-compile-schemas, gdk-pixbuf-query-loaders,
# gio-querymodules, gtk-query-immodules-3.0).
GENERATED = {"gschemas.compiled", "loaders.cache", "giomodule.cache", "immodules.cache"}
RUNTIME_REPO = "https://github.com/AppImage/type2-runtime"


def prepare(strict: bool) -> None:
    OUT.mkdir(exist_ok=True)
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        shutil.copyfile(ROOT / name, OUT / name)
    # The setup helper (bundle.externalBin) is a Go program on every platform.
    shutil.copyfile(EXTRA / "go.txt", OUT / "go.txt")
    if sys.platform == "win32":
        shutil.copyfile(EXTRA / "webview2.txt", OUT / "webview2.txt")
        # Pierside's own engine: the Alpine packages of its rootfs (written and checked by its build,
        # app/engine/licenses.sh). A build that carries the engine's download must carry the list.
        engine = APP / "engine" / "out" / "engine-licenses.txt"
        if engine.is_file():
            shutil.copyfile(engine, OUT / "engine.txt")
        elif strict and os.environ.get("PIERSIDE_ENGINE_URL"):
            sys.exit(f"{engine} is missing (make.ps1 engine-rootfs, or the CI's engine job)")
        # The docker CLI for terminals the app downloads with it (cli_download.rs): written and checked by
        # its build (app/engine/cli-licenses.sh). A build that carries its download must carry the list.
        cli = APP / "engine" / "out" / "cli-licenses.txt"
        if cli.is_file():
            shutil.copyfile(cli, OUT / "docker-cli.txt")
        elif strict and os.environ.get("PIERSIDE_CLI_URL"):
            sys.exit(f"{cli} is missing (make.ps1 engine-cli, or the CI's engine job)")
    target = OUT / "app.txt"
    if shutil.which("cargo-about") is None:
        if strict:
            sys.exit("cargo-about is missing (cargo install --locked cargo-about --features cli)")
        print("warning: cargo-about not installed; licenses/app.txt is a placeholder", file=sys.stderr)
        target.write_text("The crates' licence texts are generated in release builds (cargo about).\n", encoding="utf-8")
        return
    subprocess.run(["cargo", "about", "generate", "--fail", "about.hbs", "-o", str(target)], cwd=TAURI, check=True)
    print(f"{target}: {target.stat().st_size} bytes")


def _extract(appimage: Path, into: Path) -> Path:
    exe = appimage.resolve()
    exe.chmod(exe.stat().st_mode | 0o111)
    subprocess.run([str(exe), "--appimage-extract"], cwd=into, check=True, stdout=subprocess.DEVNULL)
    return into / "squashfs-root"


def _runtime(appimage: Path) -> str:
    """The runtime's commit, from its own --appimage-version ('.../type2-runtime/commit/<sha>')."""
    r = subprocess.run([str(appimage.resolve()), "--appimage-version"], capture_output=True, text=True)
    m = re.search(r"type2-runtime/commit/([0-9a-f]{7,40})", r.stdout + r.stderr)
    if not m:
        sys.exit(f"the AppImage runtime didn't name its commit: {(r.stdout + r.stderr).strip()!r}")
    return m.group(1)


def _contents(root: Path) -> list[str]:
    """Every file the AppImage carries besides Pierside's own (paths relative to its root)."""
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        if rel in OWN_FILES or rel.startswith(OWN_DIRS) or rel.startswith(COPYRIGHT_DIR):
            continue
        out.append(rel)
    return out


_OWNERS: dict[str, str] | None = None


def _dpkg_owner(name: str) -> str | None:
    """The installed package with a file of this name (dpkg's file lists, read once: one `dpkg -S` per
    file takes seconds each)."""
    global _OWNERS
    if _OWNERS is None:
        _OWNERS = {}
        for lst in sorted(Path("/var/lib/dpkg/info").glob("*.list")):
            pkg = lst.stem  # "libgtk-3-0:amd64"
            for path in lst.read_text(encoding="utf-8", errors="replace").splitlines():
                _OWNERS.setdefault(os.path.basename(path), pkg)
    return _OWNERS.get(name)


def _query(pkg: str, fmt: str) -> str:
    return subprocess.run(["dpkg-query", "-W", f"-f={fmt}", pkg], capture_output=True, text=True, check=True).stdout


def _owners(root: Path) -> dict[str, list[str]]:
    """Ubuntu package -> the files of it the AppImage carries; fails on a file of no package that isn't
    one of the AppImage tools' own."""
    owners: dict[str, list[str]] = {}
    unknown = []
    for rel in _contents(root):
        name = rel.rsplit("/", 1)[-1]
        if rel in TOOL_FILES or name in GENERATED:
            continue
        pkg = _dpkg_owner(name)
        if pkg:
            owners.setdefault(pkg, []).append(name)
        else:
            unknown.append(rel)
    if unknown:
        sys.exit("no Ubuntu package found for: " + ", ".join(unknown))
    return owners


def linux_libs(appimage: Path, version: str) -> None:
    commit = _runtime(appimage)
    with tempfile.TemporaryDirectory() as tmp:
        root = _extract(appimage, Path(tmp))
        owners = _owners(root)
        generated = sorted({rel.rsplit("/", 1)[-1] for rel in _contents(root)} & GENERATED)
    distro = subprocess.run(["sh", "-c", ". /etc/os-release && echo $VERSION_CODENAME"], capture_output=True, text=True).stdout.strip()
    sources = f"pierside-appimage-{version}-sources.tar"
    parts = [
        "Libraries and files bundled in Pierside's AppImage (Linux)\n\n"
        f"The AppImage carries these shared libraries and their data files from Ubuntu ({distro}) so that\n"
        "it runs on other distributions. They are used unmodified and linked dynamically: you can replace\n"
        "any of them with your own build (extract the AppImage with --appimage-extract, replace the file,\n"
        "and run AppRun). The complete source of each package (and of the AppImage runtime, below) is in\n"
        f"{sources}, attached to the GitHub release of this version, and also at the\n"
        "Ubuntu link given. Each package's licence terms follow (its /usr/share/doc/<package>/copyright\n"
        "file), then the AppImage tools, and the full licence texts those refer to are at the end.\n"
        f"Generated by the bundling tools from the files listed here: {', '.join(generated) or 'none'}.\n"
        "The .deb bundles none of these.\n",
    ]
    for pkg in sorted(owners):
        name = pkg.split(":")[0]
        pkg_version, source, src_version = _query(pkg, "${Version}\t${source:Package}\t${source:Version}").split("\t")
        copyright = Path("/usr/share/doc") / name / "copyright"
        text = copyright.read_text(encoding="utf-8", errors="replace").strip() if copyright.is_file() else "(no copyright file in the package)"
        parts.append(
            f"{'-' * 78}\n{name} {pkg_version}\n"
            f"Files: {', '.join(sorted(set(owners[pkg])))}\n"
            f"Source: https://launchpad.net/ubuntu/+source/{source}/{src_version}\n\n{text}\n"
        )
    tools = (EXTRA / "appimage.txt").read_text(encoding="utf-8").strip().replace("pierside-appimage-<version>-sources.tar", sources)
    parts.append(f"{'=' * 78}\nAppImage runtime: {RUNTIME_REPO}/commit/{commit}\n\n{tools}\n")
    # Debian copyright files name common licences by path instead of including them.
    common = Path("/usr/share/common-licenses")
    texts = "\n".join(parts)
    for lic in sorted(p for p in common.iterdir() if p.is_file()) if common.is_dir() else []:
        if f"common-licenses/{lic.name}" in texts:
            body = lic.read_text(encoding="utf-8", errors="replace").strip()
            parts.append(f"{'=' * 78}\n{lic}\n\n{body}\n")
    OUT.mkdir(exist_ok=True)
    (OUT / LIBS_FILE).write_text("\n".join(parts), encoding="utf-8")
    print(f"{OUT / LIBS_FILE}: {len(owners)} packages, {sum(map(len, owners.values()))} files, runtime {commit}")


def check(appimage: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = _extract(appimage, Path(tmp))
        lists = list(root.rglob(LIBS_FILE))
        if not lists:
            sys.exit(f"the AppImage has no {LIBS_FILE}")
        listed = lists[0].read_text(encoding="utf-8")
        missing = [rel for rel in _contents(root) if rel.rsplit("/", 1)[-1] not in listed]
    commit = _runtime(appimage)
    if f"type2-runtime/commit/{commit}" not in listed:
        missing.append(f"the runtime {commit}")
    if missing:
        sys.exit(f"bundled but not in {LIBS_FILE}: " + ", ".join(missing))
    print(f"{LIBS_FILE} names every bundled file and the runtime")


def _get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "pierside-licenses"}), timeout=300) as r:
        return r.read()


def _runtime_sources(commit: str, out: Path) -> None:
    """The runtime's source at its commit, and every archive its build script downloads (sha256-checked
    there; checked here against the same sums)."""
    out.mkdir(parents=True, exist_ok=True)
    archive = out / f"type2-runtime-{commit}.tar.gz"
    archive.write_bytes(_get(f"{RUNTIME_REPO}/archive/{commit}.tar.gz"))
    with tarfile.open(archive) as t:
        scripts = [m for m in t.getmembers() if m.name.endswith("scripts/common/install-dependencies.sh")]
        if not scripts:
            sys.exit(f"{archive.name}: no scripts/common/install-dependencies.sh to read the libraries from")
        f = t.extractfile(scripts[0])
        if f is None:
            sys.exit(f"{archive.name}: install-dependencies.sh isn't a file")
        script = f.read().decode()
    sums = dict((f, s) for s, f in re.findall(r'echo\s+"([0-9a-f]{64})\s+(\S+)"', script))
    urls = re.findall(r'wget\s+"?(https://[^"\s]+)"?', script)
    if not urls:
        sys.exit("the runtime's build script downloads nothing: has it changed?")
    for url in urls:
        name = url.rsplit("/", 1)[-1]
        data = _get(url)
        if name in sums and hashlib.sha256(data).hexdigest() != sums[name]:
            sys.exit(f"{name}: sha256 differs from the runtime's build script")
        # A GitHub archive is named by its tag alone (0.5.2.tar.gz): the project goes in front.
        m = re.match(r"https://github\.com/[^/]+/([^/]+)/archive/", url)
        if m:
            name = f"{m.group(1)}-{name}"
        (out / name).write_bytes(data)
        print(f"runtime: {name}", flush=True)


def sources(appimage: Path, out_tar: Path) -> None:
    commit = _runtime(appimage)
    with tempfile.TemporaryDirectory() as tmp:
        root = _extract(appimage, Path(tmp))
        packages = sorted(_owners(root))
        work = Path(tmp) / "sources"
        deb_sources.download(deb_sources.sources_of(packages), work / "ubuntu")
        _runtime_sources(commit, work / "appimage-runtime")
        with tarfile.open(out_tar, "w") as t:
            for p in sorted(work.iterdir()):
                t.add(p, arcname=p.name)
    print(f"{out_tar}: {out_tar.stat().st_size // (1 << 20)} MB")


if __name__ == "__main__":
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "prepare":
        prepare("--strict" in args[1:])
    elif cmd == "linux-libs" and len(args) in (2, 3):
        linux_libs(Path(args[1]), args[2] if len(args) == 3 else "<version>")
    elif cmd == "check" and len(args) == 2:
        check(Path(args[1]))
    elif cmd == "sources" and len(args) == 3:
        sources(Path(args[1]), Path(args[2]))
    else:
        sys.exit(__doc__)
