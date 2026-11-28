#!/usr/bin/env bash
# Build Pierside's desktop app on Linux (AppImage and .deb).
#
#   ./app/build-linux.sh            check what's needed, then build
#   ./app/build-linux.sh --deps     also install the build packages (apt, dnf or pacman; asks for sudo)
#   ./app/build-linux.sh --install  also install the built .deb (Debian, Ubuntu)
#   VERSION=2.0.0 ./app/build-linux.sh   build as that release (its backend image, self-updating)
#
# Needs Rust (https://rustup.rs) and Node.js 18 or newer. The setup helper for Claude Code / Devin CLI
# is built with Go if it's installed, otherwise taken from Pierside's published image (needs docker).
set -euo pipefail
cd "$(dirname "$0")/.."

want_deps=0
want_install=0
for arg in "$@"; do
  case "$arg" in
    --deps) want_deps=1 ;;
    --install) want_install=1 ;;
    -h | --help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1m%s\033[0m\n' "$*"; }
missing=()

# ---- build packages (Tauri's Linux prerequisites) ----
if command -v apt-get >/dev/null; then
  pm=apt
  pkgs=(build-essential pkg-config curl file patchelf libwebkit2gtk-4.1-dev libgtk-3-dev librsvg2-dev libssl-dev)
elif command -v dnf >/dev/null; then
  pm=dnf
  pkgs=(gcc gcc-c++ make pkgconf-pkg-config curl file patchelf webkit2gtk4.1-devel gtk3-devel librsvg2-devel openssl-devel)
elif command -v pacman >/dev/null; then
  pm=pacman
  pkgs=(base-devel curl file patchelf webkit2gtk-4.1 gtk3 librsvg openssl)
else
  pm=""
fi

if [ "$want_deps" = 1 ]; then
  case "$pm" in
    apt) say "Installing build packages (apt)"; sudo apt-get update -q && sudo apt-get install -y -q "${pkgs[@]}" ;;
    dnf) say "Installing build packages (dnf)"; sudo dnf install -y "${pkgs[@]}" ;;
    pacman) say "Installing build packages (pacman)"; sudo pacman -S --needed --noconfirm "${pkgs[@]}" ;;
    *) echo "No apt, dnf or pacman here: install the packages from https://v2.tauri.app/start/prerequisites/#linux yourself." >&2 ;;
  esac
fi

command -v make >/dev/null || missing+=("make")
command -v python3 >/dev/null || missing+=("python3")
command -v pkg-config >/dev/null && pkg-config --exists webkit2gtk-4.1 || missing+=("WebKitGTK 4.1 development files")
command -v cargo >/dev/null || missing+=("Rust: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh")
if command -v node >/dev/null; then
  major=$(node -p 'process.versions.node.split(".")[0]')
  [ "$major" -ge 18 ] || missing+=("Node.js 18 or newer (this is $(node --version))")
else
  missing+=("Node.js 18 or newer, with npm")
fi
command -v go >/dev/null || command -v docker >/dev/null || missing+=("Go or docker (for the setup helper)")

if [ "${#missing[@]}" -gt 0 ]; then
  echo "Missing:" >&2
  printf '  - %s\n' "${missing[@]}" >&2
  if [ -n "$pm" ] && [ "$want_deps" = 0 ]; then
    echo "The build packages can be installed with: $0 --deps" >&2
  fi
  exit 1
fi

# ---- build ----
say "Building Pierside (this takes a few minutes the first time)"
make app-build

deb=$(ls -t app/src-tauri/target/release/bundle/deb/*.deb 2>/dev/null | head -1 || true)
appimage=$(ls -t app/src-tauri/target/release/bundle/appimage/*.AppImage 2>/dev/null | head -1 || true)
say "Built:"
[ -n "$appimage" ] && echo "  $appimage"
[ -n "$deb" ] && echo "  $deb"

if [ "$want_install" = 1 ]; then
  if [ -n "$deb" ] && command -v apt-get >/dev/null; then
    say "Installing $deb"
    sudo apt-get install -y "./$deb"
  else
    echo "--install needs apt and the .deb; run the AppImage instead: $appimage" >&2
  fi
else
  echo
  echo "Run it: $appimage"
  if [ -n "${VERSION:-}" ]; then
    echo "This build runs the backend image ghcr.io/hemi131/pierside:$VERSION and updates itself to newer"
    echo "releases (the AppImage; the .deb doesn't). Start it with PIERSIDE_IMAGE=<image> to use another."
  else
    echo "This build runs the backend image ghcr.io/hemi131/pierside:edge; start it with"
    echo "PIERSIDE_IMAGE=<image> to use another. It doesn't update itself."
  fi
fi
