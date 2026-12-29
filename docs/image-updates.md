# Image updates

Pierside shows when a newer image is out for a running container: **Update** appears next to the container's image in the Containers list. On a Compose project row it shows how many of the project's containers have one. A click updates the container or the project.

## How Pierside knows

For each running container, Pierside takes the image name and tag it was created from (`nginx:1.27`, `ghcr.io/owner/app:latest`) and asks that image's registry which image the tag names now. It asks only for the image's digest, without downloading anything (a `HEAD` request for the manifest; Docker Hub doesn't count these against its pull limit). If the registry names a different image from the one the container runs, the container gets **Update**.

**Update** also appears when the newer image is already on the engine, for example after you pulled it, but the container still runs the old one.

- **How often:** each image is checked at most every six hours, whichever engines use it. The engine is also checked again shortly after an image is pulled or a container is started. **Containers → Filters → Check for newer images now** asks again at once.
- **Who asks:** Pierside's backend asks the registries, not the engine. For an SSH engine, the request comes from your computer, not from the server.
- **What is checked:** containers that are running. Pierside's own containers and those of Kubernetes or extensions are left out.
- **What can't be checked:**
  - **Images pinned by digest** (`nginx@sha256:…`). They never change.
  - **Images built or loaded on the engine**, which no registry has.
  - **A registry only the engine can reach.** For example, `localhost:5000` is the engine's own address, not the backend's.

## Private images

When a registry asks for a login, Pierside uses your `docker login` for that registry, as the `docker` command would:

- **Local engine:** from your computer: the docker configuration (`~/.docker/config.json`) and the credential helper it names, such as the Windows Credential Manager, the macOS keychain or Docker Desktop's. In the desktop app on Docker Engine in WSL or on Pierside's own engine, from inside that WSL distribution. This needs a Pierside window open: the backend can't read your computer by itself, so it asks the window.
- **SSH engine:** from the server, as your SSH user: run `docker login` there.

The login is read only when a registry asks for one, kept in memory for up to 30 minutes, and sent only to that registry (and the login address it names, over HTTPS). It is never written anywhere and never given to AI assistants. **Pull & recreate** and the **Pull** dialog use it too.

Over plain HTTP, Pierside sends a login only for the local engine, and only to `localhost` or to a registry that engine lists under `insecure-registries` with the same name as in the image's. If your engine lists only an address range, such as `192.168.0.0/16`, add the registry's name too. A server's login never leaves your computer unencrypted, so update checks and tag lists for a server's private HTTP registry don't work. Pulling from it does, since the server does that itself. A login also isn't sent to another address the registry redirects to.

When it doesn't work, the ⋮ menu's **Update** entry says why: no login for that registry (with the `docker login` command to run), the registry refused it, the registry isn't on HTTPS or redirected to another address, the separate window can't read logins, or **About → Use my docker logins for private registries** is off.

## Updating

- **One container:** click **Update**, or **⋮ → Pull & recreate**. Pierside pulls the newest image of the container's tag and replaces the container with a new one that has the same settings: name, command, environment, ports (also a randomly assigned host port), mounts, networks and labels.
  - **Volumes are kept,** including anonymous ones.
  - **Files changed inside the container itself are lost,** as with any recreate.
  - **If the new container can't be created or started,** the old one is put back as it was. When Pierside ends or loses the engine in the middle, it does that, or finishes the update, as soon as it reaches the engine again.
  - **Containers that share its network** (`--network container:<name>`) are named in the question and recreated after it, and so are containers that share the network of one of those. They keep the image they run. The same goes for containers with a `--link` to it.
  - **A container for another platform** (`--platform`) stays on that platform.
  - **If the pull finds the image unchanged,** nothing is recreated.
  - **What came from the old image** (environment defaults, working directory, command, labels) comes from the new one, unless the container set it itself.
  - **To change a setting while you're at it,** use **⋮ → Edit…** and pick the new tag there: see [Edit and rename containers](edit-containers.md).
- **A container of a Compose project** is updated through Compose: `docker compose up -d --pull always --no-deps <service>`, so the settings in your Compose file stay in charge. If other services use its network (`network_mode: service:<name>`), Pierside names them in the question and has Compose recreate them too, without updating their images. Containers outside the project that use its network must be made again by hand; the question names them. Of the options you saved for **Up**, an update uses only the env files, profiles and `--scale`. Like the other Compose actions, this runs on your computer for the local engine (not in the separate window) and on the server for an SSH engine. See [Compose projects](compose.md).
- **A whole Compose project:** click **Update** on its row, or **⋮ → Pull and recreate**: `docker compose up -d --pull always`.
- **Swarm services** are updated by Swarm itself, not here.

## Alerts

Engines you don't have open can tell you too. On **Engines at a glance**, switch on **Alert on newer images** for an engine. Pierside then checks it every half hour, also while another engine is active, and sends one alert per newer image: when a new version of a tag appears, not again until the next one. The alert is kept in **Notifications** and can be muted like other alerts. See [Alerts and notifications](alerts.md).

## Switching it off

**About → Check registries for newer images** turns the checks off for every engine, including the alerts. **Containers → Filters → Show when a newer image is out** only hides **Update** in the list.
