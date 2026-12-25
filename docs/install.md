# Choose how to run Pierside

Pierside comes three ways. All three are the same Pierside, with the same features and version numbers. They differ in what you need and how they update.

| | [Desktop app](desktop-app.md) (recommended) | [Rancher Desktop extension](rancher-desktop.md) | [Docker Desktop extension](docker-desktop.md) |
|---|---|---|---|
| **What it is** | A program of its own for Windows and Linux | A **Pierside** tab inside Rancher Desktop, where Pierside started | A **Pierside** tab inside Docker Desktop |
| **What you need** | Any Docker engine your `docker` command reaches: Rancher Desktop, Docker Desktop, Docker Engine on Linux, or Docker Engine in WSL on Windows (not Podman). On Windows without any of them, only WSL 2: Pierside brings [its own engine](desktop-app.md#piersides-own-engine-windows) | Rancher Desktop 1.23 or newer with **dockerd (moby)**; Windows, macOS or Linux | Docker Desktop with extensions enabled |
| **Install** | Download the installer, AppImage or `.deb` | `rdctl extension install ghcr.io/hemi131/pierside:latest` | `docker extension install ghcr.io/hemi131/pierside-extension:latest` |
| **Updates** | Updates itself: **Update and restart** in About | Three commands, shown in Pierside when a new version is out | One or two commands, shown in Pierside |
| **What differs** | Its own window; Compose and the Docker console use your own `docker` command | **Open in separate window** for a second monitor | No system notifications (alerts show in Pierside's window) |

Not sure? Start where you are:

- **No Docker yet** (Windows): the **desktop app** sets up an engine of its own, with the `docker` command for your terminal. Nothing else to install.
- **You already have an engine**: the **desktop app** works with it. If you live in Rancher Desktop, the **Rancher Desktop extension** puts Pierside right there.
- **Just trying it**: the **Docker Desktop extension**, without switching anything.

Whichever way you start, your [servers over SSH](remote-engines.md), [AI access](ai-access.md) and everything else come along. Several can be installed together: each keeps its own settings (see [Using the app next to an extension](desktop-app.md#using-the-app-next-to-an-extension)).

macOS: the Rancher Desktop and Docker Desktop extensions work there; the desktop app isn't available for macOS yet.

## For all three

### Which version am I running?

The footer shows it (for example `Pierside 2.0.0`). Click it for the About dialog.

### Light or dark

Pierside follows the theme around it: Rancher Desktop's or Docker Desktop's own theme setting inside them, and your computer's light or dark mode in the desktop app and the separate window. To choose one for Pierside alone, click the version in the footer and set **Appearance** to **Light** or **Dark**; **System** follows again. In the desktop app the window's title bar changes with it. The choice is a view setting, so the separate window keeps its own.

### Update check

Once a day Pierside asks GitHub for the newest release number. Nothing about your installation is sent. When a newer release exists, the footer shows **Update available**, with what to do for your installation. To switch the check off, click the version in the footer and turn off **Check for new versions**. In the desktop app this also stops it from looking for updates of itself.

### Move your settings

Each Pierside keeps its settings on its own: the desktop app, each extension, and the app on each local engine (choosing another engine starts a new backend there). To take them along, click the version in the footer, then **Your settings → Export…** in one Pierside and **Import…** in the other.

- **What can go along:** SSH engines, AI access connections, terminal commands, remembered Compose projects, alerts and Engines at a glance, the scanner source, the update and registry login switches, and, if you tick them, Server files and root terminal permissions, port forwards and the view's own choices (columns, filters, appearance). The Docker console's history and the last build's options never go along: they can hold passwords. Scan results, build history and notifications stay where they are.
- **Keys and passwords** go along only if you tick **Include SSH keys and passwords**, encrypted with a password you choose; the import asks for it. Anyone with the file and the password can log in to your servers, so keep it safe. Without them, the Engines page shows **Sign in…** next to each imported engine: give its key or password there, and Pierside checks it against the server's host key it already knows. A password or passphrase Pierside keeps only until it restarts (**Remember** unticked, see [Where credentials are stored](remote-engines.md#where-credentials-are-stored)) is never in the file: sign in to that engine after importing. Imported passwords and passphrases are saved.
- **SSH engines are shown with address and fingerprint** before they are imported. A file with keys and passwords proves both: if either was changed after the export, Pierside refuses the file, so nobody can redirect your logins to another server. When nothing proves them (a file without keys and passwords, one made by Pierside 2.7.2 or older, or an import without the password), compare them with what you know of your servers and tick that you did.
- **AI access connections** keep their ids, so assistants already set up still find them, but not their trust periods. A connection using a token needs a new token. They arrive with the permissions in the file, switched on if they were, so the import warns about those that can do a lot (everything on an engine, host folders, changes without asking). If you replace one that is already here, it shows what the file's one allows on top, and running assistants must ask you again.
- **The import** shows what the file holds and what it would change; **Show** lists every connection, command, Compose project and scanner source in full. Import only files you know the origin of. Imported Compose projects are [asked about once](compose.md#is-this-your-compose-file) before their first use. Nothing is deleted; where the file and this Pierside differ, such as a command with the same name, you choose which to keep. An SSH engine already there (same server, port and user) is kept as it is, and the file's settings for it are applied to it. Settings for the file's local engine go to this local engine. Pierside reloads when the import is done.

A Pierside with nothing set up yet offers the import on its Engines page.

### Which tag?

The extension images, and the backend image the desktop app runs, come with these tags:

| Tag | What you get |
|---|---|
| `latest` | The newest release. |
| `2.0.0`, … | Exactly that release. It never changes. |
| `edge` | The current development build. It can be broken; use it only to try something unreleased. |

The images are published for amd64 and arm64, on ghcr.io and on Docker Hub (`hemi131/pierside`, `hemi131/pierside-extension`).
