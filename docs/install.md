# Choose how to run Pierside

Pierside comes three ways. All three are the same Pierside, with the same features and version numbers. They differ in what you need and how they update.

| | [Desktop app](desktop-app.md) (recommended) | [Rancher Desktop extension](rancher-desktop.md) | [Docker Desktop extension](docker-desktop.md) |
|---|---|---|---|
| **What it is** | A program of its own for Windows and Linux | A **Pierside** tab inside Rancher Desktop, where Pierside started | A **Pierside** tab inside Docker Desktop |
| **What you need** | Any Docker engine your `docker` command reaches: Rancher Desktop, Docker Desktop, Docker Engine on Linux, or Docker Engine in WSL on Windows (not Podman). On Windows without any of them, only WSL 2: Pierside brings [its own engine](desktop-app.md#piersides-own-engine-windows) | Rancher Desktop 1.23 or newer with **dockerd (moby)**; Windows, macOS or Linux | Docker Desktop with extensions enabled |
| **Install** | Download the installer, AppImage or `.deb` | `rdctl extension install ghcr.io/hemi131/pierside:latest` | `docker extension install ghcr.io/hemi131/pierside-extension:latest` |
| **Updates** | Updates itself: **Update and restart** in About | Three commands, shown in Pierside when a new version is out | One or two commands, shown in Pierside |
| **What differs** | Its own window; Compose and the Docker console use your own `docker` command | **Open in separate window** for a second monitor | No system notifications (alerts show in Pierside's window) |

Not sure? Take the **desktop app**; on Windows without Docker, it sets up an engine for you. If you already live in Rancher Desktop or Docker Desktop and want Pierside right there, take that extension. Several can be installed together: each keeps its own settings (see [Using the app next to an extension](desktop-app.md#using-the-app-next-to-an-extension)).

macOS: the Rancher Desktop and Docker Desktop extensions work there; the desktop app isn't available for macOS yet.

## For all three

### Which version am I running?

The footer shows it (for example `Pierside 2.0.0`). Click it for the About dialog.

### Light or dark

Pierside follows the theme around it: Rancher Desktop's or Docker Desktop's own theme setting inside them, and your computer's light or dark mode in the desktop app and the separate window. To choose one for Pierside alone, click the version in the footer and set **Appearance** to **Light** or **Dark**; **System** follows again. In the desktop app the window's title bar changes with it. The choice is a view setting, so the separate window keeps its own.

### Update check

Once a day Pierside asks GitHub for the newest release number. Nothing about your installation is sent. When a newer release exists, the footer shows **Update available**, with what to do for your installation. To switch the check off, click the version in the footer and turn off **Check for new versions**. In the desktop app this also stops it from looking for updates of itself.

### Which tag?

The extension images, and the backend image the desktop app runs, come with these tags:

| Tag | What you get |
|---|---|
| `latest` | The newest release. |
| `2.0.0`, … | Exactly that release. It never changes. |
| `edge` | The current development build. It can be broken; use it only to try something unreleased. |

The images are published for amd64 and arm64, on ghcr.io and on Docker Hub (`hemi131/pierside`, `hemi131/pierside-extension`).
