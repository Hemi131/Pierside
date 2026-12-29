# AI access (MCP server)

Pierside can let an AI assistant such as Claude Code work with your Docker engines, with limits you set: from reading the logs of one project up to nearly everything Pierside's own window can do. It does this through a built-in [MCP](https://modelcontextprotocol.io/) server: the assistant gets a fixed set of tools, never Docker itself, and Pierside checks every call against the permissions of the connection it came from.

Nothing is shared until you create a connection.

## Create a connection

1. Open **AI access** at the bottom of the sidebar and choose **New connection**.
2. Give it a name and choose **which engines** it may use: the local one, SSH engines, or all of them. The first one ticked is the default; the assistant can list the engines and name another one in each call.
3. Choose **which containers** it covers: all of them, or tick them in the list. Ticking a Compose project covers its containers, including ones it gets later. Below the list you can add name patterns for containers or projects that don't exist yet: `*` matches any text, so `shop-*` covers `shop-web` and `shop-db`.
4. Tick **what the assistant may do** (see below).
5. Choose **how the assistant gets in** (see the next section) and create it.
6. In the dialog that opens, choose **Add to Claude Code** or **Add to Devin CLI**. The dialog shows the command the button runs; where there is no button (see below), run that command in a terminal yourself.

The **Add to …** button runs the command shown in the dialog for you (`claude mcp add …` or `devin mcp add …`) and replaces an older entry of the same name. If that fails halfway, the older entry or the new one is left working, and the message says which. With **Available in all my projects** switched off, choose the project folder first: the command then runs in that folder and the assistant has the access only there. The entry stays in your own assistant settings; nothing is written into the folder. It appears in the desktop app and in the Rancher Desktop and Docker Desktop tabs (not in the separate window) when Pierside finds the assistant installed for your user; a running Claude Code session picks the new server up with `/mcp` or at its next start. Two connections with the same name get different names there: the second has a short code added. Removing a connection in Pierside also removes the entries the button made for it.

For Claude Code the command looks like this:

```sh
claude mcp add --scope user pierside-webshop -- docker exec -i <pierside container> python -m app.mcp_stdio --profile 1a2b3c4d5e6f
```

With `--scope user` Claude Code has the access in all your projects. Without **Available in all my projects** the command has no such flag and registers the access only for the project folder it is run in. In Claude Code, `/mcp` shows whether it is connected.

The dialog's **Devin CLI** tab has the same command for Devin's command-line tool:

```sh
devin mcp add -s user pierside-webshop -- docker exec -i <pierside container> python -m app.mcp_stdio --profile 1a2b3c4d5e6f
```

`-s user` plays the role of `--scope user`; without it Devin registers the access only for the project folder you run it in. `devin mcp list` shows the servers it knows.

The last tab has the same thing as JSON for other MCP clients.

## How the assistant gets in

### You allow it in Pierside (the default)

The command contains no secret. The first time the assistant uses a tool, Pierside shows a question with a four-letter code. That first tool call comes back after a few seconds so that the assistant can tell you the same code in its reply; compare the two, then answer:

- **Allow this session**: until that assistant session ends. The next session asks again.
- **Allow longer**: for 24 hours, 7 days, 30 days, or always. During that time no question is asked.
- **Deny**.

After you allow it, the assistant calls the tool again. The question stays open in Pierside for ten minutes, so a late answer still counts.

You can also set the trust period in the connection's settings, and withdraw it at any time with **stop trusting** on the AI access page. Sessions that are running are then asked again.

If the connection may change things, Pierside can also ask before **each** such action and shows what the assistant is about to do, whole: every argument, the container with its id, image and age, and for a file the content to be written. **Ask before each action** in the connection's settings has three choices:

- **Every action that changes something** (the default),
- **Only deleting, overwriting and running commands** (starting a container with a folder of the host or a volume mounted counts as this too, since it can change what is in there; a volume mounted read-only doesn't. So does an edit that recreates a container, a Compose up that removes or recreates containers, changing the permissions of a folder with everything in it, stopping a container that was started with `--rm`, which Docker deletes then, and restarting, rolling back, scaling down or changing the image of a Swarm service, whose containers are deleted with the files in them),
- **Never**.

![A question before an assistant's action: delete image busybox:1.36, with Deny and Allow](images/ai-approval.png)

What you see is what you allow:

- Of a file's new content, the first 20,000 characters are shown, and the question says how many aren't. Any other action too long to show you is refused without asking.
- Characters you couldn't see (a long run of spaces, control characters, characters that reverse the reading direction) are written out, for example as `[600 spaces]` or `\u202e`, and the question says so.
- Your answer counts for the container shown. If its name has passed to another container meanwhile, the action still goes to the one you saw; if that one is gone, nothing is done and the assistant is told.
- If an assistant renamed the container in the last 24 hours (since Pierside started), the question says what it was called before. With **Only deleting, overwriting and running commands**, renaming itself isn't asked about.
- Networks, volumes and images are named by their name only.

"Always trust" together with "Never" means the assistant is not held up by any question.

Keep in mind what trust means: while a connection is trusted, any program on your computer that can run Docker can use it without asking. That program could already do more with Docker directly, so this is a convenience trade-off, not a new hole.

Claude Code users can also try an [experimental add-on](#experimental-answering-in-claude-code) that shows these questions in Claude Code.

### Access token

For assistants that run unattended and can't wait for a click. The connection then has a token, shown only once; Pierside stores only a hash of it. The assistant keeps it in its own settings (the environment variable `PIERSIDE_MCP_TOKEN`) and starts Pierside's bridge with it, so it isn't in the arguments of a running program, which other users of the computer can read. It works without asking you, until you make a new token with the key button or remove the connection. Don't commit a configuration file that contains it. Connections you added with version 2.7.2 or older still carry the token in their command: make a new token with the key button and add them again.

## Permissions

The assistant is only offered the tools you allowed. It can always list the engines of the connection, the shared containers and their Compose projects, and it can ask what the connection allows (its permissions, file paths and limits), so it doesn't have to find out by trial and error.

The engine list also names the engines the connection may not use, marked as without permission, so the assistant can ask you for one (see [Asking for more](#asking-for-more)). It sees only their names: Pierside doesn't connect to them for the assistant or show their addresses until you allow them. If two engines have the same name, Pierside's questions add the engine's id to it, and the assistant has to use the id.

### Shared containers

These apply to the containers chosen under **Which containers**.

| Permission | What the assistant can do |
|---|---|
| **Read logs** | Recent log lines of a container or a whole Compose project, filtered by text, by the last N minutes, or by a time window in the past. See the limits below. |
| **See configuration and state** | Image, command, ports, networks, mounts, labels, restart policy; live CPU and memory use, running processes, health check results, files changed since start, the equivalent `docker run` command. Environment variables show only their names unless you tick **Show the values of environment variables** below the permissions. |
| **Start, stop, restart** | Also pause, resume and kill; single containers and whole Compose projects |
| **Create, rename, delete** | Run a new container from an image (name, ports, environment, volumes, restart policy, network); edit a container's settings (name, image, environment variables, ports, volumes, networks, restart policy, memory and CPU limits) while keeping all its other settings; recreate a container with the same settings, for example to pick up a newer image; rename and delete containers |
| **Compose up and down** | Read a project's Compose files and its resolved configuration, bring the project up (also after a change, or when it is down) and take it down. Also deleting the project's volumes needs **Delete and clean up**, pulling newer images needs **Pull images**. **SSH engines only**, see below. |
| **Run commands** | Any shell command inside the containers, optionally as a given user and in a given folder, with a time limit of up to two minutes (shorter when the call first waited for your answer, so that the assistant still gets an answer in time). A command that runs past its limit, or prints far more than can be read (over 800,000 bytes), is stopped together with the processes it started, also those it sent into the background (for example `(tail -f log &)`). Only a program that detached itself completely with `setsid` keeps running. A command that ends normally leaves its background programs running, as `docker exec` does. |

**Log limits.** A request returns the newest 200 lines unless the assistant asks for more, and never more than the connection's **Most log lines per request** (500 unless you change it, at most 5000). A text filter searches only that many newest lines of the requested time window, not the whole log. "Allow everything" connections use the maximum, 5000. When the assistant asks for more lines than the connection allows, the answer says so. Every answer is kept to about 60,000 characters, so that an assistant such as Claude Code shows it directly (see below for how longer results continue).

A new or renamed container must have a name the connection covers. New containers can't mount the Docker socket, system folders of the host such as `/etc`, `/usr` or Docker's data folder, also when it isn't at `/var/lib/docker` (or a folder that contains one, such as `/var`), or the volumes of Pierside and other extensions. A host path with a symbolic link in it is refused too, and so is a path inside a folder that a container the assistant can reach mounts writable: otherwise the assistant could make a link there that leads to a system folder. For the same reason a folder can't be mounted writable when such a container, or the same request, mounts a folder inside it. A volume that is really a folder of the host (made with `o=bind`) follows the same rules as that folder. Mounting a volume that already exists also needs **See volumes**, and so does changing the image, the variables or the mounts of a container that uses volumes. They can't use the host's network or share another container's (`container:…`). They can join a network that a container of the connection is on, or that nothing uses. With **See networks** or **Connect networks** they can join any other one too, including a macvlan or ipvlan network if the engine has one: that puts the container on your local network (not into the host's own). The same goes for networks added by an edit. On a network with names, a container can't get a name or alias that something there already answers to, since it would receive part of that one's traffic. Images that Pierside made for itself and those of extensions can't be used for new containers.

**Before a container starts again** (start, restart, recreate, an edit that recreates, Compose up), Pierside looks at its mounted host folders once more. If one lies in a folder that a container the assistant can reach may write to, and has been replaced by a symbolic link, the start is refused: Docker would follow the link. A project that mounts both `.` and `./data` works as usual, unless `./data` is such a link.

On a Windows drive, upper and lower case don't matter for these checks, and a folder given by its short name (`PROGRA~1`) can't be mounted by the assistant. All of this holds also when that container has been deleted since: Pierside remembers which folders of the engine's computer an assistant could write to, until you remove the engine from Pierside. If you put such a link there yourself, use the real path in the mount, or start the container yourself; Pierside never stops you from doing that.

**Editing a container** works like **Edit…** in Pierside: the assistant gives only what changes, and everything else the container has stays. The restart policy, limits, networks and name change without a restart. Anything else recreates the container: its volumes are kept, and if the new container fails, the old one is put back. With **Ask before each action** set to **Only deleting, overwriting and running commands**, Pierside asks only before an edit that recreates. If the old container has files changed inside it (outside its volumes), it is kept, stopped, as `<name>-before-edit`, unless the assistant asks to discard them. Volumes added this way follow the mount rules above. When the container has environment variables whose values are hidden from the assistant, changing variables, the image or adding volumes also needs **Run commands** or the option to show values (see [below](#things-to-keep-in-mind)). A container that Compose manages is refused unless the assistant says it should be changed anyway: the next `docker compose up` would put the Compose file's settings back. Changing the image needs that image on the engine already. When the container's tag means a newer image by now, the assistant must say which of the two it wants. Containers that share its network are recreated with it: the assistant must name them, so your question shows them, and it can't when one of them isn't shared with it. A container with more rights than the assistant could give a new one (privileged, extra capabilities that reach the host, host devices, the host's network or process namespaces, the Docker socket or a system folder mounted) keeps those rights when it is recreated, so a new image, environment variables or volumes for it need the **Run commands** permission too: they could run code of the assistant's choosing with those rights.

**Allow mounting host system folders** lifts the mount rule. It appears only under **Allow everything** and is off unless you switch it on. With it, the assistant can start a container with the Docker socket or `/var/lib/docker` mounted, which is full control of the engine's machine: it reaches everything that is otherwise kept back, including Pierside's own data with your saved SSH keys and passwords. Use it only on an engine where that is acceptable.

### Files

| Permission | What the assistant can do |
|---|---|
| **Read files** | List folders, read text files up to 1 MB, and search file contents, only under the paths you list |
| **Change files** | Write or replace text files up to 1 MB, create folders, delete, change permissions, under the same paths |

List one path pattern per line. `*` matches within one folder, `**` also across folders:

- `/etc/nginx/**` allows everything under `/etc/nginx`
- `/app/config/*.yaml` allows the YAML files directly in `/app/config`

To list or search a folder, the assistant needs a pattern that allows every name directly in it, such as `/app/*` or `/app/**`. A pattern for a single file or for only some names, like `*.yaml`, isn't enough. To delete a folder or change its permissions recursively, it needs a pattern that allows everything below the folder, such as `/app/**`.

Nothing is reachable until you add a path. A path that goes through a symbolic link is refused, so a link inside an allowed folder can't be used to reach something outside it. In a running container this holds also when a process in it replaces a folder with a link just as the assistant reads, lists or searches it, also in a container without `sh` or `cat` (Pierside then uses its own tools there, see below). Swapping the file itself, rather than a folder, is caught only where the container also has `/proc` and `readlink`, and not during a search. Reading and listing run as root in the container (a search runs as the container's own user); in a container that takes away root's access to other users' files (for example `--cap-drop ALL`), they run again as the container's own user, so its own files can still be read and listed. A search looks only into files the patterns allow, also below the folder it starts in; it stops after 30 seconds and never reads `/proc`, `/sys` or `/dev`.

Changing files in a running container is protected the same way: writing, creating a folder, deleting and changing permissions act only in the folder that was checked, also when a process in the container replaces it (or a folder inside it, while a whole folder is deleted or changed) with a link at that moment. What changed that way is left as it is and named in the answer. This needs `sh`, and for writing also `head`, in the container, or Pierside's own tools for a container without `sh`.

- An existing file is written in place, so it keeps its owner, permissions and hard links. New files and folders belong to the container's own user. Writing runs as that user first and as root where the user isn't allowed to.
- Deleting and changing permissions run as the container's own user, as before. A recursive permission change leaves symbolic links and special files (FIFOs, sockets, devices) as they are, and a file it can't open is left as it is too.
- A stopped container is written through Docker. Nothing in it can swap a folder then.
- A running container without `sh` (a distroless image, for example) is reached with Pierside's own tools, from a short-lived helper container that shares its processes. Only those tools run, never a program of the container's, and the checks above hold, a tmpfs included. Deleting and changing permissions still run as the container's own user, and so does writing first.
- Where the helper can't reach such a container (`--pid host`, or an engine's security settings), it can't be written to unless you tick **Also write to running containers that have no shell, where Pierside's own tools can't reach them** under **Change files**. Pierside then writes through Docker, which doesn't notice a swapped folder. This switch is off by default, also with **Allow everything**.

### The whole engine

These are not limited to the shared containers.

| Permission | What the assistant can do |
|---|---|
| **See images** | List images, their details and layers |
| **Pull images** | Download an image to the engine. A pull that isn't done when the answer is due goes on in the background, and the assistant is told to check on it later. |
| **Scan images** | Scan an image for known vulnerabilities, like **Scan** in the Images list (see [Vulnerability scanning](image-scanning.md)). The first scan on an engine downloads the scanner and its database there. Reading the results of earlier scans only needs **See images**. |
| **See volumes** | List volumes and their details (the values of mount options, which can hold a share's password, only with the option to show values). Reading files in a volume also needs **Read files**, and its paths apply inside the volume. |
| **See networks** | List networks and what is attached |
| **Connect networks** | Connect a shared container to a network, or disconnect it |
| **See ports** | Published and exposed ports of the shared containers, and Pierside's port forwards |
| **Forward ports** | Make a shared container's port reachable at `localhost` on your computer, and remove such forwards. A forward follows a renamed container and ends when its container is deleted (on an SSH engine within a minute); until then the assistant sees it marked and can remove it |
| **Engine info** | Docker version, CPUs and memory, disk usage, and recent engine events such as crashes and out-of-memory kills |
| **See Swarm** | Nodes, stacks, services and their tasks, service logs, and the names (never the contents) of secrets and configs |
| **Change Swarm services** | Create, scale, restart, change the image, roll back and remove services; remove a stack. Another image for a service that has secrets, configs, a system folder of the host, a protected volume, capabilities that reach the host or the host's network also needs **Run commands**: the image could read or use them. For a service with volumes it needs **See volumes** or **Run commands**. Deploying a stack from a Compose file is not available. |
| **Create volumes and networks** | New named volumes and networks |
| **Delete and clean up** | Delete images, volumes and networks, and prune what is unused: stopped shared containers, images, volumes, networks, build cache. A preview shows what a prune would delete without deleting anything. Kubernetes and Rancher Desktop system images (such as `rancher/k3s`) are never deleted, not even with **Allow everything**; an extra tag the assistant put on one can still be removed. |

### Allow everything

One switch at the top of the dialog: every container, every permission above, all file paths, and environment values visible, on the engines you choose under **Which engines**. Pick a single engine there to give full access to that one only, or **All engines**. The connection is marked in red on the AI access page. How the assistant gets in, and whether it asks before each action, are still your choice.

### Compose on the local engine

Compose up, down and reading Compose files work on SSH engines, where Pierside runs `docker compose` on the server. On the local engine Compose runs on your computer through Pierside's window (the app's, or Rancher Desktop's or Docker Desktop's), which a connection can't use. There the assistant can start, stop and restart a project's existing containers and recreate single containers, and it is told where the Compose files are on your computer so it can read them from disk itself.

Compose always works on a whole project. The connection has to cover the project by its name, or all of its containers; if it covers only some of them, these tools refuse.

### Asking for more

When the assistant needs something its connection doesn't allow, it can ask you instead of stopping. Pierside shows what it asks for (a permission, a container or Compose project, a file path, an engine, or the values of environment variables) with the assistant's reason, and you answer:

- **Allow this session**: that assistant session has it until it ends, or until you edit the connection (Pierside then tells you how many sessions lost such access, and the assistant can ask again); the connection itself doesn't change.
- **Add to connection**: it becomes part of the connection, as if you had ticked it in the dialog.
- **Deny**: refused; the assistant may ask for something else.
- **Deny, pause 2 min**: refused, and that assistant session can't ask for more access for two minutes.

Decide by the list of what would be allowed. The reason is written by the assistant, and text in a log or a file can talk an assistant into asking. The request waits in Pierside for ten minutes. A new request's allow buttons react only after a moment, so a click meant for the previous question doesn't answer it, and after you answer, a message says what you decided. Pierside's own, extension and Kubernetes containers never match a request, even an allowed one.

The assistant can't ask for **Allow everything**, for mounting host system folders, or to change how it is trusted or when it is asked; those you set yourself. Asking is available for connections you allow in Pierside, not for access tokens, and you can switch it off per connection with **The assistant may ask for more access**. A connection left without any engine, for example after its engines were removed from Pierside, can still list the engines and ask for one.

### Scripts

With **Run scripts** the assistant can send a short Python script instead of calling the tools one by one, for example "read the last 200 log lines of every running container and count the errors". The script calls the same tools, and only what it prints goes back to the assistant, so big jobs take one step and the assistant reads far less.

A script can't do more than the assistant could do call by call. It can use only the permissions, containers, engines and paths of the connection. Every call it makes is checked like a direct one and is listed under **Recent activity**, folded under the script. It runs in a sandbox of its own that is removed afterwards: a container on this computer's engine (also for connections that use only SSH engines), made from Pierside's own image, with no network, no access to Docker or your files, a read-only file system, one CPU and 256 MB. It can make at most 500 tool calls and run for at most 2 minutes (a script whose changes you see as a list first runs twice, at most 1 minute 50 seconds each). Time spent waiting for your answers doesn't count toward that, but everything together, waiting included, ends after 4½ minutes. Permissions you take away from the connection apply to the script's next call. Switching the connection off, removing it, giving it a new token, or taking away **Run scripts** stops the script. If the time runs out while a change is being made, the change isn't cut off halfway: it finishes, and **Recent activity** shows how it ended.

For connections you allow in Pierside, two settings appear once **Run scripts** is ticked:

- **Show me each script before it runs** (on by default): you see the whole script and run or refuse it.
- **Changes a script makes**, for the changes that **Ask before each action** would ask about:
    - **Show me the list of changes first** (the default): the script first runs without changing anything. Pierside shows you every change it would make, with the content of the files it would write, and once you allow the list, it runs again and may make only those changes, each once and exactly as listed, on the containers the names meant when you allowed the list (if a name has come to mean another container in between, for example after a rename, that change isn't made). If it tries anything else, it is stopped, and the assistant is told which allowed changes were made and which weren't. Changes the setting doesn't ask about are listed as well, apart from the others, and made in the second run; they too are the only ones it may make. A script that changes nothing runs only once.
    - **Ask at the first change of each kind**: you can allow, for example, all "delete volume" calls of that script on that engine at once. A call with more reach (starting a container with a folder of the host, an edit that replaces the container) is asked about separately.
    - **Ask before each change**: like the assistant's direct calls.

Connections with an access token are never asked, for scripts either.

A script ends when the assistant stops waiting for it: when you press Esc in Claude Code, or close the session. A question about one of its actions disappears then too. A change that is already being made is finished. While a script runs, the assistant's other calls wait for it. Claude Code moves a call that takes longer than two minutes to the background.

### What the assistant can't do

- Add or remove engines.
- Run commands on a server itself, outside containers. (Compose on an SSH engine is the one exception, and only for the projects the connection covers.)
- Read the contents of Swarm secrets.
- Build images, or push them to a registry. (Compose up on an SSH engine can build the images of its own project, as its Compose file says.)

## What is never shared

Not even with "Allow everything":

- Containers, volumes and networks that belong to Pierside itself, to other Rancher Desktop or Docker Desktop extensions, or to Kubernetes. Pierside's container holds the Docker socket and your saved SSH credentials. Pierside recognises an extension's volumes and networks by the name of its Compose project (`rd-extension-…` in Rancher Desktop, `…-desktop-extension` in Docker Desktop), so a Compose project of your own whose name ends in `-desktop-extension` is treated as an extension's too and is never shared.
- Containers a connection doesn't cover. To the assistant they look the same as containers that don't exist.

## Things to keep in mind

- **Logs and files can contain secrets.** Passwords printed at start-up, tokens in config files and the values of environment variables go to the assistant, and so to the AI provider, if you allow them. Share narrowly.
- **Hidden values of environment variables stay hidden when a container is changed.** An assistant that may edit containers could set a variable, image or volume that makes the container print its environment to the log. So for a container with its own variables, or a Swarm service with some, those changes need **Run commands** or the option to show values. So does mounting a volume or folder writable that such a container uses; read-only is fine. An assistant with **Change files** can still rewrite a script the container runs: keep start scripts out of its paths.
- **A mounted volume can be read whole.** The allowed file paths limit the file tools. An assistant that may create containers can mount a volume it may see into a container of its own, and read and change everything in it.
- **Files of a stopped container on a mounted folder can be refused.** Pierside reaches them through Docker's file copy, which looks the folder up again and follows a link there. If a running container the assistant can reach may write to a folder above it, the assistant has to use the file through that container, or start the stopped one first. The same goes for a running container without a shell when **Also write to running containers that have no shell** is on.
- **Pierside looks at mounted folders when the assistant starts a container, not when somebody else does.** If a container the assistant controls writes to a folder, and another container mounts something inside that folder, a link put there is followed when Docker restarts the other container by itself or you start it. Don't give an assistant control of a container that writes to a folder other containers mount parts of, unless you trust it with the host's files. Pierside also can't know about a container that was deleted before you had this version, or that came and went while the assistant called no tool.
- **A Swarm service's image is checked only on this engine.** If the image isn't there, Swarm downloads it, and Pierside can't look at it first.
- **Image details can contain secrets too.** With environment values hidden, the build history hides the values of `ENV` and `ARG`, but shows `RUN` commands as they were written; a secret typed directly into a Dockerfile command is visible there. An assistant that may create containers can also start one from the image and print the values set in it: don't put secrets into images.
- **Run commands removes the other limits** for the containers it covers: a command can read any file, including those outside the allowed paths, read the values of environment variables even when they are hidden, and change anything inside them. Pierside asks about it with that warning. Leave it off unless you need it.
- **The engine-wide permissions show more than the shared containers.** **See images** and **See networks** list everything of that kind on the engine. **See volumes** lists the volumes that are unused or used only by shared containers (all volumes when the connection shares all containers): a volume holds the data of the containers using it. Lists of a network's or volume's containers name only shared ones. **Engine info** gives totals for the whole engine, but names only what the connection can see anyway: its own containers in engine events and in the largest items of disk usage, and images, volumes and networks only with the permission for them.
- **The limits hold only while the assistant can't use Docker itself.** Pierside checks the calls to its own tools. An assistant that can also run commands on your computer (Claude Code's Bash tool, for example) and finds the `docker` command there can go around every limit above: it can do anything Docker can, including reading Pierside's key and answering Pierside's questions itself. Where the limits matter, don't let the assistant run `docker`. In Claude Code a deny rule such as `Bash(docker:*)` stops the plain command; the connection itself still works, because Claude Code starts it outside the Bash tool. The firm way is to run the assistant where it can't reach Docker at all (another user account, a container or a sandbox).
- **Container output is untrusted text.** A container can print something that reads like instructions. Read-only connections limit what such text could cause.
- A connection that uses an access token keeps that token in the assistant's configuration in plain text. Prefer the approval mode unless the assistant must run unattended.

## Manage connections

On the **AI access** page each connection has:

- a switch to turn it off and on without removing it,
- a button that shows the connection command again (or, for token connections, a key button that creates a new token and makes the old one stop working at once),
- how it is trusted right now, with **stop trusting** where that applies,
- edit and remove.

Changes apply to the next call, and to one that is still waiting for your answer: if you take a permission away and then press **Allow**, it isn't carried out. The assistant doesn't need to reconnect, except after a new token. When a change adds or removes tools, Pierside tells the assistant that its tool list changed (within half a minute); Claude Code then reloads it by itself.

**Recent activity** lists the latest calls: which connection, which tool, which container or file, and whether it was allowed. Refused calls, including ones you denied or didn't answer, are marked. The list is kept in memory and starts empty when Pierside restarts.

## Requirements and limits

- The assistant reaches Pierside through `docker exec`, so it needs the `docker` command on your computer, and Pierside's backend must be running (the app's keeps running after you quit it, except on [Pierside's own engine](desktop-app.md#piersides-own-engine-windows) and on a Docker Engine in a WSL distro, where it runs while the app does, also [in the tray](desktop-app.md#closing-the-window-windows); an extension's runs while Rancher Desktop or Docker Desktop does).
- The connection keeps working when Pierside is updated. In an extension it stops if you install Pierside from a different image name (for example a build of your own), because the container name in the command changes: show the command again on the AI access page and add it again (for a token connection, the key button makes a new token with the new command). The desktop app's container is always `pierside-app`.
- Connections are stored in Pierside's data volume and survive updates.
- Each answer is kept to a size an assistant can read. When a result is longer (many log lines, a big folder, long command output), Pierside leaves out whole lines or entries and says what it left out and how to get the rest: for example the next page of a folder listing, or the next lines of a file. A single line that is longer than a whole answer (a minified file, for example) is shortened, and the result says so. Some outputs are kept to their end by design: the latest output of each health check (800 characters) and Compose's output after up or down (about 6,000 characters).

## Structured results

Every tool also returns its result as structured data (MCP `structuredContent`, described by each tool's output schema), for clients and programs that work with data rather than text. Add `--structured` at the end of the connection command to get it. It is off by default, because some clients, Claude Code among them, then show the assistant the data instead of the text, which is longer and reads worse.

## Experimental: answering in Claude Code

!!! note "Experimental"
    This add-on is an experiment and may have rough edges. Pierside's own question always works; use it when the add-on misbehaves, and please report what went wrong.

If you use Claude Code with a connection you allow in Pierside, a small add-on can show Pierside's questions in Claude Code itself (in the terminal, in VS Code's Claude panel and in the desktop app), so you don't have to switch windows. Install it at the prompt of a Claude Code terminal session:

```
/plugin install pierside --marketplace Hemi131/Pierside
```

Answer `y` to add the marketplace, then choose user scope. `claude plugin update pierside` brings it up to date after a Pierside release; `claude plugin uninstall pierside` removes it.

It shows the same code as Pierside's question. You can answer:

| Question | In Claude Code | Only in Pierside |
|---|---|---|
| A new session | **Deny**, **Allow this session** | **Allow longer** (24 hours … always) |
| Before an action | **Deny**, **Allow** (and **Allow all of this kind** for a script's calls) | |
| [Asking for more](#asking-for-more) | **Deny**, **Deny, pause 2 min**, **Allow this session** | **Add to connection** |
| [A script](#scripts) or its list of changes | | all of it: you read the script there |

The question shows under the Pierside call that is waiting for it, or above the prompt when that call has returned or is out of view. A line under the prompt counts the questions waiting, and a system notification goes out when one has waited about 8 seconds (switch it off with the add-on's **System notifications** setting). The allow buttons appear a moment after the question. Pierside's own question stays open too; whichever you answer first counts.

An action or a request for more access that is too long to read there can only be denied there: read it in Pierside and allow it there.

The add-on needs Pierside 2.9.0 or newer: before it sends Pierside's key, it checks that Pierside is really the program that answers.

It finds your connections in Claude Code's own MCP settings (user scope, or a folder's local scope: the ones Pierside's AI access page sets up, with the command exactly as Pierside writes it; a project's `.mcp.json` is never read, since it comes with whatever folder you open) and asks Pierside's backend only while Claude waits for one of them, through the same `docker` command, context or WSL distro. It shows only the questions of the Claude session it runs in. It doesn't work with the Docker Desktop extension, whose backend container Docker Desktop hides. Only a press of yours answers: the add-on gives the assistant no tool or command of its own (but see [Things to keep in mind](#things-to-keep-in-mind) about an assistant that can run `docker` itself).
