# Builds

**Builds**, in the sidebar after Volumes, builds images from a Dockerfile or a bake file, shows each build's steps and log while it runs, and builds again with one click. Builds you start from a terminal (`docker build`, `docker buildx build`, `docker buildx bake`) are listed too, so you can look at their steps and logs in Pierside.

## Build an image

**New build** opens the build dialog:

- **Folder (build context)**: the folder with your Dockerfile and the files it copies. On the local engine, **Browse** opens a folder dialog. On an SSH engine you type the folder's path on the server.
- **Dockerfile**: relative to the folder. Leave it empty for the `Dockerfile` in the folder.
- **Target stage**: for a multi-stage Dockerfile. Pierside lists the stages it finds; leave it empty to build the last one.
- **Image names**: the tags to give the image, such as `myapp:1.2`.
- **Build arguments**: values such as a version. Pierside remembers them for the next build and for **Build again**, and Docker keeps them in the image's history, where anyone who gets the image can read them. So they aren't for passwords or tokens: use a build secret for those (`--secret id=npm,src=.npmrc` under **Extra arguments**, and `RUN --mount=type=secret,id=npm` in the Dockerfile).
- **Platforms** (another CPU than the engine's needs emulation, QEMU, in the engine), **Don't use the build cache** and **Pull newer base images**.
- **Extra arguments** for anything else `docker buildx build` accepts.

The dialog shows the full command, with **Copy command**, before you start. **Build** opens the build's page with its log, which follows the output live. You can leave the page: the build goes on, and the notification center says when it has finished or failed.

## Bake

**Bake…** runs `docker buildx bake` in a folder: pick the bake files (`docker-bake.hcl`, `compose.yaml` and the others bake reads by itself, if you leave them out), the targets or groups (empty: the default group) and **Overrides** (`--set target.key=value`, one per line). Each target appears in the build's steps and images.

## The list and a build's page

Each row shows a build's status, its steps (how many of them came from the cache), how long it took and when it started. **All builds** can be narrowed to the builds started in Pierside.

A build's page has three tabs:

- **Info**: the folder, Dockerfile, target, build arguments, platforms and base images, the images it made (linked to Images) and every step with its time and whether it was cached.
- **Logs**: the build's output, with search. For a build started from a terminal, it is BuildKit's own log.
- **Error**: for a failed build, the step that failed, what the error means and, where it can, what to do (for example the `docker login` command when the registry wants you to log in, or that the platform needs emulation).

**Build again** runs a build started in Pierside again with the same options; **Change options and build** opens the dialog filled in. **Stop the build** cancels a running build. **Delete record** removes a build from the list, also from BuildKit's history.

**Build cache** at the top shows how much space the build cache takes, and **Clear build cache** removes the cache that no build is using at the moment (`docker builder prune --all`). The same is on the Disk usage page.

## Where builds run

The build runs with the docker CLI where your files and registry logins are:

- **Local engine:** on your computer, with your own `docker` and your `docker login`s. This works in the desktop app and in the Rancher Desktop and Docker Desktop tabs, not in the separate window (see [What works where](what-works-where.md)).
- **SSH engine:** on the server, as your SSH user, from a folder on the server and with that user's `docker login`s. Nothing is copied from your computer. You can switch to another engine meanwhile. If the connection to the server is lost, the build shows **Connection lost**: it may still be running there, so look before you start it again.

Pierside builds with the engine's own builder, so the image lands in that engine's image list, even when another builder is selected with `docker buildx use`.

Docker Buildx is needed for the list of builds, for bake and for steps. Docker Desktop, Rancher Desktop and Docker's own packages for Linux include it; Debian's and Ubuntu's `docker.io` package doesn't (install `docker-buildx`). Without it, Pierside builds with plain `docker build` and lists only the builds it started itself.

## History

BuildKit keeps a limited history of recent builds, and drops older ones by itself. Pierside also keeps the last 50 builds it started per engine, with their logs, so their log and **Build again** stay available after BuildKit has dropped them.

Builds aren't available to AI assistants (see [AI access](ai-access.md#what-the-assistant-cant-do)).
