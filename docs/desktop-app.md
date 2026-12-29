# Desktop app (Windows, Linux)

The recommended way to run Pierside: a program of its own that works with the Docker engine you already have, whether that's Rancher Desktop, Docker Desktop, or Docker Engine on Linux or in WSL. On Windows it can also bring [its own engine](#piersides-own-engine-windows), so you need nothing else. It has the same features as the [extensions](install.md), in its own window, and it updates itself.

macOS isn't available yet; there, use the [Rancher Desktop](rancher-desktop.md) or [Docker Desktop](docker-desktop.md) extension.

## Requirements

- **Windows 10 or 11** (x64). WebView2 is part of Windows; on older systems the installer adds it.
- **Linux** (x86_64) with WebKitGTK 4.1, which current Ubuntu, Debian, Fedora and openSUSE releases have.
- On Windows, **Pierside's own engine** needs only WSL 2 (see [Pierside's own engine](#piersides-own-engine-windows)). Otherwise:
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

The first time, the app opens with the list of engines (see [Which engine to choose](#which-engine-to-choose)), the usual choice already selected: the docker command's current context, or Pierside's own engine on Windows without Docker. Click **Use this engine**. Until a start has worked once, the list comes first each time. After that, the app:

1. uses the engine your `docker` command uses: `DOCKER_HOST` if set, otherwise the current docker context (`docker context show`), unless you chose another context in Pierside (see below);
2. starts Pierside's backend there as the container **`pierside-app`**, with its settings, engines and SSH keys in the volume **`pierside-app-data`** (the first start downloads the backend image and shows its progress);
3. shows Pierside's window.

The backend keeps running after Pierside ends, so the next start takes a second. Port forwards and [AI access](ai-access.md) keep working meanwhile. The exceptions are [Pierside's own engine](#piersides-own-engine-windows), which stops with the app, and a Docker Engine in a WSL distro, which WSL stops soon after unless something else keeps the distro running: the backend stops with them. To keep it running there, let [Pierside stay in the tray](#closing-the-window-windows). Starting the app a second time brings its window to the front, also from the tray, and the window opens where and as large as you left it.

**Starting at sign-in:** switch on **About → Start Pierside when you sign in**. With **Start minimized** (on by default), that start puts the window in the taskbar (in the tray, if closing keeps Pierside there) while it starts the backend; click it there when you need it. The first start after an update always shows the window. On Windows the entry also appears in **Task Manager → Startup apps** (and **Settings → Apps → Startup**), where you can switch it off too. On Linux it is the file `~/.config/autostart/Pierside.desktop`.

<a id="closing-the-window-windows"></a>
**Closing the window (Windows):** the first time you close it, Pierside asks whether to quit or to keep running in the tray, next to the clock. **About → When I close the window** changes it later.

- **Keep in tray:** only the window goes. Pierside's own engine or your WSL distro keeps running with its containers, and so do port forwards, [AI access](ai-access.md), open terminals and desktop notifications (if you [switched them on](alerts.md)). Click the icon to open the window again; Windows may keep the icon under the **^** next to the clock. **Quit Pierside** in its right-click menu ends it.
- **Quit:** Pierside ends. If it runs on its own engine, the containers are stopped cleanly first; that can take a moment, and if you start Pierside again meanwhile, it comes back when they have stopped.

On Linux, closing the window always quits.

If a file you edited isn't saved or an upload is still running, Pierside asks before it quits. It can't ask when Windows shuts down, and it doesn't for `pierside stop`.

**The engine isn't running yet** (for example Pierside starts at sign-in before Rancher Desktop or Docker Desktop): the start screen waits and goes on by itself as soon as the engine answers. When Rancher Desktop or Docker Desktop is installed and serves the current context, it offers a button to start it.

**No Docker on Windows yet:** the list selects **Pierside's engine**; see [New to Docker?](#new-to-docker-windows). If the docker command goes missing later, the list opens by itself again.

**The start screen** shows which engine the start uses (for example "on Rancher Desktop · context rancher-desktop") and what it is doing, with a progress bar while it downloads. When Pierside's backend is already running, it opens the window without showing the start screen at all. A step that takes longer than usual says how long it has taken, why that may be and, while it waits for the backend, offers **Show backend logs**. When an engine on another computer (an `ssh://` or `tcp://` context) can't be reached, the start screen tries again by itself after 10, 20, 40 and then every 60 seconds; **Stop retrying** ends that. When a start at sign-in fails or keeps waiting with the window minimized, a desktop notification says so. Keys: **Enter** clicks the main button (**Use this engine**, **Try again**), **Esc** closes the list of engines, and a double-click on an engine in the list uses it.

**Another local engine:** **Change** next to the engine on the start screen (at any time, also while it starts), **Choose another engine** (shown while it waits for the engine or after a problem), or **About → Local engine → Change…**, lists your docker contexts and, on Windows, Pierside's own engine and the WSL distros with Docker Engine installed. The choice is Pierside's own: your `docker` command keeps its current context. `DOCKER_HOST`, when set, still wins over any context. Each engine has its own backend with its own settings. With a context chosen in Pierside, the [AI access](ai-access.md) command names it (`docker --context <name> exec …`) so the assistant reaches the same engine. Remote servers don't need a context: add them in Pierside as [SSH engines](remote-engines.md).

### Which engine to choose

The start screen's list (the first screen at the first start; later **Choose another engine**, or **About → Local engine → Change…**) puts the two usual choices first, under **Recommended**. Each docker context is checked as the list opens: a green dot with the engine's version when it answers, grey when it isn't running, red with the error when it fails.

| You have | Choose | What you get |
|---|---|---|
| Docker Desktop or Rancher Desktop (dockerd) | **The docker command's current context** | Pierside on the engine you already use, with all your containers, images and volumes. It follows `docker context use` at the next start; an open window stays on the engine it shows. |
| Linux with Docker Engine | **The docker command's current context** | The same, on your system's Docker Engine. |
| Windows without Docker Desktop or Rancher Desktop, or you'd like Pierside to have its own engine | **Pierside's engine** | A Docker engine just for Pierside, set up by Pierside and running while it runs. See [Pierside's own engine](#piersides-own-engine-windows). |
| Docker Engine you installed yourself in a WSL distro (Ubuntu with `docker-ce`, for example) | That distro under **Docker Engine in WSL** | Pierside on that distro's engine. See [Docker Engine in WSL](#docker-engine-in-wsl). |
| Several docker contexts, and Pierside should stay on one of them | That context by its name under **Docker contexts** (the current one is listed there too) | Pierside stays on it, whatever `docker context use` says later. |
| Servers you reach over SSH | Any of the above for the local engine | Add the servers in Pierside as [SSH engines](remote-engines.md) and switch between them in Pierside. Don't choose an `ssh://` context here: Pierside's backend would have to run on the server, where the app can't open its page, so the app refuses and creates nothing there. |

Not sure? On Windows with Docker Desktop or Rancher Desktop, keep **the docker command's current context**. On Windows with neither, take **Pierside's engine**.

Each engine has its own backend with its own settings (SSH engines, AI access connections), so switching to another one later starts with empty settings there; switching back finds the old ones again. Pierside's engine can run next to Docker Desktop or Rancher Desktop, but Pierside uses one local engine at a time.

### New to Docker? (Windows)

You don't need to install Docker first. Pierside sets up a Docker engine of its own.

**What your computer needs:**

- Windows 10 version 22H2 or Windows 11, with current updates. Any edition works, Home included.
- **Hyper-V is not needed.** The engine runs in WSL 2 (Windows Subsystem for Linux), which uses Windows' *Virtual Machine Platform*. Pierside can switch that on for you.
- **Virtualization switched on in the computer's firmware.** To check, open **Task Manager → Performance → CPU** and look for **Virtualization: Enabled**. If it says *Disabled*, switch it on in the BIOS / UEFI settings, where it is usually called *Intel Virtualization Technology* (VT-x), *AMD-V* or *SVM*; see [Microsoft's guide](https://aka.ms/enablevirtualization). Most computers from the last ten years have it on already.
- About 110 MB to download (about 50 MB more for the `docker` command, if your computer has none), plus disk space for the images you use.

**Steps:**

1. [Install the app](#windows) and start it.
2. The start screen opens the list of engines with **Pierside's engine** selected.
3. If its line says WSL isn't installed, click **Install WSL…** and allow it when Windows asks. When Windows needs a restart, restart it, then open Pierside again; **Pierside's engine** is still selected.
4. Click **Use this engine**. Pierside downloads its engine, starts it and opens its window. Next time this takes a few seconds.

**Your first container:** in **Images**, click **Pull** and enter `nginx`, then **Run** it with a port such as `8080`. In **Containers**, click the port to open the page in your browser. The **Terminal** at the bottom of Pierside's window is a Docker console where `docker` commands work. In Windows' own terminal they work too, as `docker --context pierside ps`, or as a plain `docker ps` once you let Pierside switch your terminal to its engine (see [From your terminal](#from-your-terminal)).

If your organization manages the computer, WSL may be switched off by its policy; the engine's line then says so (see below).

### Pierside's own engine (Windows)

On Windows, Pierside can bring its own Docker engine: a small WSL 2 distro called `pierside-engine` (Alpine Linux with Docker Engine, Compose and Buildx), used only by Pierside. You don't need Docker Desktop, Rancher Desktop or a `docker` command on Windows. Choose **Pierside's engine** at the top of the list (**Choose another engine** on the start screen, or **About → Local engine → Change…**), then **Use this engine**.

- **Choosing it the first time downloads it** (about 110 MB, from the same GitHub release as the app, checked against a checksum the app carries) and sets it up with `wsl --import`, without administrator rights. The start screen shows the progress.
- **It runs while Pierside runs,** also [in the tray](#closing-the-window-windows). Quitting Pierside stops its containers cleanly, as `docker stop` would, and gives each one the time it asks for (`stop_grace_period`, `--stop-timeout`), up to 5 minutes; when Windows shuts down, there are only about 20 seconds; containers with a restart policy come back at the next start. The backend and port forwards also stop with it.
- **Your data** (images, containers, volumes) is in the distro's disk, `%LOCALAPPDATA%\dev.pierside.desktop\engine\distro\ext4.vhdx`. The disk grows as you use it and doesn't shrink by itself when you delete things: **Settings → Disk** compacts it (see [Engine settings](#engine-settings)).
- **Updates** come with the app: when a new app version brings a new engine version, the next start downloads it and updates the engine in place. Containers, images and volumes stay. If the download fails, Pierside starts the engine you have, says so in **About**, and tries again at the next start. An update that was cut off is finished at the next start.
- **About → Pierside's engine** shows its version, how much disk it uses and whether its network rules are in place. **Settings…** changes the engine's Docker settings, its address range and its disk (see [Engine settings](#engine-settings)). **Remove…** deletes the engine with all its containers, images and volumes. Pierside's own settings live on the engine too (the volume `pierside-app-data`: SSH engines and their keys, AI access connections, scan results), so they go with it; the backends on your other engines keep theirs.
- **Compose, the Docker console and the AI access command** use the engine's own `docker` command (through `wsl.exe -d pierside-engine`), as with [Docker Engine in WSL](#docker-engine-in-wsl). Files on your Windows drives appear in it under `/mnt/c/…`.
- **Your own terminal** can use the engine too, as Docker Desktop's: `docker --context pierside ps` (see [From your terminal](#from-your-terminal)).

**If WSL isn't installed** or not ready, the engine's line says why. When Microsoft's own setup can fix it, **Install WSL…** runs `wsl --install --no-distribution` (Windows asks for permission first). Windows may then need a restart: do it when it suits you, Pierside never restarts your computer. If virtualization is switched off in the computer's firmware (BIOS / UEFI), or your organization's policy turns WSL off, the line explains that and links to Microsoft's help; Pierside can't change either.

**How it differs from Docker Desktop's engine.** All WSL 2 distros share one network, so the engine keeps out of the way of other engines in WSL (Docker Desktop's, Rancher Desktop's, your own): it uses its own bridge `pierside0` and its own firewall rules instead of Docker's, and its own address range (a `10.x.0.0/16` not used by your VPN or network, chosen at the first start and then kept). This means:

- Containers on different Docker networks can't reach each other, also when a network has an address range of its own (`subnet:` in a Compose file), `--internal` networks have no way out, and containers of other engines in WSL can't reach Pierside's, nor the other way round. If another program deletes the engine's firewall rules, the engine puts them back within 30 seconds, and About says when it did.
- Containers reach every network that WSL itself reaches: with WSL's usual networking what Windows reaches, with `networkingMode=mirrored` also a VPN or a second network card.
- A program in a container sees connections to a published port as coming from the engine itself, not from the real client's address.
- Published ports go through Docker's userland proxy, including UDP; publishing a large range of ports costs a process per port.
- IPv6 works only between containers of a network made with it, not to the internet, and `--icc=false` on a network has no effect.
- **Swarm**: Pierside creates the Swarm with data path port 4790, because UDP port 4789 is often already taken in WSL. With `docker swarm init` of your own, add `--data-path-port 4790`.
- WSL's memory limit (`memory=` in `%USERPROFILE%\.wslconfig`) applies to all WSL distros together. Pierside doesn't change that file; **Settings → Resources** shows what it sets.

#### Engine settings

**About → Pierside's engine → Settings…** has four tabs (the fourth, **Terminal**, is described in [From your terminal](#from-your-terminal)). When Pierside runs on the engine, applying a change restarts the engine: its containers stop and start again by their restart policies, and Pierside shows its start screen until the engine is back, then says how it went. When Pierside uses another engine, changes are saved and apply the next time the engine starts.

- **Docker daemon:** the engine's own `daemon.json`. The form covers registry mirrors (used for Docker Hub images only), insecure registries (a host with its port, or a network such as `10.0.0.0/8`), the log driver, and the size and number of log files kept. A new log driver or log limit applies to containers created afterwards. **Edit as JSON** shows the whole file for any other Docker setting. Pierside and then Docker check the settings before anything restarts. If the engine still doesn't start with them, the settings before are put back and Pierside tells you why. **Reset to defaults** empties the file. Pierside sets a few settings itself, because the engine's network rules depend on them, so they can't be in the file: `iptables`, `ip6tables`, `bridge`, `bip`, `fixed-cidr`, `default-address-pools`, `labels`, `shutdown-timeout`, `hosts` and `pidfile`. It also refuses `userland-proxy`, `userland-proxy-path`, `ip-forward`, `live-restore` and `data-root`: with them, Pierside's own page or a clean stop wouldn't work, or your containers would seem gone. The file survives engine updates. If the engine runs with new settings but Pierside doesn't open, the start screen offers **Put the earlier settings back**.
- **Address pool:** the range the engine's networks get their addresses from, a private `a.b.0.0/16`. Change it when it clashes with a network you need, such as a VPN that came later. Pierside refuses a range your computer already reaches. It changes the range only while the engine runs and has no networks of its own besides `bridge`, `host` and `none`, because existing networks keep their old addresses; remove them first. Containers on the default network get new addresses when they start.
- **Disk:** how large the engine's disk is on Windows and how much of it the engine uses. **Compact disk** gives the free space back to Windows. It can clear the build cache and remove untagged images and stopped containers first (while Pierside uses the engine). Then it stops the engine and runs Windows' own `diskpart` on the disk, which needs administrator rights, so Windows asks for permission. Compacting a large disk can take a few minutes. If WSL still has the disk open, nothing is compacted and Pierside says so; **Shut down WSL first** then helps, but it also stops every other WSL distro, Docker Desktop's and Rancher Desktop's included, with their containers.
- **Resources:** the memory, processors and swap the engine has. WSL sets these for all its distros together, in the `[wsl2]` section of `%USERPROFILE%\.wslconfig`, so Pierside shows them and doesn't change them. **Open .wslconfig** opens the file in Notepad; without the file, the tab says how to create one. A change takes effect after `wsl --shutdown`, which stops every WSL distro.

#### From your terminal

While Pierside runs on its own engine, the `docker` command in any terminal can use the engine too, through the docker context `pierside`:

```
docker --context pierside ps
docker --context pierside compose up -d
```

- **Pierside sets this up by itself** the first time it runs on the engine: it creates the context `pierside` and serves the engine's connection on the named pipe `\\.\pipe\pierside_engine`, which only your Windows user can open. It never changes your terminal's current context on its own: it asks once, with **Switch now** (runs `docker context use pierside`, so a plain `docker ps` uses the engine) or **Not now**. `docker context use default` goes back. If you install a newer version by hand, its installer may remove the version before it together with the context; your terminal is then back on Docker's default, and Pierside asks once more.
- **Without a `docker` command on Windows**, Pierside downloads the Docker CLI with Compose and Buildx (about 50 MB, from the same GitHub release as the app, the same versions as in the engine, checked against a checksum the app carries) into `%LOCALAPPDATA%\dev.pierside.desktop\docker-cli` and adds that folder to the end of your user `PATH`; open a new terminal to use it. Compose and Buildx are registered in `%USERPROFILE%\.docker\config.json` (`cliPluginsExtraDirs`) only while no other Compose is installed, so a Docker Desktop or Rancher Desktop you install later keeps its own. When a new app version brings a new engine, the CLI is updated with it. A `docker` you already have is used as it is.
- **It works only while Pierside runs on its own engine.** When Pierside has ended or uses another engine, the context leads to a name nobody serves (`pierside_engine_off_…`), so no other program can take the engine's place, and `docker --context pierside …` says it can't connect, like Docker Desktop's context while Docker Desktop isn't running. If your terminal's current context is `pierside`, Pierside's own start still finds its engine.
- **Folders of your Windows drives** can be mounted as you'd write them: `-v C:\Users\me\app:/app`, `./data` in a Compose file, or `/c/Users/me/app` as in Git Bash. Because of the last one, a folder of the engine itself that is called `/c` (or another drive's letter) can't be mounted from a terminal. Only drives that were there when the engine started work: not network drives, nor a USB drive plugged in later. In Git Bash, set `MSYS_NO_PATHCONV=1` before a command with a path inside the container, or Git Bash changes that one too.
- **`DOCKER_HOST`**, when set, wins over every context: the terminal then ignores `pierside`.
- **Settings → Terminal** shows all of this and switches it off: that removes the context (only if it is still Pierside's; a context of yours called `pierside` is never touched) and stops serving the pipe. A downloaded CLI stays until you uninstall Pierside.

<a id="pierside-command"></a>
### The pierside command (Windows)

The installer adds the command `pierside`, which starts, stops and checks the app from a terminal or a script. Open a new terminal after installing or updating to use it. If you take its folder out of your `PATH`, updates leave it out.

```
pierside start --wait
docker --context pierside compose up -d
pierside stop
```

- **`pierside start`** starts Pierside, or brings its window to the front if it already runs. After a failed start it tries again. **`--minimized`** starts it in the taskbar (in the tray, if closing keeps Pierside there). **`--wait`** returns only when the engine can be used and shows meanwhile what the start is doing; it waits up to 10 minutes, or as long as **`--timeout <seconds>`** says.
- **`pierside stop`** quits Pierside, as **Quit Pierside** in the tray does but without asking about unsaved changes, and returns when it has ended. If it runs on its own engine, that stops all containers on it. On another engine, such as Rancher Desktop's, your containers keep running; in a [WSL distro](#docker-engine-in-wsl), WSL may stop them soon after.
- **`pierside status`** shows whether Pierside runs, which engine it uses and what went wrong if it couldn't start. **`--json`** prints the same for scripts.
- **Exit codes:** 0 done, 1 failed, 2 wrong usage, 3 not running, 4 not ready yet (`status`, or `--wait` ran out of time).
- **It doesn't change which engine `docker` uses.** On Pierside's own engine, add `--context pierside`, or make that context your terminal's current one (see [From your terminal](#from-your-terminal)).
- **Which engine Pierside uses** is your choice in the app, as when you start it from the Start menu: a `DOCKER_HOST` or `DOCKER_CONTEXT` set only in that terminal doesn't count. If no engine was chosen yet, `--wait` opens the window for that and ends with an error.
- Only your own Windows user can control your Pierside this way.

### Docker Engine in WSL

On Windows, Pierside can use Docker Engine installed directly in a WSL2 distro (for example `docker-ce` in Ubuntu, without Docker Desktop). Choose the distro under **Docker Engine in WSL** in the list above. Pierside then runs the distro's own `docker` command through `wsl.exe`, so Compose files, `.env` files and registry logins are the distro's. Compose files picked on Windows (`C:\…` or `\\wsl.localhost\<distro>\…`) are handed to it as the distro sees them.

What the distro needs:

- **Docker Engine** with its service started at boot: `systemd=true` under `[boot]` in `/etc/wsl.conf`, or start it yourself (`sudo service docker start`). When it isn't running, the start screen offers **Start Docker in <distro>**.
- **The distro's default user in the `docker` group:** `sudo usermod -aG docker $USER`, then `wsl --terminate <distro>` in Windows.
- **WSL's localhost forwarding**, which is on by default: the app reaches its backend in the distro at `localhost`. If you switched off `localhostForwarding` in `.wslconfig`, switch it on again, or use `networkingMode=mirrored`.

WSL stops a distro a few seconds after the last program using it ends, and its Docker Engine, the backend and your containers stop with it. While Pierside runs, also [in the tray](#closing-the-window-windows), it keeps the distro running. After you quit it, the backend runs only as long as something else keeps the distro running (an open WSL terminal, for example); the next start brings it back. Port forwards and [AI access](ai-access.md) work only while it runs.

The [AI access](ai-access.md) command then starts with `wsl.exe -d <distro> --exec docker …`, so an assistant on Windows reaches the same engine. An assistant running inside the distro uses the plain `docker exec …` command instead.

**Your own docker context instead:** if you already reach the distro's engine through a docker context on Windows (`ssh://` to an SSH server in the distro, for example), you can choose that context like any other. Avoid exposing the engine as `tcp://localhost:2375` without TLS: every program on your computer could then control it as root.

## Updating

When a newer release exists, the footer shows **Update available**. In **About**, **Update and restart** downloads the new version, installs it and starts it again. The backend follows on that start, and your settings are kept. Compose runs, builds and shells under way end, and on Pierside's own engine your containers stop until the new version has started. Afterwards the notification center says so once, and About links to what's new in your version.

- The **.deb** package doesn't update itself: download and install the new package the same way.
- The check for a newer version can be switched off in **About**. The app then never asks for updates either.

## Uninstalling

- **Windows:** **Settings → Apps → Installed apps → Pierside → Uninstall**. This also removes the start at sign-in. If Pierside's own engine is installed, the uninstaller asks whether to remove it too, with all its containers, images and volumes (with **Delete the application data** ticked, it is removed without asking). An update never removes it. To remove it later: `wsl --unregister pierside-engine`. Uninstalling also removes the `pierside` command, the docker context `pierside`, the Docker CLI Pierside downloaded and its entries in your `PATH` and `.docker\config.json`; an update keeps them.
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

- **Waiting for the Docker engine** doesn't end: start the engine (the start screen's button, or Rancher Desktop / Docker Desktop yourself), or **Choose another engine**. On Linux with Docker Engine: `sudo systemctl start docker`.
- **Your user may not use the Docker socket** (Linux): add yourself to the `docker` group (`sudo usermod -aG docker $USER`), log out and in again.
- **The Docker engine of context "…" isn't reachable**: the context's settings are wrong or it no longer exists. **Choose another engine**, or check `docker context ls`.
- **Docker in WSL: Couldn't download … (`docker-credential-…`)**: WSL adds Windows' `PATH` to the distro's, and the distro's `docker` command then finds a credential helper of a Windows program (Rancher Desktop's, for example) that can't run there. Add `appendWindowsPath=false` under `[interop]` in the distro's `/etc/wsl.conf` and run `wsl --terminate <distro>`. Your own `docker pull` in the distro fails the same way until then.
- **Pierside's engine: WSL isn't installed / needs the Virtual Machine Platform**: see [Pierside's own engine](#piersides-own-engine-windows). After **Install WSL…** and a restart, choose the engine again.
- **Pierside's engine didn't start**: the details show what it said. Its own log: `wsl -d pierside-engine cat /var/log/pierside-engine.log` (older lines are in `pierside-engine.log.1`). Containers without internet while published ports work: another program removed the engine's firewall rules; they come back within 30 seconds (About shows it).
- **Another container is named "pierside-app"**: Pierside needs this name for its backend and found a container it didn't make. It leaves that one alone: rename it (`docker rename pierside-app another-name`) or remove it, then try again.
- **Another program answers on the port of Pierside's backend**: a program on this computer listens on the port Docker chose, and other ports were taken too. Pierside sent it nothing. Find it with `netstat -ano` (Windows) or `ss -ltnp` (Linux), end it, then try again.
- **Docker in WSL: Pierside's backend doesn't answer**: check that `localhostForwarding` isn't switched off in `.wslconfig` (see [Docker Engine in WSL](#docker-engine-in-wsl)).
- **Pierside's settings file was damaged**: this can happen after a power cut. Pierside uses the copy it keeps and tells you. When there is no copy, the list of engines opens: choose the one you used before, and everything on it is there again. The damaged file stays as `settings.json.damaged` in the app's settings folder.
- **Pierside's engine is still being installed**: an earlier installation hasn't ended. Wait a minute, then try again; if it stays like this, restart the computer.
- **Couldn't download ghcr.io/hemi131/pierside:…** after an update without internet: **Continue with the installed version** starts the backend you already have; the next start tries the new one again. After an update, the backend image the app no longer uses is removed, unless something else still uses it. If it says that the registry no longer has this version, install the [newest version](install.md): your settings are kept.
- **Pierside's backend doesn't answer**: the details show the last lines of its log. More with `docker logs pierside-app`.

## Open-source licenses

**About → Open-source licenses** shows the licences of everything the app contains, and of the backend it runs. The same texts are in the `licenses` folder installed with the app.
