# Troubleshooting

The first part applies everywhere; then come the problems of the [desktop app](#desktop-app), the [Rancher Desktop extension](#rancher-desktop-extension) and the [Docker Desktop extension](#docker-desktop-extension).

## Everywhere

### The footer says "Polling"

Live updates use a WebSocket to Pierside's backend on a localhost port. If that connection can't be made, Pierside refreshes every 3 seconds instead; logs, shell and stats may not work. This can happen right after installing while the engine is still starting. Restart the app, or Rancher Desktop or Docker Desktop.

### A container has no shell

Minimal images have no `sh`. The Exec tab offers a **debug shell**: a helper container that shares the container's processes and network, with Pierside's own tools (busybox: `ls`, `ps`, `top`, `vi`, `wget`, `nc` and more). In it, `/` is the container's filesystem, a tmpfs included, and the container's own programs run as you type them. It is removed when you close the session. The Files tab works on such containers too, through the same kind of helper.

A stopped container has no processes to join: its Files tab reads from a snapshot instead, and its Exec tab offers a **snapshot shell** in a copy of it. See [Stopped containers](files-and-volumes.md#stopped-containers).

The helper needs a running container. It can't reach one that shares the host's process namespace (`--pid host`), nor, on some engines, one whose security settings (SELinux, AppArmor, user namespaces) keep containers apart; Pierside then says why.

### Compose actions are greyed out

On the local engine, Compose commands run on your computer, so they work in the desktop app and in the extension's tab, but not in the separate browser window. See [Compose projects](compose.md) and [What works where](what-works-where.md).

### `unknown flag: --ansi` when running Compose on a server

The server has no `docker compose` plugin. Install it on the server.

### "Podman isn't supported"

The engine Pierside reached is Podman, through its Docker-compatible socket. Pierside works with Docker Engine (moby) only: Rancher Desktop with dockerd (moby), Docker Desktop, or Docker Engine on Linux or in WSL. In the desktop app, choose another engine on the start screen (**Choose another engine**) or unset `DOCKER_HOST`. For a server over SSH, switch to another engine in the engine switcher.

### Backend logs

```sh
docker ps --filter label=com.pierside.backend=true
docker logs <container id>
```

The desktop app's backend is the container `pierside-app`: `docker logs pierside-app`. In Docker Desktop, the extension's container is listed only while **Show Docker Extensions system containers** is on.

Include these when you [report a problem](https://github.com/Hemi131/Pierside/issues).

## Desktop app

### The start screen says the engine isn't running

The app uses the engine your `docker` command uses (`DOCKER_HOST`, or the current docker context), unless you chose another one in Pierside. Start that engine, check that `docker info` works in a terminal, then click **Try again**. If it reaches the wrong engine, click **Choose another engine** and pick the right one; this doesn't change your `docker` command's context.

### Windows: Pierside's own engine

If its line on the start screen says WSL isn't installed or not ready, **Install WSL…** runs Microsoft's setup; restart Windows when it suits you, then open Pierside again. If it still says WSL 2 needs virtualization, check **Task Manager → Performance → CPU**: **Virtualization** must say *Enabled*; otherwise switch it on in the computer's BIOS / UEFI (see [New to Docker?](desktop-app.md#new-to-docker-windows)). If it didn't start, or its containers have no internet, see [Desktop app: Troubleshooting](desktop-app.md#troubleshooting). Its limits (client addresses, IPv6, Swarm's port) are in [Pierside's own engine](desktop-app.md#piersides-own-engine-windows).

### Windows: Docker Engine in WSL

Choose the distro under **Docker Engine in WSL** (**Choose another engine** on the start screen, or **About → Local engine → Change…**). If downloads fail with `docker-credential-…`, or the backend doesn't answer, see [Desktop app: Troubleshooting](desktop-app.md#troubleshooting). What the distro needs is in [Docker Engine in WSL](desktop-app.md#docker-engine-in-wsl).

### Windows says it "protected your PC"

The installer isn't signed with a paid certificate yet. Click **More info**, then **Run anyway**. See [Desktop app: Install](desktop-app.md#windows).

### Linux: "permission denied" on the Docker socket

Your user isn't allowed to use Docker Engine yet: `sudo usermod -aG docker $USER`, then log out and in.

## Rancher Desktop extension

### "Engine unavailable" or a message about the container engine

Pierside needs the **dockerd (moby)** engine. Check **Preferences → Container Engine** in Rancher Desktop, and that Rancher Desktop has finished starting.

### Installing didn't give me the new version

Rancher Desktop reuses the image already on your machine. Follow [Update](rancher-desktop.md#update): `docker pull`, uninstall, install.

### `invalid extension metadata` / `422 Unprocessable Entity` when installing

Rancher Desktop could not download the image, usually because of a network or DNS problem, and reports it this way. Download it yourself to see the real error, then install:

```sh
docker pull ghcr.io/hemi131/pierside:latest
rdctl extension install ghcr.io/hemi131/pierside:latest
```

If `docker pull` fails with a timeout, try again in a moment or check your network, VPN or DNS.

### Swarm services aren't reachable on their published port

Rancher Desktop doesn't support Swarm's ingress routing mesh. Publish ports with `mode: host`. Pierside flags ingress ports.

## Docker Desktop extension

### Docker Desktop refuses to install it

Turn off **Allow only extensions distributed through the Docker Marketplace** in **Settings → Extensions**; Pierside isn't in the Marketplace yet. See [Docker Desktop extension](docker-desktop.md#install).

### No desktop notifications

Docker Desktop doesn't let extensions show system notifications. Alerts still appear in Pierside's window; the [desktop app](desktop-app.md) can show them as system notifications.
