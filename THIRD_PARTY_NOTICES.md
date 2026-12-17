# Third-party notices

Pierside's own code is licensed under Apache-2.0 (see `LICENSE` and `NOTICE`). It uses the third-party components below, **unmodified**. Each keeps its own licence.

**Full licence texts:** in Pierside, open **About → Open-source licenses**. They are also shipped as files:

| Where | Files |
|---|---|
| The image (`ghcr.io/hemi131/pierside`, `…/pierside-extension`) | `/licenses/`: `ui.txt` (web UI), `backend.txt` (Python packages), `backend-native.txt` (libraries compiled into them), `python.txt` (the Python interpreter), `debian.txt` (the base image's Debian packages), `go.txt` (setup helper), plus `LICENSE`, `NOTICE` and this file |
| The desktop app | the `licenses` folder next to the program: `app.txt` (Rust crates), `go.txt` (setup helper), `webview2.txt`, `engine.txt` and `docker-cli.txt` (Windows), `linux-libraries.txt` (AppImage), `LICENSE`, `NOTICE` and this file |

The texts are generated from the packages themselves at build time, including their NOTICE files: `rollup-plugin-license` for the UI, `pip-licenses` for the backend, `cargo about` for the app and for the Rust code inside Python packages. A build fails when a dependency's licence isn't on the allowed list.

**Source code** of the GPL, LGPL and MPL components Pierside distributes is attached to each [GitHub release](https://github.com/Hemi131/Pierside/releases), next to the files that contain them:

| Release asset | Contains the source of |
|---|---|
| `pierside-image-<version>-sources.tar` | the Debian packages of the image's base image, and Python |
| `pierside-appimage-<version>-sources.tar` | the Ubuntu libraries the AppImage bundles, and the AppImage runtime (with libfuse) |
| `pierside-engine-<engine version>-sources.tar` | every Alpine package of Pierside's own engine, with the Go modules and Rust crates compiled into them; also the source of the Docker CLI for Windows (`docker-*`, `docker-cli-compose-*`, `docker-cli-buildx-*`, with their vendored Go modules) |

## Web UI (bundled into the page; the same in the app and both extensions)

| Component | Licence |
|---|---|
| React, React DOM, MUI (`@mui/material`, `@mui/icons-material`), Emotion | MIT |
| Material Icons by Google (the icon shapes in `@mui/icons-material`) | Apache-2.0 |
| xterm.js (`@xterm/xterm` and its fit, search and web-links addons) | MIT |
| CodeMirror 6 (`codemirror`, `@codemirror/*`), the Lezer parsers (`@lezer/*`), `@replit/codemirror-indentation-markers`, `style-mod`, `w3c-keyname`, `crelt` | MIT |
| `@docker/extension-api-client` | Apache-2.0 |
| `@cfworker/json-schema` | MIT |
| Compose specification JSON schema (`compose-spec.json`, https://github.com/compose-spec/compose-spec) | Apache-2.0 |
| `hoist-non-react-statics`, `react-transition-group` | BSD-3-Clause |
| `yaml` | ISC |
| Other transitive dependencies | MIT (listed one by one in `ui.txt`) |

Build-only tools (Vite, TypeScript, …) are not shipped.

## Backend (Python, installed in the image)

| Component | Licence |
|---|---|
| FastAPI, Pydantic, AnyIO, uvloop, watchfiles, h11, httptools, attrs, PyYAML | MIT |
| Starlette, Uvicorn, websockets, click, idna, pycparser, python-dotenv | BSD-3-Clause |
| aiodocker, aiohttp, yarl, multidict, frozenlist, aiosignal, propcache, bcrypt | Apache-2.0 (aiohttp: Apache-2.0 AND MIT) |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| cffi | MIT-0 |
| typing_extensions, aiohappyeyeballs | PSF-2.0 |
| **AsyncSSH** | **EPL-2.0 OR GPL-2.0-or-later.** Pierside uses it under the **Eclipse Public License 2.0**, unmodified. Its source is in the image (`site-packages/asyncssh`) and at https://github.com/ronf/asyncssh |
| Compiled into those packages' wheels: OpenSSL (cryptography), libuv (uvloop), libffi (cffi), LibYAML (PyYAML), llhttp and http-parser (aiohttp, httptools), Rust crates (cryptography, pydantic-core, watchfiles, bcrypt) | Apache-2.0, MIT, BSD, ISC, Unicode-3.0 and others, each in `backend-native.txt` |
| Python itself (CPython) | PSF-2.0 (`python.txt`) |

## Desktop app (Windows, Linux)

| Component | Licence |
|---|---|
| Tauri and its plugins (dialog, notification, opener, updater), wry, tao, and most other crates | MIT OR Apache-2.0 (MIT used) |
| rustls, ring, webpki | ISC, Apache-2.0 |
| ICU4X crates (`icu_*`, `zerovec`, `yoke`, …) | Unicode-3.0 |
| `cssparser`, `selectors`, `dtoa-short`, `option-ext` | **MPL-2.0**, unmodified; each crate's source is linked from `app.txt` (crates.io) |
| brotli, `subtle`, others | BSD-3-Clause, Zlib, CC0-1.0, MIT-0, Unlicense |
| Microsoft Edge WebView2 loader (Windows, linked into the program) | Microsoft's WebView2 SDK licence (BSD-style), in `webview2.txt` |
| **AppImage only:** WebKitGTK, GTK, GLib, Pango, Cairo and other libraries from Ubuntu, with their data files | mostly **LGPL-2.1-or-later**, some MIT / BSD / MPL / GPL. Unmodified and dynamically linked, so you can replace them; `linux-libraries.txt` lists each with its version, Ubuntu source package and copyright file. Their source: `pierside-appimage-<version>-sources.tar`. The `.deb` uses the system's own and bundles none |
| **AppImage only:** the AppImage runtime (with libfuse, LGPL-2.1, linked statically; squashfuse, musl, zstd, zlib) and linuxdeploy's AppRun and GTK hook | MIT, LGPL-2.1, BSD, Zlib; in `linux-libraries.txt`. The runtime's source and build scripts are in the same sources file, so you can build it again with a changed libfuse |
| **Windows:** Pierside's own engine (Alpine Linux with Docker Engine, downloaded when you choose it) | Apache-2.0, GPL, LGPL, MIT, BSD, MPL and others: `engine.txt` lists every package and the Go modules and Rust crates inside them. Source: `pierside-engine-<engine version>-sources.tar` |
| **Windows:** the Docker CLI for terminals (`docker.exe` with the Compose and Buildx plugins; downloaded only on a computer without a `docker` command, see [From your terminal](docs/desktop-app.md#from-your-terminal)) | Apache-2.0; the Go modules inside are Apache-2.0, MIT, BSD, ISC and **MPL-2.0** (HashiCorp modules, filepath-securejoin; unmodified), plus the Go standard library (BSD-3-Clause). Built for Windows from the same source archives as the engine's Alpine packages (`app/engine/windows-cli.sh`). `docker-cli.txt` in the app, and `LICENSES.txt` next to the downloaded programs. Source: `pierside-engine-<engine version>-sources.tar` |

The app also carries the setup helper below as a separate program.

## Setup helper on your computer

`pierside-mcp-setup` (registers the AI access connection with Claude Code or Devin CLI; Rancher Desktop copies it to your computer with the extension, the app ships it next to its program) is Pierside's own code, built with Go. It contains the Go standard library and runtime: BSD-3-Clause (`go.txt`, in the image and in the app).

## Container images

- The image is built on the official `python:3.12-slim` image (Debian). It contains Debian packages under various licences, some of them GPL; `debian.txt` lists each with its copyright file. Their complete source, and Python's, is in `pierside-image-<version>-sources.tar` on each release (and at https://sources.debian.org); each release's notes name the exact base image digest.
- At runtime Pierside may pull `alpine:3.20` for temporary helper containers (for example browsing volumes and server files). The sandbox for AI access scripts is made from Pierside's own image.
- When you scan an image for vulnerabilities, the engine pulls `ghcr.io/aquasecurity/trivy` (Trivy, Apache-2.0, by Aqua Security), and Trivy downloads its vulnerability database. The database is compiled from public advisories (NVD, Linux distributions, GitHub and others), each under its own terms; see https://github.com/aquasecurity/trivy-db. Pierside doesn't include or redistribute either.

## Trademarks

Pierside is not affiliated with, endorsed by, or sponsored by Docker, Inc., SUSE (Rancher) or Microsoft. "Docker", "Docker Desktop", "Rancher", "Rancher Desktop", "Microsoft" and "Windows" are trademarks of their respective owners and are used only to describe compatibility.
