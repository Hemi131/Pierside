# Compose projects

Containers started by Docker Compose are grouped into a project row on the Containers page. The row shows how many services are running and has project-wide Start, Stop, Restart and Delete.

## Project view

Click a project to open it:

- **Logs** of all services merged into one stream, ordered by time, each line prefixed with the service name in its own colour. Hide or show services, search, toggle timestamps, download.
- **Services** with their status and actions; click one for the container's details.

## Up, Down and friends

Pierside remembers where each project's Compose files are, separately for each engine, so a project stays listed after `docker compose down` and can be brought up again. Such a project has no containers and shows as **Down** (a project whose containers are only stopped shows as **Exited**). If you'd rather not keep such projects, clear **Keep Compose projects after their containers are removed** in the Containers list's filter menu: Pierside then forgets a project once its containers are gone (a project you opened with **Open compose file** stays until it has been up). The ⋮ menu of a project has:

- **Up** and **Down**: a dialog with the common options (`--build`, `--pull always`, `--force-recreate`, `--remove-orphans`, selected services with `--no-deps`, profiles, env files, extra arguments). It shows the exact command and streams its output. Up always runs detached (`up -d`).
- **Pull and recreate**: pulls newer images and recreates the containers that use them.
- **View configuration**: the resolved Compose file (`docker compose config`).

The options you used last are remembered per project. The ▶ button on a stopped project runs Up with them.

**Open compose file** on the Containers page adds a project that has never been started.

A project keeps the way it was started: if you used `--env-file` or `--project-directory` in a terminal, Pierside's commands use the same files and folder. The env files are in the dialog, where you can change them.

### "Is this your Compose file?"

Pierside learns where a project's files are from the labels Compose puts on its containers. An image can carry such labels too, so Pierside only believes those that didn't come with the image. When it can't be sure, it shows you the file, folder and options and asks once before it reads anything. You see this for:

- projects that were already down when you updated to this version,
- projects from an imported settings file,
- a project that only an image claims to belong to,
- files on another computer: a web or git address, or a network share.

If the file shown isn't yours, cancel, and pick the right one with **Open compose file** (or choose **Forget project**).

## Where the command runs

- **Local engine:** Pierside runs the real `docker compose` on your machine, so builds, relative paths and `.env` files behave as in a terminal. This works in the desktop app (with your own `docker` command) and in the Pierside tab inside Rancher Desktop or Docker Desktop. It is not available in the separate browser window, because a web page may not run commands on your machine.
- **SSH engine:** the command runs on the server, where the files are. The server needs the `docker compose` plugin. This also works in the separate window.

See [What works where](what-works-where.md) for the other differences between the two views and the two kinds of engine.

## If something fails

The dialog shows Compose's own output and explains the usual causes: the Compose file or an env file was moved or deleted, the Compose plugin is missing, or a port is already in use.
