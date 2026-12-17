# Edit and rename containers

Change a container's settings without retyping them: **⋮ → Edit…** in the Containers list, the **Edit settings** button on a container's page, or **⋮ → Edit…** next to a service on a Compose project's page. The dialog opens with everything the container has now. Change what you need and save.

## What you can change

- **Name** and **image**: another tag of the same image (**Tags…** lists the registry's tags) or any other image. An image that isn't on the engine yet is pulled first; if the pull fails, nothing is changed.
- **Ports**: host port and container port. Leave the host port empty for a random one; a port that already had a random host port keeps it. The image's exposed ports that aren't published are offered as chips to add.
- **Volumes**: named volumes, folders on the computer or server (bind mounts), read-only or not. Anonymous volumes (the image's `VOLUME`s without a name) are kept; removing one gives the new container a new, empty one.
- **Environment variables**.
- **Restart policy**, **memory limit** (for example `512m` or `2g`) and **CPUs** (for example `1.5`).
- Under **Advanced**: **command**, **entrypoint**, **networks** (with aliases) and **labels**.

Values that come from the image are marked **image**: environment variables and labels you can give another value but not remove, since Docker adds the image's back. An empty command or entrypoint means the image's own. When you switch to another image, everything you didn't change that came from the old image (environment defaults, working directory, command, labels) comes from the new image instead.

Everything you don't see in the dialog, such as capabilities, devices, log settings or the hostname, stays as it is.

## Live or recreated

Before you save, the dialog says what will happen:

- **Applies now without restarting:** restart policy, a memory or CPU limit set or changed, networks added or removed, and the name. The container keeps running and keeps its files.
- **Recreates the container:** anything else. Pierside stops the container, creates a new one with the new settings under the same name, and starts it if the old one was running. Volumes are kept, including anonymous ones, and so are port forwards. Removing a memory or CPU limit also needs a recreate, because Docker can't take a limit away from a running container.

If the new container can't be created or started (for example because a host port is taken), the old one is put back as it was, running if it ran, and the dialog shows why, with your changes still in it.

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
