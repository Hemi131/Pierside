# Building from source

Pierside is one image (the backend and the web UI, used by both extensions and run by the desktop app) and the desktop app around it. You can build either or both.

## Get the source

The newest development state:

```sh
git clone https://github.com/Hemi131/Pierside
cd Pierside
```

A specific release, for example 2.0.0: add `--branch v2.0.0` to the clone, or download the source archive from the release on GitHub. Build it with that version number (see below) so that it behaves like the published release.

## The image (Rancher Desktop and Docker Desktop extensions)

You need only Docker: the web UI, the backend and the setup helper are all built inside the image. Images can be built for amd64 and arm64.

```sh
docker build -t pierside/extension:dev .                                   # a development build
docker build --build-arg VERSION=2.0.0 -t pierside/extension:2.0.0 .       # as release 2.0.0
```

Without `VERSION` the image reports itself as `dev` and never checks for updates. With it, it reports that version and shows **Update available** when a newer release is out.

Install it in Rancher Desktop (dockerd engine):

```sh
rdctl extension install pierside/extension:2.0.0
```

For Docker Desktop (extensions enabled, **Allow only extensions distributed through the Docker Marketplace** off), build the small layer that Docker Desktop needs on top, then install that:

```sh
docker build -f docker-desktop/Dockerfile --build-arg BASE=pierside/extension:2.0.0 -t pierside/pierside-extension:2.0.0 .
docker extension install pierside/pierside-extension:2.0.0
```

Docker Desktop needs the compose file at the image root and Rancher Desktop doesn't want it there, which is why the Docker Desktop image is a separate layer (`docker-desktop/Dockerfile`).

### With the helper scripts

`make` on Linux and macOS, `make.ps1` in PowerShell on Windows. Add `VERSION=2.0.0` (make) or `-Version 2.0.0` (PowerShell) to build as that release.

```sh
./make.ps1 build       # docker build -t pierside/extension:dev .
./make.ps1 install     # build + install in Rancher Desktop
./make.ps1 reinstall   # build + uninstall + install
./make.ps1 logs        # follow the backend's logs
./make.ps1 dev         # UI dev server on http://localhost:3000 (see below)
```

Use `reinstall` after changes: installing a tag that is already installed does nothing in Rancher Desktop.

For Docker Desktop:

```sh
./make.ps1 dd-install     # build in Docker Desktop's engine, then docker-desktop/Dockerfile on top, and install
./make.ps1 dd-reinstall   # the same, updating the installed extension in place
./make.ps1 dd-uninstall   # remove it (also deletes its image from Docker Desktop's engine)
./make.ps1 dd-logs        # follow its backend's logs
./make.ps1 dd-dev         # UI dev server against its backend
```

`dd-logs` and `dd-dev` need **Settings → Extensions → Show Docker Extensions system containers** on, because Docker Desktop otherwise hides the backend container. Use `-DdContext <name>` (Makefile: `DD_CONTEXT=<name>`) if Docker Desktop's context isn't `desktop-linux`.

## Desktop app

The app (`app/`) is a Tauri 2 shell in Rust. It bundles the setup helper for Claude Code and Devin CLI (`host/mcpsetup`, Go).

### Windows

You need:

- Rust: `winget install Rustlang.Rustup`
- Visual Studio's C++ build tools (the "Desktop development with C++" workload)
- Node.js 18 or newer, Python 3, and Docker

```powershell
./make.ps1 build                        # the image; the app's setup helper is copied out of it
./make.ps1 app-build                    # installer in app/src-tauri/target/release/bundle/nsis
./make.ps1 app-build -Version 2.0.0     # the same, as release 2.0.0
./make.ps1 app-dev                      # build the image, then run the app against it
```

### Linux

One script checks what's needed and builds the AppImage and the `.deb`:

```sh
./app/build-linux.sh                        # check, then build
./app/build-linux.sh --deps                 # also install the build packages (apt, dnf or pacman; asks for sudo)
./app/build-linux.sh --install              # also install the built .deb (Debian, Ubuntu)
VERSION=2.0.0 ./app/build-linux.sh          # build as release 2.0.0
```

It needs Rust ([rustup](https://rustup.rs)), Node.js 18 or newer, Python 3, make, the WebKitGTK 4.1 build packages, and Go or Docker for the setup helper. The bundles end up in `app/src-tauri/target/release/bundle/`.

### With make (Linux, macOS)

```sh
make app-build                  # bundles in app/src-tauri/target/release/bundle/ (Linux: AppImage and .deb)
make app-build VERSION=2.0.0    # as release 2.0.0
make app-dev                    # build the image here, then run the app against it
```

`make app-build APP_BUNDLES=deb` picks the bundles. With Go installed, the setup helper is built from source; otherwise it is copied out of the published image of that version (`:edge` without `VERSION`), or `SIDECAR_IMAGE=<image>` names another. macOS isn't supported yet, and building there hasn't been tried.

### Windows installer with Docker only

If you can't install Rust, Node.js or Visual Studio, you can build the Windows installer inside a Linux container instead. You need only Docker, on Windows, Linux or macOS. Use this only when the usual builds above aren't an option: it cross-compiles with [cargo-xwin](https://github.com/rust-cross/cargo-xwin), which Tauri calls experimental.

```powershell
./make.ps1 app-build-docker                   # Windows
./make.ps1 app-build-docker -Version 2.0.0    # as release 2.0.0
```

```sh
make app-build-docker VERSION=2.0.0           # Linux, macOS
```

The installer ends up in `app/src-tauri/target/docker/`. The first build takes a while (around 10 minutes), because it sets up the compilers and downloads Microsoft's C runtime and Windows SDK; by building this way, you accept Microsoft's licence terms for them (see cargo-xwin's README). Later builds reuse Docker's build cache and take a minute or two. The build needs internet access to Docker Hub, crates.io, npm, GitHub and Microsoft's download servers. The setup helper comes from the published image of the same version (`:edge` without a version). The tool versions are pinned in `app/docker/Dockerfile`.

### Which backend a self-built app runs

- **Built as a release** (`-Version 2.0.0` / `VERSION=2.0.0`): it runs that release's backend image, `ghcr.io/hemi131/pierside:2.0.0`, and updates itself to newer releases like the downloaded app (except the `.deb`, which never updates itself).
- **Without a version**: the app is 0.0.0, runs the current development image `ghcr.io/hemi131/pierside:edge`, and never updates itself.
- Either way, `PIERSIDE_IMAGE=<image>` at start-up names another backend image, for example one you built: `PIERSIDE_IMAGE=pierside/extension:2.0.0`.

### Licence texts

The app shows the licences of its components under **About → Open-source licenses**. They are generated during the build by `cargo about`; install it once with `cargo install --locked cargo-about --features cli`. Without it, the build still works, and that list says the texts come with release builds. The published AppImage also lists the system libraries it carries; that list is made by the release build on GitHub only.

## How it is put together

- **UI** (`ui/`): React, TypeScript, Vite, MUI. The desktop app shows it in its window (served by the backend); Rancher Desktop and Docker Desktop load it as the extension's tab.
- **Backend** (`backend/`): Python 3.12, FastAPI, aiodocker. It runs as a container on the engine (the app's `pierside-app`, or the extension's) with the Docker socket mounted and serves the UI's requests, plus WebSockets for logs, stats, events and shells on a localhost port.
- **Packaging**: `Dockerfile` builds the UI, then assembles the image with the backend, `metadata.json`, `docker-compose.yaml` and the licence texts (`/licenses/`).
- **Desktop app** (`app/`): a Tauri 2 shell (Rust) that starts the image as the container `pierside-app` and opens the UI it serves.

## UI dev server

1. Install the extension once; its backend keeps running.
2. `./make.ps1 dev` (or `make dev`) finds the backend's port and starts Vite. It needs Node.js 22 in `ui/` (`npm ci` there first).
3. Open http://localhost:3000/#/containers in a browser.

The UI then talks to the installed backend directly. Features that need the program around the UI (local Compose, the Docker console) are unavailable there.
