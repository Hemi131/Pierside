# Desktop app (Windows, Linux)

The recommended way to run Pierside: a program of its own that works with the Docker engine you already have, whether that's Rancher Desktop, Docker Desktop, or Docker Engine on Linux. It has the same features as the [extensions](install.md), in its own window, and it updates itself.

macOS isn't available yet; there, use the [Rancher Desktop](rancher-desktop.md) or [Docker Desktop](docker-desktop.md) extension.

## Requirements

- **Windows 10 or 11** (x64). WebView2 is part of Windows; on older systems the installer adds it.
- **Linux** (x86_64) with WebKitGTK 4.1, which current Ubuntu, Debian, Fedora and openSUSE releases have.
- A running Docker engine with the `docker` command available:
  - Rancher Desktop with **dockerd (moby)** (containerd isn't supported), or
  - Docker Desktop, or
  - Docker Engine on Linux. Your user must be allowed to use it: `sudo usermod -aG docker $USER`, then log out and in.

## Install

Download the app from the [newest release](https://github.com/Hemi131/Pierside/releases/latest).

### Windows

Download `Pierside_<version>_x64-setup.exe` and run it. It installs for your user only, without administrator rights, and adds Pierside to the Start menu.

The installer isn't signed with a paid certificate yet. Windows SmartScreen may say it "protected your PC": click **More info**, then **Run anyway**. Updates the app installs itself are signed and checked.

### Linux: AppImage (any distribution)

```sh
chmod +x Pierside_<version>_amd64.AppImage
./Pierside_<version>_amd64.AppImage
```

The AppImage brings the libraries it needs along, so it runs on most distributions.

### Linux: Debian, Ubuntu

```sh
sudo apt install ./Pierside_<version>_amd64.deb
```

The `.deb` uses your system's WebKitGTK and GTK, and installs Pierside into the applications menu.

### Building it yourself

See [Building from source](building.md#desktop-app); on Linux, `./app/build-linux.sh` does it in one step.

## First start: which engine it uses

When it opens, the app:

1. uses the engine your `docker` command uses: `DOCKER_HOST` if set, otherwise the current docker context (`docker context show`), unless you chose another context in Pierside (see below);
2. starts Pierside's backend there as the container **`pierside-app`**, with its settings, engines and SSH keys in the volume **`pierside-app-data`** (the first start downloads the backend image and shows its progress);
3. shows Pierside's window.

The backend keeps running after you close the window, so the next start takes a second. Port forwards and [AI access](ai-access.md) keep working meanwhile. Starting the app a second time brings the open window to the front, and the window opens where and as large as you left it.

**The engine isn't running yet** (for example Pierside starts at login before Rancher Desktop or Docker Desktop): the start screen waits and goes on by itself as soon as the engine answers. When Rancher Desktop or Docker Desktop is installed and serves the current context, it offers a button to start it.

**Another local engine:** **Choose another context** on the start screen (shown while it waits for the engine or after a problem), or **About → Local engine → Change…**, lists your docker contexts. The choice is Pierside's own: your `docker` command keeps its current context. `DOCKER_HOST`, when set, still wins over any context. Each engine has its own backend with its own settings. With a context chosen in Pierside, the [AI access](ai-access.md) command names it (`docker --context <name> exec …`) so the assistant reaches the same engine. Remote servers don't need a context: add them in Pierside as [SSH engines](remote-engines.md).

## Updating

When a newer release exists, the footer shows **Update available**. In **About**, **Update and restart** downloads the new version, installs it and starts it again. The backend follows on that start, and your settings are kept.

- The **.deb** package doesn't update itself: download and install the new package the same way.
- The check for a newer version can be switched off in **About**. The app then never asks for updates either.

## Uninstalling

- **Windows:** **Settings → Apps → Installed apps → Pierside → Uninstall**.
- **AppImage:** delete the file.
- **.deb:** `sudo apt remove pierside`.

The backend container and its settings stay on the engine. To remove them too, stop the backend first, so that it removes its port forwards and helper containers itself:

```sh
docker stop pierside-app
docker rm pierside-app
docker volume rm pierside-app-data
```

## Using the app next to an extension

The app and the extensions can be installed together, on the same engine. Each has its own backend and its own settings: the app's are in `pierside-app-data`, an extension's in its own volume. Engines, SSH keys and AI access connections you add in one don't appear in the other.

## Differences from the extensions

- There is no **Open in separate window**: the app already is one.
- **Compose** commands and the **Docker console** run with your own `docker` command, as in a terminal.
- On a **rootless** Docker engine, the app mounts that engine's own socket. Features that need root on the engine (helpers for files you can't read, for example) say so instead of working.

## Troubleshooting

When the start screen reports a problem, **Copy details** copies everything a bug report needs (the message, the steps so far, the app's version).

- **Waiting for the Docker engine** doesn't end: start the engine (the start screen's button, or Rancher Desktop / Docker Desktop yourself), or **Choose another context**. On Linux with Docker Engine: `sudo systemctl start docker`.
- **Your user may not use the Docker socket** (Linux): add yourself to the `docker` group (`sudo usermod -aG docker $USER`), log out and in again.
- **The Docker engine of context "…" isn't reachable**: the context's settings are wrong or it no longer exists. **Choose another context**, or check `docker context ls`.
- **Couldn't download ghcr.io/hemi131/pierside:…** after an update without internet: **Continue with the installed version** starts the backend you already have; the next start tries the new one again. After an update, the backend image the app no longer uses is removed, unless something else still uses it.
- **Pierside's backend doesn't answer**: the details show the last lines of its log. More with `docker logs pierside-app`.

## Open-source licenses

**About → Open-source licenses** shows the licences of everything the app contains, and of the backend it runs. The same texts are in the `licenses` folder installed with the app.
