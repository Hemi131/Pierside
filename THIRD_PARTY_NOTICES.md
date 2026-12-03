# Third-party notices

Pierside's own code is licensed under Apache-2.0 (see `LICENSE` and `NOTICE`). It uses the third-party components below, **unmodified**. Each keeps its own licence.

**Full licence texts:** in Pierside, open **About → Open-source licenses**. They are also shipped as files:

| Where | Files |
|---|---|
| The image (`ghcr.io/hemi131/pierside`, `…/pierside-extension`) | `/licenses/`: `ui.txt` (web UI), `backend.txt` (Python packages), `go.txt` (setup helper), plus `LICENSE`, `NOTICE` and this file |
| The desktop app | the `licenses` folder next to the program: `app.txt` (Rust crates), `webview2.txt` (Windows), `linux-libraries.txt` (AppImage), `LICENSE`, `NOTICE` |

The texts are generated from the packages themselves at build time, including their NOTICE files: `rollup-plugin-license` for the UI, `pip-licenses` for the backend, `cargo about` for the app. A build fails when a dependency's licence isn't on the allowed list.

## Web UI (bundled into the page; the same in the app and both extensions)

| Component | Licence |
|---|---|
| React, React DOM, MUI (`@mui/material`, `@mui/icons-material`), Emotion | MIT |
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
| aiodocker, aiohttp, yarl, multidict, frozenlist, aiosignal, propcache | Apache-2.0 (aiohttp: Apache-2.0 AND MIT) |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| cffi | MIT-0 |
| typing_extensions, aiohappyeyeballs | PSF-2.0 |
| **AsyncSSH** | **EPL-2.0 OR GPL-2.0-or-later.** Pierside uses it under the **Eclipse Public License 2.0**, unmodified. Its source is in the image (`site-packages/asyncssh`) and at https://github.com/ronf/asyncssh |

## Desktop app (Windows, Linux)

| Component | Licence |
|---|---|
| Tauri and its plugins (dialog, notification, opener, updater), wry, tao, and most other crates | MIT OR Apache-2.0 (MIT used) |
| rustls, ring, webpki | ISC, Apache-2.0 |
| ICU4X crates (`icu_*`, `zerovec`, `yoke`, …) | Unicode-3.0 |
| `cssparser`, `selectors`, `dtoa-short`, `option-ext` | **MPL-2.0**, unmodified; each crate's source is linked from `app.txt` (crates.io) |
| brotli, `subtle`, others | BSD-3-Clause, Zlib, CC0-1.0, MIT-0, Unlicense |
| Microsoft Edge WebView2 loader (Windows, linked into the program) | Microsoft's WebView2 SDK licence (BSD-style), in `webview2.txt` |
| **AppImage only:** WebKitGTK, GTK, GLib, Pango, Cairo and other libraries from Ubuntu | mostly **LGPL-2.1-or-later**, some MIT / BSD / MPL. Unmodified and dynamically linked, so you can replace them; `linux-libraries.txt` lists each with its version, Ubuntu source package and copyright file. The `.deb` uses the system's own and bundles none |

The app also carries the setup helper below as a separate program.

## Setup helper on your computer

`pierside-mcp-setup` (registers the AI access connection with Claude Code or Devin CLI; Rancher Desktop copies it to your computer with the extension, the app ships it next to its program) is Pierside's own code, built with Go. It contains the Go standard library and runtime: BSD-3-Clause (`go.txt`).

## Container images

- The image is built on the official `python:3.12-slim` image (Debian). It contains Debian packages under various licences, some of them GPL. Their sources are available from Debian (https://sources.debian.org); each release's notes name the exact base image digest.
- At runtime Pierside may pull `alpine:3.20` for temporary helper containers (for example browsing volumes and server files). The sandbox for AI access scripts is made from Pierside's own image.
- When you scan an image for vulnerabilities, the engine pulls `ghcr.io/aquasecurity/trivy` (Trivy, Apache-2.0, by Aqua Security), and Trivy downloads its vulnerability database. The database is compiled from public advisories (NVD, Linux distributions, GitHub and others), each under its own terms; see https://github.com/aquasecurity/trivy-db. Pierside doesn't include or redistribute either.

## Trademarks

Pierside is not affiliated with, endorsed by, or sponsored by Docker, Inc., SUSE (Rancher) or Microsoft. "Docker", "Docker Desktop", "Rancher", "Rancher Desktop", "Microsoft" and "Windows" are trademarks of their respective owners and are used only to describe compatibility.
