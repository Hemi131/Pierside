# Files, volumes and the editor

## Container files

A running container's **Files** tab is a file browser for its filesystem:

- navigate, preview and download files;
- upload with the button or by dropping files on the list. Files you add meanwhile wait their turn; **Cancel** stops them all;
- create files and folders, delete them;
- edit text files up to 1 MB;
- change permissions by clicking a value in the **Mode** column (a read/write/execute grid or an octal number; for folders optionally everything inside); in a narrow window, where the column is left out, through the lock button on each row.

Edits, and uploads that replace a file, keep the file's owner and permissions. New files belong to the container's user. When the disk fills up while a file is being changed, its old contents are put back. An upload onto a link is refused, with the path it leads to, so you can upload there.

A file whose name isn't UTF-8 (from an old server or zip) is listed with the odd characters written out and marked **Name not readable**: rename it in a terminal to open or change it.

These actions use tools inside the container (`ls`, `rm`, `chmod`). A minimal image without a shell (distroless, `scratch`) works too: Pierside then reaches its files with its own tools, from a short-lived helper container that shares the container's processes, and the Files tab says **No shell: through Pierside's helper**. You see the files as the container does, a tmpfs included. The helper works as root, so it can open and change files the container's own user can't. New files still get the container's user. This needs a running container that has its own process namespace (not `--pid host`).

### Stopped containers

The Files tab works on a stopped container too, without starting it. Pierside takes a snapshot of it (a copy of what the container changed, as an image Pierside removes a minute after you leave) and shows the files from there, as they are stored. The tab says **Stopped: read from a snapshot**. When the container changed more than 1 GB, Pierside asks before copying it.

Changes go into the container itself: uploads, edits, new folders and permissions of one file or folder, with owners and permissions kept. A stopped container has no tmpfs, so Pierside refuses to write where one is mounted when the container runs (it would be hidden then). Deleting and changing a whole folder's permissions need the container running.

**Snapshot shell.** The Exec tab of a stopped container offers **Open snapshot shell**: a shell in a copy of the container, with Pierside's tools (busybox) and the container's own programs, without network, and with its volumes and bind mounts read-only, so nothing you do there reaches real data. **Changes…** lists what you changed (added, modified, deleted) and writes the ones you choose into the container: a new folder comes with the files you chose in it, owners and permissions are kept. **Leave snapshot** with changes not written yet asks what to do with them: write the ones you choose and leave, discard them and leave, or stay; leaving removes the copy. The same is asked when you exit the shell. If you go elsewhere in Pierside instead, the copy is kept for 10 minutes, and opening the snapshot shell again in that time continues it, with your changes (the Exec tab also offers **Review**). Switching to another engine deletes the copy, so with changes not written yet Pierside asks first, also when the shell is in another window.

Pierside keeps the container safe from an outdated copy:

- It takes a snapshot only while the container is stopped, and checks again afterwards: if the container started meanwhile, the snapshot is thrown away.
- It writes only while the container is still stopped as it was when the snapshot was taken. Once it has run since, even if it stopped again, nothing is written: open a new snapshot shell. If it starts while the snapshot shell is open, the shell goes on and says so, with **Open live shell**.
- A file that changed in the container since the snapshot (with `docker cp`, or from the Files tab) isn't overwritten: it is listed as a conflict.
- If the container starts while Pierside writes, the writing stops, and Pierside says what was written.

Deletions can't be written back (Docker can't delete files in a stopped container), nor can files on a tmpfs.

**Images.** An image's ⋮ menu and its page have **Shell** too: a throwaway container from the image, without network, with Pierside's tools. Nothing you change there is kept.

## Volume contents

A volume's **Stored data** tab is the same browser for the volume. Pierside reads the volume through a short-lived helper container that mounts it **read-only**. Only when you change something does it start a second helper that mounts the volume writable. Both are removed afterwards. New files get the owner of the folder they are created in.

## Back up, restore, clone and copy volumes

A volume's ⋮ menu (in the Volumes list and on its page) has four more actions. Each takes the volume's whole contents with owners, permissions, links and empty folders. Two things get lost on the way through Docker: access control lists (ACLs) and extended attributes are left out, and the empty parts of sparse files (disk images, some databases) are written in full, so the copy can need more room than the original.

- **Back up to file** saves the volume as a `.tar.gz` (or a `.tar`) where your downloads go. The file is written while it streams, so large volumes don't need memory. The dialog says when the download has started, and what went wrong if it couldn't; you can close it meanwhile, a failed backup is also in the notification center. If nothing arrives, the dialog offers to download it in one piece instead, which holds it in memory until complete.
- **Restore from backup…** puts such a file into a volume. **Restore** at the top of the Volumes list restores into a new volume; from a volume's menu it restores into that volume. A volume with data in it asks you to confirm first. Its old data is deleted only once the whole backup has been unpacked beside it, so a wrong or cut-off file changes nothing; the volume needs room for both meanwhile.
- **Clone** copies the volume into a new volume on the same engine.
- **Copy to another engine…** copies it into a volume on another engine, for example from your laptop to an SSH server, or from Docker Desktop to Pierside's own engine. It streams from one engine straight into the other. The copy runs in the background: you can close the dialog, and the result appears in **Notifications**. It keeps going when you switch engines.

A copy or clone goes into a new volume, or into an empty one with the name you give. To copy into a volume that has data, tick **replace its contents**; its old data is deleted once the whole copy is there. Compose labels aren't copied, so the copy doesn't belong to a Compose project on its engine.

**A target volume in use:** when running containers use the volume you copy into, nothing is copied until you let Pierside stop them; it starts them again afterwards.

**Running containers:** a container that writes to the volume during a backup or copy can leave it inconsistent, for example a database in the middle of a write. When containers using the volume are running, the dialog offers to stop them for the time it takes and start them again afterwards. This also happens when the backup or copy fails or is cancelled. A container started with `--rm` is never stopped, because Docker would delete it and its unnamed volumes. Neither is one of a Swarm service, because Swarm would start another one at once: scale the service to 0 first.

**Several at a time:** two backups of one volume can run side by side, and a container they need stopped starts again after the last one. While a volume is being restored or copied into, a second restore, a backup or a change to its files is refused, and so is anything that would start, change or delete a container that is kept stopped. The message says what is running. Pierside can't know what you do in a terminal meanwhile; a restore or copy that finds a container started there leaves the volume as it was.

If Pierside ends, or loses the engine, while it fills a **new** volume, that volume holds only a part of the data. The notification center names it; delete it and start again.

If a file gets shorter while the backup reads it, for example a log that is emptied, Docker can't read the rest of the volume. The download then fails and the notification center says at which file: stop the containers and try again.

If the computer, the engine or Pierside stops while a volume's contents are being replaced, Pierside puts the volume right at its next start or as soon as it reaches that engine again: with its old contents, or with all of the new ones. The notification center says which. If a container already uses the volume by then, Pierside changes nothing and tells you what is where.

Volumes of Pierside itself, of other extensions and of Kubernetes can't be backed up, restored into or copied.

## Find a file by name

Every file browser (container files, volume contents, Server files) has a **Find by name** box in its path bar.

- Typing narrows the folder you are in at once.
- **Enter** also looks through its subfolders and lists the matches with where they are. Click a file to open it, or a folder to go there. The cross in the box brings the folder back.

Upper and lower case don't matter, and the text is taken literally (`*` is just a star). A search returns at most 500 matches and is stopped after 20 seconds on a very large tree; it then says so, and searching from a subfolder gets the rest. It never looks into `/proc`, `/sys` or `/dev`, and doesn't follow symbolic links. On Server files it runs with your own rights and says when folders you can't read were skipped; with Docker allowed for that server it searches those too.

## Files on the server (SSH engines)

With an SSH engine active, **Server files** in the bottom bar, next to **Terminal**, browses and edits the files of that server itself, with the same browser and editor. It starts in your home folder; the pin button next to the path takes you to any folder by typing its path.

Everything runs as your SSH user, with that user's rights. A folder you can read lists all its entries, including files you can't open, with their owner and permissions.

**Where you have no permission.** If your SSH user may use Docker on the server (it is in the `docker` group, for example), Pierside can do the same through a short-lived helper container that mounts the folder, as root. The first time you hit such a file or folder, Pierside asks whether to do that on this server and remembers the answer; the switch **Use Docker where I have no permission** at the top of the page changes it later. While a file is handled this way, the path bar shows **Through Docker (root)**; otherwise it shows **As** and your user name.

- Reading and browsing use a read-only mount; only saving, uploading, creating, deleting and changing permissions use a separate writable one. The helpers are removed after a minute without use.
- Links are followed when they belong to root, to your SSH user, or to the owner of the folder they lead to. A link of another user to somewhere else is refused, because that user could use it to point Pierside, which works as root here, at any folder. The message names the folder it leads to, so you can open that one yourself.
- If a folder is replaced just while Pierside opens it, nothing is done and a message says so.
- Deleting a folder and changing the permissions of everything in it take as long as they need. Switching to another engine meanwhile would break them off, so Pierside asks first.
- A file you save keeps its owner and permissions. A new file or folder gets the owner of the folder it is created in.
- Not mounted: the root folder itself (files directly in `/` are only reachable with your own rights) and `/proc`, `/sys`, `/dev`.
- Docker can't help when it runs rootless or with user-namespace remapping on the server, as its containers then have no more rights than you; the switch says so.
- On servers with SELinux enforcing, a mount may still be refused. Pierside doesn't relabel files to get around that.

Being allowed to use Docker on a server is as good as being root there, and this makes it one click away. Check that working this way is fine where you work.

## Disk space on the server (SSH engines)

**Server disk** in the bottom bar shows where the space on the server went. It only reads; nothing can be deleted from it.

- At the top are the server's filesystems with how full they are. This is immediate.
- Below them, **The usual places** lists where space usually goes on a server: Docker's data, container logs, the systemd journal, package caches, temporary files, home folders, limited to what exists on this server. **Measure these** measures them one after another; some come with a hint on how to shrink them. Click one to open it.
- Opening a folder lists it, and Pierside then measures each subfolder, so the rows fill in one after another, largest first, each with a bar and its share. Click a folder to go deeper; the folder button at the right opens the same place in Server files.
- Nothing is measured that you didn't open, and sizes you have seen are kept while the page is open, so going back up is instant. **Refresh** measures the current folder again.

Measuring a folder with a great many files takes time on any system. It runs at the lowest CPU and disk priority, so the server's own work comes first, at most two folders at a time, and a single folder is given two minutes; one that takes longer is marked, and opening it measures its parts one by one. The stop button ends what is running. Sizes count each folder's own filesystem only, so a disk mounted inside it is not added.

Folders your SSH user can't read fully are marked **Partly unreadable**, because their real size is larger. If your account may use Docker on the server, Pierside offers to measure those through a read-only helper container, as root; this is the same choice as for Server files, is remembered per server, and can be changed with the switch **Use Docker where I have no permission** at the top of either page. Such rows show **Through Docker**. The root folder itself and `/proc`, `/sys`, `/dev` are never mounted.

Docker's own data (images, volumes, build cache) is broken down on the **Disk usage** page.

## The editor

Files open in a code editor, first as a read-only preview:

- syntax highlighting chosen from the file name (YAML, JSON, Dockerfile, nginx, shell, INI, TOML, Python, JavaScript/TypeScript, SQL, HTML/CSS/XML, Markdown, Go, Rust and more). The language button next to the file name picks another.
- line numbers, folding, search and replace (**Ctrl+F**), multiple cursors, undo.
- **Edit** unlocks the view; **Ctrl+S** saves.
- Unsaved changes stay when the container restarts, stops or is removed meanwhile. Pierside asks before you leave them for another page, another engine or a reload.
- **Review changes** (the button next to Save) shows your edit as a diff against the file as it was loaded: removed lines in red above the new ones in green, long unchanged stretches folded. Save from there, or click the button again to go back to editing. A change of line endings is mentioned above the diff.
- **LF/CRLF** sets the line endings written to disk. Files that mix both are flagged.
- **Error checking** for JSON and YAML: syntax errors are underlined in red with a marker in the gutter; hover for the message. Compose files (`compose.yaml`, `docker-compose.yml`, `compose.override.yaml`, `docker-compose.prod.yml` and so on) are also checked against the official Compose schema, which is built into Pierside (nothing is downloaded); schema problems are underlined in yellow on the key or value concerned. YAML files over 200 KB aren't checked, and Compose files over 100 KB get the syntax check only. Picking JSON or YAML with the language button checks the file as that language.
- Keyboard shortcuts as in VS Code: **Ctrl+D** select the next occurrence, **Alt+Up/Down** move lines, **Shift+Alt+Up/Down** copy lines, **Ctrl+/** toggle comment, **Ctrl+Shift+K** delete line, **Ctrl+L** select line (again for the next one), **Ctrl+Enter** / **Ctrl+Shift+Enter** insert a line below / above, **Tab** / **Shift+Tab** indent / unindent the selection.
- Matching brackets are coloured by nesting depth, and indentation guides show the structure of nested blocks.
- **Wrap lines** toggles wrapping; **Maximize** expands the editor over the whole window (**Esc** restores); drag the divider to resize.

## Logs as Markdown

Select lines in any log view and choose **Copy as Markdown** to get a ready-to-paste block with the source, the time range and full timestamps.

## Copy an image to another engine

From an image's ⋮ menu or detail page you can copy the image to another engine, for example from your laptop to an SSH server. It is streamed directly; no registry is involved.
