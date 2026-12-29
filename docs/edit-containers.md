# Edit and rename containers

Change a container's settings without retyping them: **⋮ → Edit…** in the Containers list, the **Edit settings** button on a container's page, or **⋮ → Edit…** next to a service on a Compose project's page. The dialog opens with everything the container has now. Change what you need and save.

## What you can change

- **Name** and **image**: another tag of the same image (**Tags…** lists the registry's tags) or any other image. An image that isn't on the engine yet is pulled first; if the pull fails, nothing is changed.
- **Ports**: host port and container port. Leave the host port empty for a random one, or give a range like `8000-8010` for a free one of it; a port that already had a random host port keeps it. The image's exposed ports that aren't published are offered as chips to add.
- **Volumes**: named volumes, folders on the computer or server (bind mounts), read-only or not. Anonymous volumes (the image's `VOLUME`s without a name) are kept; removing one gives the new container a new, empty one.
- **Environment variables**.
- **Restart policy**, **memory limit** (for example `512m` or `2g`) and **CPUs** (for example `1.5`).
- Under **Advanced**: **command**, **entrypoint**, **networks** (with aliases) and **labels**.

Values that come from the image are marked **image**: environment variables and labels you can give another value but not remove, since Docker adds the image's back. An empty command or entrypoint means the image's own; **No entrypoint** runs the command directly although the image has an entrypoint. A command, a variable or a label can have several lines: paste them. When you switch to another image, everything you didn't change that came from the old image (environment defaults, working directory, command, labels) comes from the new image instead.

Everything you don't see in the dialog, such as capabilities, devices, log settings, a fixed MAC address or the hostname, stays as it is. What a mount has besides its path (`z`, a subpath, the size of a tmpfs) is shown under its row and stays when you change the row.

## Live or recreated

Before you save, the dialog says what will happen:

- **Applies now without restarting:** restart policy, a memory or CPU limit set or changed, networks added or removed, and the name. The container keeps running and keeps its files.
- **Recreates the container:** anything else. Pierside stops the container, creates a new one with the new settings under the same name, and starts it if the old one was running. Volumes are kept, including anonymous ones, and so are port forwards. Removing a memory or CPU limit also needs a recreate, because Docker can't take a limit away from a running container.

A running container that was started with `--rm` can't be recreated: Docker deletes it, with its unnamed volumes, as soon as it stops. Changes that apply without a restart still work.

If the new container can't be created or started (for example because a host port is taken), the old one is put back as it was, running if it ran, and the dialog shows why, with your changes still in it. The same goes for a recreate that is cut off, because Pierside ended or lost the engine: as soon as Pierside reaches the engine again, it puts the old container back or finishes the new one, and the notification center says which. A new container that has already run is never deleted; if it has stopped since, both are kept.

### When the image's tag moved

A container keeps running the image it was made from, also after a newer one was pulled or built under the same tag. A recreate takes what the tag means now. When those differ, the dialog says so before you save, and **Keep its image** picks a name for the image the container has.

### Containers in its network

Containers started with `--network container:<name>` (behind a VPN container, for example), or with its PID or IPC namespace, would stop working when it is replaced. The dialog names them, also those that share with one of them, and they are recreated right after it, from the image they run. If one of them has files changed inside it, its old container is kept, stopped, as `<name>-before-edit`. One that was started with `--rm` can't follow; the dialog says so.

## Files inside the container

A recreated container starts from its image again: files changed inside the old container that aren't in a volume are not in the new one. Before a recreate, Pierside lists such files (Docker's list of changes, without volumes and runtime files under `/run`). When there are any, **Keep the old container, stopped, as `<name>-before-edit`** is checked: the old container stays, stopped and with restart policy "no", so you can copy what you need from it (its Files tab works while it's stopped) and delete it later. Uncheck it if you don't need those files.

## Compose containers

A container of a Compose project can be edited too, but the Compose file stays in charge: the next `docker compose up` that recreates the service puts the file's settings back. The dialog says so and links to the project's Compose file. For lasting changes, change the Compose file and run **Compose up**. A kept old container still carries the project's labels, so Compose counts it as a second container of the service: delete it before the next `compose up`.

Swarm task containers can't be edited or renamed here: change the service instead. Pierside's own containers and those of Kubernetes or extensions can't be either.

## Rename

Click the name at the top of a container's page (or the pencil next to it), type the new name and press **Enter**; **Esc** cancels. **⋮ → Rename…** in the lists does the same. The container keeps running, and its port forwards follow the new name. A name uses letters, digits, `_`, `.` and `-`, and must not be taken by another container.

Renaming a Compose container doesn't break the project: Compose finds its containers by their labels. The next time Compose recreates it, it gets its Compose name back.

## AI assistants

An assistant connected through [AI access](ai-access.md) can edit containers the same way, if its connection may create, rename and delete containers. It names only what changes; the rest of the container's settings stay, also environment values the connection doesn't show it. Compose containers are refused unless it is told to go ahead.
