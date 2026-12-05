"""The licence texts bundled with the desktop app (src-tauri/licenses/, bundle.resources).

  python app/licenses.py prepare [--strict]
      Pierside's LICENSE and NOTICE, the crates' licences (cargo about generate, src-tauri/about.toml
      and about.hbs) and, on Windows, the WebView2 loader's licence and the package list of Pierside's
      own engine (app/engine/out/engine-licenses.txt, when built). Without cargo-about a placeholder
      says so, unless --strict (CI), which fails instead.
  python app/licenses.py linux-libs <AppImage>
      Lists the libraries the AppImage bundles, with their Ubuntu package, version, source package and
      the package's copyright file, into src-tauri/licenses/linux-libraries.txt. Run on the build
      machine (Ubuntu, dpkg), then bundle again so the AppImage contains the list.
  python app/licenses.py check <AppImage>
      Fails when the AppImage bundles a library its linux-libraries.txt doesn't name.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parent
TAURI = APP / "src-tauri"
OUT = TAURI / "licenses"
ROOT = APP.parent
LIBS_FILE = "linux-libraries.txt"


def prepare(strict: bool) -> None:
    OUT.mkdir(exist_ok=True)
    for name in ("LICENSE", "NOTICE"):
        shutil.copyfile(ROOT / name, OUT / name)
    if sys.platform == "win32":
        shutil.copyfile(APP / "licenses-extra" / "webview2.txt", OUT / "webview2.txt")
        # Pierside's own engine: the Alpine packages of its rootfs (written and checked by its build,
        # app/engine/licenses.sh). A build that carries the engine's download must carry the list.
        engine = APP / "engine" / "out" / "engine-licenses.txt"
        if engine.is_file():
            shutil.copyfile(engine, OUT / "engine.txt")
        elif strict and os.environ.get("PIERSIDE_ENGINE_URL"):
            sys.exit(f"{engine} is missing (make.ps1 engine-rootfs, or the CI's engine job)")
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


def _is_elf(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _bundled(root: Path) -> list[Path]:
    """Every ELF file the AppImage carries besides Pierside's own programs (usr/bin)."""
    return sorted(p for p in (root / "usr" / "lib").rglob("*") if p.is_file() and not p.is_symlink() and _is_elf(p))


def _dpkg_owner(name: str) -> str | None:
    r = subprocess.run(["dpkg", "-S", f"*/{name}"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    # "libgtk-3-0:amd64: /usr/lib/x86_64-linux-gnu/libgtk-3.so.0.2404.29"; take an exact basename match.
    for line in r.stdout.splitlines():
        pkg, _, path = line.partition(": ")
        if os.path.basename(path.strip()) == name:
            return pkg.split(",")[0].strip()
    return None


def _query(pkg: str, fmt: str) -> str:
    return subprocess.run(["dpkg-query", "-W", f"-f={fmt}", pkg], capture_output=True, text=True, check=True).stdout


def linux_libs(appimage: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = _extract(appimage, Path(tmp))
        files = _bundled(root)
        owners: dict[str, list[str]] = {}
        unknown = []
        for f in files:
            pkg = _dpkg_owner(f.name)
            if pkg:
                owners.setdefault(pkg, []).append(f.name)
            else:
                unknown.append(str(f.relative_to(root)))
    if unknown:
        sys.exit("no Ubuntu package found for: " + ", ".join(unknown))
    distro = subprocess.run(["sh", "-c", ". /etc/os-release && echo $VERSION_CODENAME"], capture_output=True, text=True).stdout.strip()
    parts = [
        "Libraries bundled in Pierside's AppImage (Linux)\n\n"
        f"The AppImage carries these shared libraries from Ubuntu ({distro}) so that it runs on\n"
        "other distributions. They are used unmodified and linked dynamically: you can replace any\n"
        "of them with your own build (extract the AppImage with --appimage-extract, replace the file,\n"
        "and run AppRun). Each library's complete source is available from Ubuntu at the link given.\n"
        "Each package's licence terms follow (its /usr/share/doc/<package>/copyright file), and the\n"
        "full licence texts those files refer to are at the end. The .deb bundles none of these.\n",
    ]
    for pkg in sorted(owners):
        name = pkg.split(":")[0]
        version, source, src_version = _query(pkg, "${Version}\t${source:Package}\t${source:Version}").split("\t")
        copyright = Path("/usr/share/doc") / name / "copyright"
        text = copyright.read_text(encoding="utf-8", errors="replace").strip() if copyright.is_file() else "(no copyright file in the package)"
        parts.append(
            f"{'-' * 78}\n{name} {version}\n"
            f"Files: {', '.join(sorted(owners[pkg]))}\n"
            f"Source: https://launchpad.net/ubuntu/+source/{source}/{src_version}\n\n{text}\n"
        )
    # Debian copyright files name common licences by path instead of including them.
    common = Path("/usr/share/common-licenses")
    texts = "\n".join(parts)
    for lic in sorted(p for p in common.iterdir() if p.is_file()) if common.is_dir() else []:
        if f"common-licenses/{lic.name}" in texts:
            body = lic.read_text(encoding="utf-8", errors="replace").strip()
            parts.append(f"{'=' * 78}\n{lic}\n\n{body}\n")
    OUT.mkdir(exist_ok=True)
    (OUT / LIBS_FILE).write_text("\n".join(parts), encoding="utf-8")
    print(f"{OUT / LIBS_FILE}: {len(owners)} packages, {sum(map(len, owners.values()))} files")


def check(appimage: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = _extract(appimage, Path(tmp))
        lists = list(root.rglob(LIBS_FILE))
        if not lists:
            sys.exit(f"the AppImage has no {LIBS_FILE}")
        listed = lists[0].read_text(encoding="utf-8")
        missing = [f.name for f in _bundled(root) if f.name not in listed]
    if missing:
        sys.exit(f"bundled but not in {LIBS_FILE}: " + ", ".join(missing))
    print(f"{LIBS_FILE} names every bundled library")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "prepare":
        prepare("--strict" in sys.argv[2:])
    elif cmd in ("linux-libs", "check") and len(sys.argv) == 3:
        (linux_libs if cmd == "linux-libs" else check)(Path(sys.argv[2]))
    else:
        sys.exit(__doc__)
