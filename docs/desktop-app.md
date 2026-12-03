# Desktop app (Windows, Linux)

The recommended way to run Pierside: a program of its own that works with the Docker engine you already have, whether that's Rancher Desktop, Docker Desktop, or Docker Engine on Linux or in WSL. It has the same features as the [extensions](install.md), in its own window, and it updates itself.

macOS isn't available yet; there, use the [Rancher Desktop](rancher-desktop.md) or [Docker Desktop](docker-desktop.md) extension.

## Requirements

- **Windows 10 or 11** (x64). WebView2 is part of Windows; on older systems the installer adds it.
- **Linux** (x86_64) with WebKitGTK 4.1, which current Ubuntu, Debian, Fedora and openSUSE releases have.
- A running Docker engine with the `docker` command available:
  - Rancher Desktop with **dockerd (moby)** (containerd isn't supported), or
  - Docker Desktop, or
  - Docker Engine on Linux. Your user must be allowed to use it: `sudo usermod -aG docker $USER`, then log out and in, or
  - on Windows, Docker Engine installed in a WSL2 distro (see [Docker Engine in WSL](#docker-engine-in-wsl)). No `docker` command on Windows is needed then.

  Podman isn't supported, even through its Docker-compatible socket. If your docker context or `DOCKER_HOST` points at Podman, the start screen says so.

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

**Starting at sign-in:** switch on **About → Start Pierside when you sign in**. With **Start minimized** (on by default), that start puts the window in the taskbar while it starts the backend; click it there when you need it. On Windows the entry also appears in **Task Manager → Startup apps** (and **Settings → Apps → Startup**), where you can switch it off too. On Linux it is the file `~/.config/autostart/Pierside.desktop`.

**The engine isn't running yet** (for example Pierside starts at sign-in before Rancher Desktop or Docker Desktop): the start screen waits and goes on by itself as soon as the engine answers. When Rancher Desktop or Docker Desktop is installed and serves the current context, it offers a button to start it.

**Another local engine:** **Choose another context** on the start screen (shown while it waits for the engine or after a problem), or **About → Local engine → Change…**, lists your docker contexts and, on Windows, the WSL distros with Docker Engine installed. The choice is Pierside's own: your `docker` command keeps its current context. `DOCKER_HOST`, when set, still wins over any context. Each engine has its own backend with its own settings. With a context chosen in Pierside, the [AI access](ai-access.md) command names it (`docker --context <name> exec …`) so the assistant reaches the same engine. Remote servers don't need a context: add them in Pierside as [SSH engines](remote-engines.md).

### Docker Engine in WSL

On Windows, Pierside can use Docker Engine installed directly in a WSL2 distro (for example `docker-ce` in Ubuntu, without Docker Desktop). Choose the distro under **Docker Engine in WSL** in the list above. Pierside then runs the distro's own `docker` command through `wsl.exe`, so Compose files, `.env` files and registry logins are the distro's. Compose files picked on Windows (`C:\…` or `\\wsl.localhost\<distro>\…`) are handed to it as the distro sees them.

What the distro needs:

- **Docker Engine** with its service started at boot: `systemd=true` under `[boot]` in `/etc/wsl.conf`, or start it yourself (`sudo service docker start`). When it isn't running, the start screen offers **Start Docker in <distro>**.
- **The distro's default user in the `docker` group:** `sudo usermod -aG docker $USER`, then `wsl --terminate <distro>` in Windows.
- **WSL's localhost forwarding**, which is on by default: the app reaches its backend in the distro at `localhost`. If you switched off `localhostForwarding` in `.wslconfig`, switch it on again, or use `networkingMode=mirrored`.

WSL stops a distro a few seconds after the last program using it ends, and its Docker Engine, the backend and your containers stop with it. While Pierside is open it keeps the distro running. After you close the app, the backend runs only as long as something else keeps the distro running (an open WSL terminal, for example); the next start brings it back. Port forwards and [AI access](ai-access.md) work only while it runs.

The [AI access](ai-access.md) command then starts with `wsl.exe -d <distro> --exec docker …`, so an assistant on Windows reaches the same engine. An assistant running inside the distro uses the plain `docker exec …` command instead.

**Your own docker context instead:** if you already reach the distro's engine through a docker context on Windows (`ssh://` to an SSH server in the distro, for example), you can choose that context like any other. Avoid exposing the engine as `tcp://localhost:2375` without TLS: every program on your computer could then control it as root.

## Updating

When a newer release exists, the footer shows **Update available**. In **About**, **Update and restart** downloads the new version, installs it and starts it again. The backend follows on that start, and your settings are kept.

- The **.deb** package doesn't update itself: download and install the new package the same way.
- The check for a newer version can be switched off in **About**. The app then never asks for updates either.

## Uninstalling

- **Windows:** **Settings → Apps → Installed apps → Pierside → Uninstall**. This also removes the start at sign-in.
- **AppImage:** delete the file.
- **.deb:** `sudo apt remove pierside`.

On Linux, switch off **Start Pierside when you sign in** before uninstalling, or delete `~/.config/autostart/Pierside.desktop` afterwards.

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
- **Docker in WSL: Couldn't download … (`docker-credential-…`)**: WSL adds Windows' `PATH` to the distro's, and the distro's `docker` command then finds a credential helper of a Windows program (Rancher Desktop's, for example) that can't run there. Add `appendWindowsPath=false` under `[interop]` in the distro's `/etc/wsl.conf` and run `wsl --terminate <distro>`. Your own `docker pull` in the distro fails the same way until then.
- **Docker in WSL: Pierside's backend doesn't answer**: check that `localhostForwarding` isn't switched off in `.wslconfig` (see [Docker Engine in WSL](#docker-engine-in-wsl)).
- **Couldn't download ghcr.io/hemi131/pierside:…** after an update without internet: **Continue with the installed version** starts the backend you already have; the next start tries the new one again. After an update, the backend image the app no longer uses is removed, unless something else still uses it.
- **Pierside's backend doesn't answer**: the details show the last lines of its log. More with `docker logs pierside-app`.

## Open-source licenses

**About → Open-source licenses** shows the licences of everything the app contains, and of the backend it runs. The same texts are in the `licenses` folder installed with the app.
