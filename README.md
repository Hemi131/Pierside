# Pierside

**A desktop for all your Docker engines, on your machine and on your servers over SSH.**

Containers, Compose, Swarm, files, logs and shell, with an MCP server for AI assistants. Familiar if you come from Docker Desktop.

Free and open source (Apache-2.0). No account, no telemetry.

**Website and documentation: [pierside.dev](https://pierside.dev)**

![Pierside in 50 seconds: containers grouped by Compose project, merged logs, editing a file in a container, a shell, vulnerability scanning, switching to a server over SSH and its processes](docs/images/demo.gif)

| Merged Compose logs | Files and code editor |
|---|---|
| ![Logs of all services of a Compose project in one stream](docs/images/compose-logs.png) | ![File browser of a container with a config file open in the editor](docs/images/files-editor.png) |
| **Engines at a glance** | **AI access, with your approval** |
| ![The local engine and a server over SSH side by side](docs/images/engines-glance.png) | ![Pierside asking before an assistant deletes an image](docs/images/ai-approval.png) |

## Get Pierside

Start with no Docker at all, or with the engine you have. Your servers come along either way: every way below has the same features, SSH engines and AI access included.

| | How | Details |
|---|---|---|
| **Desktop app** (recommended) | From the [newest release](https://github.com/Hemi131/Pierside/releases/latest): Windows `Pierside_<version>_x64-setup.exe`, Linux `Pierside_<version>_amd64.AppImage` or `.deb`. Works with Rancher Desktop, Docker Desktop or Docker Engine (on Linux, or in WSL on Windows); no Docker on Windows yet? It can bring its own engine, usable from your terminal too, so you need only WSL 2. Updates itself. | [Desktop app](docs/desktop-app.md) |
| **Rancher Desktop extension** | `rdctl extension install ghcr.io/hemi131/pierside:latest` | [Rancher Desktop](docs/rancher-desktop.md) |
| **Docker Desktop extension** | `docker extension install ghcr.io/hemi131/pierside-extension:latest` | [Docker Desktop](docs/docker-desktop.md) |

Not sure which? See [Choose how to run Pierside](docs/install.md). All three are the same Pierside with the same version number. macOS: the extensions work there; the app isn't available for macOS yet.

## What it does

- **Containers:** live list grouped by Compose project, start/stop/restart/delete (single, project or bulk), port links, CPU usage, port-conflict hints, health checks and alerts for crashing or out-of-memory containers, an **Update** button when a newer image is out, which pulls it and recreates the container with the same settings, and **Edit** to change a container's settings (applied live where Docker can, otherwise by a recreate that keeps its volumes) or rename it.
- **Container details:** live logs with search, timestamps and download; inspect; bind mounts; an interactive shell with your own command palette; a debug shell for containers that have none; a file browser; live stats.
- **Compose:** merged, colour-coded logs of all services; Up, Down, Pull and recreate, and View configuration with the common flags. Projects stay listed after `down`.
- **Files:** browse, find by name, upload, edit, delete and change permissions, in containers and in volumes, also in stopped containers (through a snapshot) and in containers without a shell. The code editor has syntax highlighting, error checking for JSON, YAML and Compose files, a diff of your changes before saving, and VS Code shortcuts.
- **Images:** search Docker Hub and pick a tag, pull with progress (private registries with your `docker login`), tag and push, run with options, inspect layers, prune, copy an image to another engine without a registry.
- **Builds:** build images from a Dockerfile or a bake file with live steps and logs, build again with one click, and see the builds you started from a terminal; on an SSH engine from a folder on the server.
- **Vulnerability scanning:** scan images with Trivy on the engine they're on, without an account and without the image leaving the engine; findings per image and next to each container, with SBOM download.
- **Volumes and networks:** create, inspect, prune; back up a volume to a file, restore it, clone it, or copy it to another engine; connect and disconnect containers.
- **Ports:** forward a container port to `localhost` without recreating the container, including from a remote server.
- **Disk usage:** what takes space, with one-click cleanup.
- **Remote engines:** manage Docker on other machines over SSH, each with a colour so production is hard to miss. For such a server Pierside also browses and edits its files, shows what uses its CPU, memory and disks by process and container (with alerts when it runs short), and what takes its disk space.
- **Swarm:** stacks, services, tasks, nodes, secrets and configs.
- **Terminal:** a Docker console for the local engine, a full shell on SSH engines.
- **AI access:** a built-in MCP server lets an assistant such as Claude Code work with your engines within limits you set, with your approval in Pierside instead of a stored secret. If you allow it, the assistant can also send a short Python script that calls those tools in a sandbox, so a big job takes one step. One click adds a connection to Claude Code or Devin CLI.

## Documentation

Also on [pierside.dev](https://pierside.dev), with search.

- [Choose how to run Pierside](docs/install.md): [desktop app](docs/desktop-app.md), [Rancher Desktop](docs/rancher-desktop.md), [Docker Desktop](docs/docker-desktop.md)
- [Remote engines over SSH](docs/remote-engines.md)
- [What works where: app, extension or separate window; local or SSH engine](docs/what-works-where.md)
- [Compose projects](docs/compose.md)
- [Edit and rename containers](docs/edit-containers.md)
- [Ports and forwarding](docs/ports.md)
- [Files, volumes and the editor](docs/files-and-volumes.md)
- [Pull, tag and push images](docs/images.md)
- [Vulnerability scanning](docs/image-scanning.md)
- [Image updates](docs/image-updates.md)
- [Builds](docs/builds.md)
- [AI access (MCP server)](docs/ai-access.md)
- [Alerts and notifications](docs/alerts.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Building from source](docs/building.md)
- [Changelog](CHANGELOG.md)

## Privacy

Pierside runs entirely on your machine and has no telemetry. An AI assistant only sees what you share with it under [AI access](docs/ai-access.md), which is off until you create a connection. The requests Pierside makes on its own:

- a once-a-day check of this repository's newest release number on GitHub, which sends nothing about your installation and can be switched off (click the version in the footer);
- in the desktop app: pulling its backend image from ghcr.io when it starts a new version, and, after that check found a newer release, downloading the update's description (`latest.json`) and package from GitHub; on Windows, when you choose Pierside's own engine, downloading the engine (and the Docker CLI, if your computer has no `docker` command) from the same GitHub release, again when a new version of the app brings a new one;
- when you scan an image for vulnerabilities: the engine downloads the scanner from ghcr.io and its vulnerability database (at most once a day); and while the Images list or an image's Vulnerabilities tab is open, Pierside asks ghcr.io (at most every 30 minutes) when the newest database was published. See [Vulnerability scanning](docs/image-scanning.md).
- for running containers: Pierside asks the registry of each container's image (Docker Hub, ghcr.io, …) for the newest digest of its tag, without downloading it, at most every six hours per image. This can be switched off in About. See [Image updates](docs/image-updates.md).
- when you search in the Pull dialog: Pierside sends what you typed to Docker Hub's search, and the chosen repository's name to Docker Hub for its tags, without any login.
- when a registry asks for a login: Pierside reads your `docker login` for that registry (on your computer, or on the server for an SSH engine), keeps it in memory and sends it only to that registry. This can be switched off in About.

## About this repository

Pierside is an independent open-source project, not affiliated with Docker, Inc., SUSE or Microsoft. Development happens in a private repository; this one receives the complete source of each release as a single commit. Bug reports and suggestions are welcome as [issues](https://github.com/Hemi131/Pierside/issues).

## License and trademarks

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), and their full licence texts are shown in Pierside under **About → Open-source licenses**.

"Docker", "Docker Desktop", "Rancher", "Rancher Desktop", "Microsoft" and "Windows" are trademarks of their respective owners and are used only to describe compatibility.
