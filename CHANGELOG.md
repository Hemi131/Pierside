# Changelog

Each release of Pierside, newest first. The desktop app, the Rancher Desktop extension and the Docker Desktop extension share the version number; to install a specific one, see [Choose how to run Pierside](docs/install.md).

## Unreleased

## 2.9.0 - 2026-12-29

A second review from end to end, after the one behind 2.8.0. It looked most at what happens when two things run at once, at lost connections, and at what an AI assistant can get around. New is the `pierside` command, which controls the desktop app on Windows from a terminal or a script.

After updating:

- **Volumes:** if you restored a volume while another backup, restore or copy was running, check its contents.
- **Server files:** if you edited files with passwords on a server that others can log in to, consider changing those passwords.
- **AI access:** some actions need another permission or ask first now; the assistant is told which one. Volumes and Swarm services are affected most.
- **Vulnerability scans:** scan images again on servers with another processor architecture than your local engine's.
- **Pierside's own engine** is updated at the next start. Your containers, images and volumes stay.

### Your data

- **Fixed: volume backups, restores and copies that overlap could damage data.**
  - The first copy or clone after Pierside's start cut off a restore that was running, which still reported success with files missing.
  - When two of them had stopped the same container, the first one to end started it again while the other was still reading or restoring.
  - Two restores into the same volume at the same moment could leave it empty.

  Now a container starts only after the last one that needs it stopped, and what would get in the way is refused with a message that says what is running. If you restored a volume while another backup, restore or copy was running, check its contents.
- **A container that is being replaced, or stopped for a backup, is left alone.** Stop, Delete, Rename and other changes during **Edit** or **Pull & recreate** seemed to work and were then undone; a deleted container came back. They are refused until it is done, and changes made in a terminal meanwhile are noticed. **Remove stopped containers** leaves such containers out.
- **Fixed:** containers stopped for a volume backup, restore or copy stayed stopped when **Cancel** was pressed twice, or when Pierside itself ended meanwhile. They are started again at its next start.
- **Fixed:** after a cancelled volume backup download, the containers stopped for it stayed stopped for another half a minute.
- **Fixed:** the containers list and **Edit** stood still while a volume backup was running.
- **Containers of a Swarm service** are no longer stopped for a backup, restore or copy: Swarm started another one at once, which wrote to the same volume.
- **Fixed: a volume could stay half replaced when the computer or a server restarted during a restore or copy.** Its old contents were then in a folder inside the volume, and nothing said so. Pierside now puts such a volume right at its next start or when it reaches the engine again, and tells you. If a container uses the volume by then, it changes nothing and says what is where.
- **Fixed: a restored or copied volume lost its folder's owner** when the owner's number was above 2,097,151, as on some company networks. The container could then be refused access to its own volume.
- **Fixed: a new container could be deleted together with what it had written.** When the connection was lost just as **Edit** or **Pull & recreate** started the new container, Pierside later put the old one back, even if the new one had been running for days. A container that has run is kept now.
- **Fixed: Back up volume said "The download has started" also when none had.** It says **Preparing…** until data really comes, and what went wrong if it doesn't. A failed backup is in the notification center too. Starting a second backup no longer ends the first one while it is being prepared.
- **Fixed: Prune networks deleted networks of containers that were created but never started,** for example by a `docker compose up` that failed on a taken port. They couldn't start afterwards.
- **Prune volumes** names the volumes it couldn't delete.
- **Fixed: a volume could stay in use for up to an hour** when the server couldn't be reached just as Pierside finished with the volume's files. The same goes for snapshots of stopped containers: they stayed on the server unseen, with the container's files. What an earlier version left there is removed when you next switch to that server.
- **Fixed:** a double click on **Copy** or **Clone** started two copies of the volume or image. When Pierside can't look at a volume, the copy dialog now says why.

### Security

- **Security: a program on an old port of Pierside can't pass as its backend any more.** After a restart the backend gets another port. A program of another user that took the old one could pass Pierside's check on to the real backend and then receive the key of the session. The check now covers the port.
- **Security: editing a file under Server files could show its old contents to another user of that server.** Pierside keeps them in the server's `/tmp` while it saves, under a name others could work out and prepare. They are in a private folder now, and nothing is written to a file that somebody else has put there. If you edited files with passwords on a server that others can log in to, consider changing those passwords.
- **Security: another user of a server could make Server files change the wrong folder.** With **Use Docker where I have no permission** on, Pierside works as root. Someone who can log in to that server could replace a folder of theirs with a link at the right moment, and what you deleted, changed or uploaded there then happened where the link led. Pierside now checks what Docker really opened, and doesn't follow other users' links with Docker's rights, unless they lead to a folder of their own.
- **Security: in a project's merged logs, one container could hide the other services' lines, or write lines in their name.** Its colours and links end with its line now, and nothing goes over the service's name.
- **Security: a server's registry login could leave your computer unencrypted.** Update checks and tag lists for an SSH engine sent it over plain HTTP to a registry the server lists as insecure, and to `localhost`, which is your computer and not the server. They need HTTPS now and say so. Pulling still works, since the server does that itself.
- **Security:** a registry that redirects to another address could make that address receive your login.
- **Security:** a pull that waited for your registry login went on at another engine, with that login, when you switched meanwhile.
- **Security:** the address that signs in the separate window read a request of any size without a token, also from the local network in the extensions. It reads 1 KB now, and only from your computer.
- **Security:** a removed server's permissions for the root terminal and for Docker under Server files came back when a settings file brought the server back.
- **Security: Compose options from an imported settings file could be used without the promised question.** An env file or extra arguments from the file counted as confirmed as soon as the project was seen running. Pierside asks about them now.
- **Security: Edit and Pull & recreate connected a container again to a network you had taken it off.** It stays off now.
- **Security:** commands run on a server, with their build arguments, were written to the backend's log. The copy Pierside keeps of a damaged engine list, which can hold passwords, is deleted after 30 days, or when you remove an engine or forget its password.
- **Security:** a file name with hidden direction marks could turn round the text of dialogs and messages, such as the question before deleting. These characters are written out now everywhere a file name is shown.
- **The Docker console's history leaves out more secrets:** `--token x`, `--api-key x`, `Bearer x`, Swarm join tokens, passwords for `redis-cli`, `mysql` and `mongosh`, and values of `docker plugin set`.

### AI access

- **Security: AI access could get around some of its limits.** They are now checked against what Docker really runs, not only against what the assistant asked for:
  - A mounted host folder that was replaced by a symbolic link after the container was made is noticed before the assistant starts, restarts or recreates the container. Docker would have followed the link, for example to the Docker socket.
  - The same goes for reading and writing files of a stopped container. A container the assistant controls could put a link in place of the folder mounted there, and the assistant then read or wrote files anywhere on the engine's computer. While such a container is running, files on that folder are refused; start the stopped container, or use the file through the other one.
  - Both hold also when the container that made the link has been deleted since. Pierside remembers which folders an assistant could write to.
  - On Windows, a folder written with other upper and lower case letters (`/mnt/c/Proj` and `/mnt/c/proj`), or by its short name, got around these checks and the one for new mounts.
  - Docker's data folder and socket can't be mounted when they are in another place than usual, nor can a system folder through a volume that points to it.
  - Another image for a Swarm service with secrets, configs or access to the host needs **Run commands**.
  - A container can't take a name that something else on its network already answers to.
  - Images Pierside made for itself and those of extensions can't be used for new containers, which then couldn't be seen or removed.
  - `false` sent as text was taken as yes, for example for deleting a container by force, while the question showed `false`. Such a call is refused now, before you are asked.
  - Compose up and down (SSH engines) act on a whole project, but were allowed when the connection covered only some of its containers. Deleting a project's volumes needs **Delete and clean up** and pulling its images **Pull images**.
  - A new or edited container could join any network. One that only containers outside the connection use needs **See networks** or **Connect networks**.
  - In the list of changes a script wants to make, the text of one argument could look like further arguments. Such values are in quotes now.
  - The Claude Code add-on offered to allow a request for more access that was too long to be seen whole, and sent Pierside's key without checking first that Pierside answers. It needs Pierside 2.9.0 or newer now.
  - A permission taken away while a question waited still counted for that call.

  With **Only deleting, overwriting and running commands**, Pierside now also asks before the assistant starts a container with a writable volume.
- **Security: AI access could cover a container it shouldn't.** When a shared container `web` has a `--link` to a private one, Docker also lists the private one as `web/<alias>`, and Pierside could take that for its name: a connection for `web*` then covered it, and Pierside's pages could show it under that name.
- **Security (AI access):** when the mounted folder of a running container had been replaced by a link, the assistant could learn the type, size and name of files where the link leads, though never their contents.
- **Security (AI access): a line of a project's `.env` file could reach the assistant** although environment values were hidden: Compose quotes it when it can't read the file. The assistant now sees only the file, the line number and what is wrong. The same goes for Pierside's notifications.
- **AI access: a new Swarm service joins only networks its connection may use,** as new containers do.
- **AI access: changing the permissions of a folder with everything in it** is now asked about with **Only deleting, overwriting and running commands**.
- **Fixed: an assistant's script went on after the assistant was stopped,** for up to 4½ minutes. Now it ends when you press Esc in Claude Code or close the session, and a question that waited for its call disappears.
- **Fixed:** when your answer to an assistant's question didn't get through, the question disappeared although nothing was decided. It stays now.
- **Fixed: an assistant's file search said "No matches"** when it couldn't open the files. It says now that some couldn't be opened.
- **Fixed (AI access): engines with the same name.** A call that named one of them went to the first, and the question didn't show which one. The assistant now has to use the engine's id, and questions show it.
- **Fixed (AI access): numbers out of range** were changed silently: `replicas: -1` stopped a service. Such a call is now refused with the allowed range.
- **Fixed (AI access): a new container that couldn't start stayed behind,** for example when its port was taken, and the next try failed on its name. It is deleted now, and the assistant is told why it didn't start.
- **Fixed (AI access): a script's plan and a container that is gone.** If a container is deleted before you allow the plan, the change to it is refused. Before, another container that got its name at that moment could be changed instead.
- **Fixed (AI access):** the assistant's log tools gave a line over 16 KB as several lines, and asked for the last few lines they could return only the end of one. A very long line is cut once now, and says so.
- **Fixed:** adding a connection to Claude Code or Devin CLI again could lose the old entry when it failed, and removing one connection could take out another with the same name.
- **AI access, smaller fixes:**
  - A container name that doesn't exist is told to the assistant at once. Before, you were asked first about a container that wasn't there.
  - A script that waits for your answer no longer keeps other scripts from running.
  - A script's list of changes may rename a container and start a new one under the old name.
  - Stopping or starting a project whose containers take long to stop could end without an answer. The assistant is told now what was done and what is still going on.
  - The assistant is told when older engine events were left out, and a file search keeps spaces at the start and end of its text.
  - A damaged message ended the assistant's connection to Pierside.
  - With **Only deleting, overwriting and running commands**, you are now also asked before a Swarm service is restarted, rolled back, scaled down or given another image: its containers are deleted with the files in them. Scaling up isn't asked about.
  - With environment values hidden, a Compose file no longer shows the options of a logging driver, such as a Splunk token, nor logins in addresses, and an image's history no longer shows build arguments whose value looks like a command.
  - Changing the image, variables or mounts of a container that uses volumes, or the image of such a Swarm service, now needs **See volumes** or **Run commands**: the change could read what is in the volumes.
  - More characters that are drawn as nothing are written out in questions, and so are letters with many marks on top of each other.
- **Fixed (Claude Code add-on): the same connection in two Piersides,** for example the app and the extension. An answer could go to the one that hadn't asked.
- **Claude Code add-on:** a question counts as shown only while it is on screen, so **Allow** can't be pressed for one that was scrolled away. A double click on **Deny** no longer denies the next question too. A code in a container's log can't make another session's question appear. Connections are also found when `CLAUDE_CONFIG_DIR` is set.

### Containers, images and Compose

- **Fixed: Edit and Pull & recreate broke containers that `--link` to the one being replaced.** Docker ties such a link to the old container, so the linked containers could never be started again, and Pierside reported success. They are named in the question now and recreated too, also through Compose.
- **Containers that share a network stay together.** When a container is replaced, everything that depends on it follows, also containers that share the network of one that shares it. They keep the image they run; before, they could change to another version or lose their network when their tag had moved or was gone.
- **Fixed: updating a single Compose service cut off the services in its network** (`network_mode: service:vpn`, for example). Compose recreates them too now, and the question names them.
- **Fixed: updating Compose containers did more than its question said.** **Pull & recreate** and **Update** also used the options you saved for Up, such as `--remove-orphans`, which deletes other containers. They now take only the env files, profiles and `--scale`, and the question shows the exact command.
- **Fixed: Restart on a Compose project ran finished `docker compose run` containers again,** for example a migration or an import. The same goes for starting and restarting a project through AI access.
- **Fixed:** a container with a volume at a path like `/data/` was stopped by every edit or update, which then failed.
- **Fixed:** a container published on a port range (`-p 8000-8010:80`) couldn't be edited. Ranges can be typed in Run and Edit now.
- **Fixed:** **Pull & recreate** forgot `--platform`.
- **Fixed: a half-filled row in Run or Edit was ignored.** A volume without its container path was left out and the container started without it; clearing the path of an existing volume removed it. Pierside says what is missing now. The same goes for ports, variables and labels.
- **Fixed:** ports and volumes typed right after opening **Run** were replaced by the image's own.
- **Fixed:** when an **Edit** without a restart failed halfway, for example because the new name was taken, it couldn't be saved again. The links to the Compose file in that dialog ask before they drop your changes.
- **Fixed: a half-typed container name was saved** when you clicked elsewhere or switched to another window. Only **Enter** renames now.
- **Fixed:** Edit could refuse a container with several `--link`s as "changed meanwhile".
- **Fixed:** **Cancel** in the first moment of **Pull & recreate** closed the dialog, but the container was still replaced.
- **Fixed: an image scanned on this computer could count as scanned on a server with another processor architecture,** which runs another content under the same ID. Results from before count for your local engine's architecture, so images on such a server have to be scanned there once.
- **Fixed: Compose on a server waited for ever when it had a question,** without showing it. It now goes on without the change, or stops with a message. A volume whose description changed in the Compose file is never deleted; the dialog says that it was kept.
- **Fixed:** a failed Compose run said that the Compose file was missing when it was another file, such as a Dockerfile.
- **Fixed:** Compose projects whose options were last saved in 2.7.2 or older ignored the env files they had been started with.
- **Fixed:** log lines longer than 16 KB had Docker's timestamps in the middle, and the rest of one over 64 KB was shown at the wrong place in merged logs.
- **Merged logs** mark every row that continues a long line with ↪, so a line can no longer look as if it came from another service.
- **A service whose logs can't be read is named in merged logs,** with the reason (for example `--log-driver none`). It was just missing.
- **Fixed:** changing a log setting while much was being printed showed lines twice.
- **Fixed:** the Docker console refused commands such as `exec web ls -lt`, whose `-t` belongs to `ls`, and `run -dit`, which waits for no input.
- **Fixed:** a tab character in a command copied for bash could be lost when it was pasted.

### Files

- **Fixed: an unsaved change to a file was lost without a question** by **Change…** and **Update and restart** in About, and by **Apply and restart** and **Compact disk** in the settings of Pierside's engine. They ask first now, like everything else that leaves the page.
- **Uploads can be cancelled** in the file browsers. Reloading the window or switching the engine asks first when an upload is running, and files dropped meanwhile wait for the ones before them.
- **Fixed:** saving a file changed single carriage returns in it to new lines.
- **Fixed:** the window stood still for several seconds when a long YAML file with many keys was opened in the editor.

### Several engines and servers

- **Fixed: an SSH engine that was away when Pierside started never came back.** The page said "Pierside keeps retrying", but only switching to another engine and back helped. Now it connects as soon as the server is there. A server whose Docker hangs no longer keeps Pierside from starting.
- **SSH engines recover faster after a network change** (VPN, Wi-Fi, sleep). Pierside notices a dead connection after about 25 seconds; before, everything stood still for up to 2 minutes, shown as connected.
- **Switching engines asks first when it would lose something,** also in another window: changes in a snapshot shell not written to the container yet, or a folder on the server that is just being deleted.
- **Fixed: switching engines ended a build, push or Compose run on the server halfway,** and left an image copy hanging for ever. They go on now, and tell you when they are done.
- **Fixed: a build, push or Compose run whose connection to the server was lost was reported as failed.** It may still be running there, and Pierside says so now.
- **Fixed: a shell that lost its connection to the server kept running in the container,** with everything started in it. Pierside ends it when the server is back.
- **Fixed: hanging commands could block a server.** With a dead network drive on the server, each look at it left a command behind, until files, performance and Compose on that server all failed with "500". Pierside ends them now, or goes on over a new connection.
- **Fixed: deleting a big folder on a server stopped after 60 seconds,** half done, and so did changing its permissions with everything in it. Both now take as long as they need.
- **Fixed:** leaving **Server disk** broke off what **Server files** was doing.
- **Fixed:** uploading into a folder below a private one on a server failed with "Uploading failed (2)".
- **Fixed:** when **Save and switch** couldn't connect to the new engine, nothing said so.
- **Fixed:** a switch that couldn't be saved, or to an engine removed meanwhile, left Pierside half switched. **Forget** now also stops a sign-in that is just under way.
- **Fixed:** alerts were lost while the background watching of the engine you have open reconnected.
- **Fixed:** the record of a build on this computer was lost when another window switched the engine; **Update database** could update the wrong engine's; after another window had switched away and back, lists stayed as they were.
- **Fixed:** after another window switched the engine, a page could show the other engine's volumes, images or files of the same name for a moment.
- **Fixed: a port that is open only on the SSH server itself** (`-p 127.0.0.1:…`) was shown as a link, which on the Ports page led to your own computer. It is plain text now; use **Forward a port** to reach it.
- **Fixed:** a port forward was deleted when the engine answered with an error just as Pierside checked it.
- **Fixed:** a port forward you removed could start again at that moment and stay, without being listed.

### Desktop app

- **New: the `pierside` command (desktop app, Windows).** `pierside start`, `pierside stop` and `pierside status` control Pierside from a terminal or a script. `pierside start --wait` returns when the engine can be used, so a script can go on with `docker --context pierside compose up -d`. Open a new terminal after updating. See [The pierside command](docs/desktop-app.md#pierside-command).
- **Desktop app: quitting asks first** when a file you edited isn't saved or an upload is still running, also from the tray icon.
- **Fixed: Pierside could forget its settings, and with them the chosen engine, after a power cut.** It then started on another engine, where your containers and Pierside's own settings seemed gone. It now keeps a copy of the file and uses that; without one, it asks which engine to use instead of taking another.
- **Fixed: after an update, Pierside could come back minimized** when it had been started at sign-in. The first start of a new version shows the window now.
- **Fixed: the desktop app could no longer start its backend** after a crash followed by `docker network prune`. It makes the container again now; your settings are kept.
- **Fixed:** the desktop app restarted its backend again and again when Docker couldn't run commands in it. It tries once now and then tells you that AI access won't work.
- **Fixed:** one broken connection to Pierside's backend sent the desktop app to its start screen and ended shells and edits. It checks first now whether the backend still answers.
- **Desktop app: an engine on another computer is left alone.** With a Docker context on a server (`ssh://`, `tcp://`), Pierside could delete and recreate its backend there again and again. It now says that it can't work that way, and what to do instead, before it downloads or creates anything there.
- **Fixed:** links that programs print as links did nothing in the shell and the logs of the desktop app. They open in your browser now, after Pierside has shown you the real address.
- **Fixed:** starting or stopping a Compose run could freeze the desktop app's window for up to 20 seconds, and a run stopped in its first moment could go on in the WSL distro.
- **Update and restart** says what it ends.
- **Fixed (Windows):** after installing a newer version by hand, a terminal that used Pierside's engine was silently back on Docker's default. Pierside offers to switch it again.
- **Fixed:** pressing **Cancel** in the uninstaller while Pierside was running left it installed, but without its docker context and its commands for the terminal.
- **Desktop app, smaller fixes:**
  - Reloading the start screen while the list of engines was open stopped the start for good.
  - A Compose run or build that doesn't end by itself is stopped before Pierside quits (Linux), and also when another installer closes Pierside.
  - A program that prints for ever without a line break could use up the computer's memory.
  - When WSL gave no answer for a moment, a downloaded engine update could be thrown away and downloaded again.
  - The docker CLI's update was downloaded again at every start while a terminal still used the old one, and an update cut off halfway left no `docker` at all. The uninstaller removes what such an update left, and the `pierside` docker context also when there is no `docker` command.
  - Pierside's engine no longer accepts new address pools from 172.16 to 172.31, where WSL's own network may be after the next restart. A pool you already use stays.
  - Switching **Settings → Terminal** off and on again said that another program uses the connection.
  - Mounting a folder of a drive that Pierside's engine can't use, such as a network drive, says so instead of "invalid volume specification".
  - `pierside stop` and `pierside start` wait until Pierside has really ended, also in a second Windows session. `pierside start` doesn't reload the window of a Pierside that is only slow.
  - If you take the folder of the `pierside` command out of your `PATH`, an update doesn't add it again.

### Pierside's own engine

- **Fixed: Windows folders couldn't be mounted from a terminal on Pierside's own engine.** `docker --context pierside run -v C:\…` and Compose projects with folders such as `./data` failed with "invalid volume specification" or "invalid mode". Git Bash's way to write them, `/c/Users/…`, works too.
- **Fixed: stopping Pierside's own engine cut off containers that need longer than 30 seconds,** such as a large database, and still called it a clean stop. Each container gets the time it asks for now, up to 5 minutes, and Pierside says so if one had to be ended. While Windows shuts down, there are still only about 20 seconds.
- **Fixed: a Docker setting could lock you out of Pierside on its own engine,** for example `userland-proxy`. Such settings are refused now, and one you had saved is taken out at the next start. If Pierside doesn't open after any other change of the settings, the start screen offers **Put the earlier settings back**.
- **Fixed:** with WSL's mirrored networking, containers on Pierside's own engine couldn't reach a VPN or a second network card.
- **Fixed: quitting Pierside, or shutting Windows down, while its engine restarts with new settings** could put the old settings back, or start the engine again and cut off its containers. The new settings are now tried at the next start.
- **Fixed: Pierside's own engine couldn't be installed any more** when the computer had restarted during its installation. The unfinished one is now removed and installed again.
- **Pierside's own engine keeps its log short:** above 10 MB, the last part moves to `pierside-engine.log.1`. An engine that has run for months had one of many megabytes.
- **Fixed: progress bars that stopped just before the end.** The download of Pierside's engine and of the docker CLI stopped at the last update before it finished, and the app's own update closed the window before its bar was full. When pulling an image, layers that were already there or are very small kept a moving bar although they were done.

### Also fixed

- **An error in one page or dialog no longer empties the whole window.** It shows what happened, and the rest keeps working.
- **Swarm, Ports and Engines show errors.** They showed an endless spinner or an empty list. On a slow engine, the Swarm pages no longer send more and more requests.
- **Drain asks first** on the Swarm page, and says so when it stops every service.
- **Fixed:** **Initialize swarm** stayed disabled after it had failed.
- **Fixed:** the **Stats** tab stood still after a lost connection, looking live. It says so now and connects again.
- **Fixed:** a list could show an older state again, or not change at all while much was happening on the engine.
- **Fixed:** a busy window could lose its container list until something changed.
- **Fixed:** **Unmute** could undo a mute just set in another window.
- **Fixed:** importing settings mixed up terminal commands with the same name for different containers.
- **Fixed:** the tag list said that a private Docker Hub repository doesn't exist. Pierside reads it with your docker login now.
- **Fixed:** in a low window, or with the terminal open, the last items of the sidebar couldn't be reached.
- **Servers, volumes and settings, smaller fixes:**
  - **Ctrl+P** works at once in the Exec tab and the root terminal, and Ctrl+P Ctrl+Q no longer ends the session with everything in it.
  - Files opened with Pierside's help show the server's own user names; before, they could show another system's. A volume's files show numbers.
  - On servers with an old BusyBox, **Server disk** showed no sizes and the file search found nothing.
  - A size measurement that was stopped or lost its connection no longer shows an empty size.
  - A restore or copy into a new volume that was cut off is reported. When Pierside finishes a cut-off restore by itself, the volume's folder gets its owner and permissions too.
  - The backup and copy dialogs say what Docker leaves out: access control lists and extended attributes.
  - **Edit** and **Pull & recreate** keep a container that uses the image's entrypoint without the image's command as it is.
  - "Engine can't be reached" is marked as read when the engine answers again, also when Pierside was restarted meanwhile.
  - Two vulnerability scans that ended at the same moment could lose a result.
  - The preview of a settings import lists each server that would get Server files or the root terminal, each port forward and each public address. A damaged file is always reported as damaged.
  - Compose's warning about a variable that isn't set could show the assistant a piece of a password.
  - A paused container, or one that Docker keeps restarting, counts as using its volume. A copy or restore could replace the files under it before.
  - A `.tar.gz` made of several parts, as some backup programs write it, can be restored.
  - The end of a restore is in the notification center.
  - A replacement or transfer that was cut off is finished however long the engine stays away; Pierside gave up after 19 minutes. If it needs you to sign in first, it says so.
  - A settings file that can't be read for a moment is no longer overwritten, and one with unexpected contents no longer keeps Pierside from starting.
  - **Delete** on a Compose project names the networks that couldn't be deleted.
  - An upload cut off by switching the engine no longer leaves a hidden file behind.
  - A folder with hundreds of thousands of files opens again. Pierside shows the first 2,000, finds the others by name, and says when there are too many to list.
  - A server or registry that answers without end, or with nonsense, can no longer use up the memory or stop the other update checks.
  - A remote port forward that couldn't start left a Docker network behind.
  - **Engines at a glance** showed an engine as not reachable for a moment when a container ended just then.
  - When the login for a registry over plain HTTP isn't sent, the message says that the engine has to list the registry by its name.
- **Interface, smaller fixes:**
  - Two separate windows no longer undo each other's view settings.
  - **Edit connection** in AI access shows until when a connection is trusted, and the same period can be chosen again to renew it. It always said "30 days" before.
  - Cancelling **Delete** for several containers, images, volumes or networks keeps them selected.
  - A project whose containers are all paused says "Paused" on its page, and the **Health** tab says when no check has run yet or the last one failed.
  - **Compose down:** the **Env files** field no longer disappears while you change it.
  - **Edit:** pressing **Stop pull** too late no longer claims that nothing was changed.
  - **Forward a port** keeps the local port you typed.
  - The licences dialog reads its files again after a failure.
- The Python packages in Pierside's image are fixed by version and checksum.

## 2.8.0 - 2026-12-25

No new pages this time: Pierside was reviewed from end to end for bugs and security, and this release is what came of it. Your data is safer when something goes wrong halfway, other programs and containers can get at less, and AI access shows you all of what you allow.

After updating:

- **Volume backups** made while containers were writing to the volume are worth making again: they could be incomplete.
- **Compose:** Pierside may ask once per project before it reads its file, also for projects that are down.
- **AI access connections with a token:** add them to your assistant again with the key button, so that the token is no longer in a command line.

### Your data

- **Fixed: a volume backup could be incomplete without a word.** When a file in the volume got shorter while it was being read (a log being emptied, a database cleaning up), the backup ended at that file and the download still looked fine. Now the download fails, and the notification center names the file. Backups made while containers were writing to the volume are worth making again. Restoring refuses a backup that isn't whole.
- **Restore and copy keep a volume's old data until the new data is there.** Restoring into a volume, or copying with **replace its contents**, emptied the volume first, so a wrong or cut-off file, a lost connection or a cancel left it empty, and an empty file even counted as a success. Now the new contents are unpacked beside the old ones, which are deleted only at the end; if anything goes wrong, the volume is as it was. The volume needs room for both meanwhile.
- **Fixed: containers started with `--rm` could lose their data.** Docker deletes such a container, with its unnamed volumes, as soon as it stops. **Edit**, **Pull & recreate** and the assistant's recreate now refuse it instead of stopping it (changes that apply without a restart still work), and a volume backup, copy or restore no longer offers to stop it. Backing up its unnamed volume that way gave an empty backup and deleted the original.
- **Copying into a volume that running containers use** no longer replaces its contents under them. Pierside names the containers and offers to stop them during the copy.
- **Compose down never opens with "Also delete the project's volumes" ticked** from last time.
- **Prune keeps what a stopped container or an extension needs.** Pruning networks also removed those of stopped containers, which then couldn't start. **Disk usage → Remove stopped containers** and **Remove unused images** also removed those of extensions, Kubernetes and Pierside itself.
- **Deleting a Compose project from a filtered list says everything it deletes.** With a search or **Only show running containers** on, the question counted just the containers in view while all of them were deleted. It now names the hidden ones, and the row shows "1 of 5 containers".
- **Copying a volume or image to another engine:** opening the dialog for a second one while a copy was running could keep the first one's target and **replace its contents**. Each copy now has its own form, and a short loss of connection no longer leaves the dialog stuck.
- **Fixed: settings that couldn't be read once were lost with the next change** (AI access connections, saved commands, watched engines and others). A damaged file is now kept as a copy.
- **A click beside the Edit dialog or the engine settings,** or Esc, asks before it throws away what you typed.
- **Fixed:** cancelling a volume backup, copy or restore while it was still stopping a container could leave that container stopped.
- A container that can't be started again after a volume backup, copy or restore now shows up in the notification center.
- **Fixed: opening the files of a volume that was just deleted made it again,** empty.
- **Fixed: long work on a volume's files broke off** when its helper container was an hour old.
- **Fixed: a volume you had only looked at stayed in use** for an hour, so it couldn't be removed.

### Security

- **Desktop app: another program can no longer pose as Pierside's backend.** On a computer with several users, a program of another user (or, on an engine in WSL, a container with host networking) could listen where the app looks for its backend, receive its session token and show its own page in Pierside's window. The app now sends the token only to a backend that has proved it is Pierside's, checks again before a reload and after a lost connection, and uses 127.0.0.1 instead of `localhost`.
- **Security: other containers can't use a port forward to an SSH engine.** In the desktop app, any container on the default network could reach the forwarded service through Pierside's SSH connection.
- **Security: registry logins stay away from plain HTTP,** except on `localhost` and for registries your engine lists under `insecure-registries`. An access token is no longer sent on when a registry's login address redirects to another host.
- **Security: AI access tokens are no longer in the command line** of the running assistant connection, where other users of the computer could read them. Add existing token connections again with the key button to change them.
- **Security: copied Compose and build commands** are for PowerShell on Windows, like Copy docker run, so a folder or file name can't run anything when you paste them. Commands for an SSH engine are for the server's shell.
- **Security: Copy docker run** on Windows copies a command for PowerShell. The old one was quoted for Linux shells, so a container's label or variable could run commands when it was pasted into PowerShell or cmd. **Copy docker run (bash)** still gives that one.
- **Security: a container can't hide its log lines** or put escape characters into text you copy from the log.
- **Security: other fixes.** Links to anything but web pages and mail aren't opened from the app's window. An upload to a server that replaces a private file stays private while it arrives. A server's oversized answers, crafted settings files and crafted Compose files can't fill the memory or freeze the window. Adding an AI connection for one project never starts a program from that project's folder.
- **Import settings: a changed file can no longer send your SSH password to another server.** Only the passwords and keys in the file were encrypted, not the addresses, so somebody who could change the file could redirect them. The addresses are now sealed together with the logins, a changed one is refused, and the import shows each new engine's address and host key fingerprint. Files without that proof, such as those from older versions, still import once you confirm the addresses.
- **Import settings: see what a file brings before you import it.** The preview only counted things. It now warns about AI access connections that can do a lot, shows what a connection would gain when you replace the one you have, and lists commands, Compose projects and scanner sources in full.
- **Compose: an image can no longer choose which file runs.** Pierside learns where a project's Compose files are from labels on its containers, and an image can carry such labels. A container of a bad image could so replace the file behind a project's **Up**. Now only labels written by Compose itself count. When Pierside can't tell, or the file is on another computer, it shows the file and asks once before reading it; projects that are down when you update are asked about once too, and so are running ones whose image was built or pulled again since. The AI's Compose tools refuse such a project until you have confirmed it.
- **The Docker console doesn't save commands with passwords or variable values,** and exported settings leave out its history and the last build's options.
- **Desktop app: a container that only has Pierside's name is no longer taken for its backend.** A container called `pierside-app` that Pierside didn't make was used, with its page shown in Pierside's window, or removed without a question. Now the start stops and says so, and AI assistants can't use that name.
- **Desktop app: the `pierside` docker context is safe while Pierside is closed.** On a computer with several users, another user could take the engine's place then and receive registry logins and build files from your terminal. The context now leads nowhere until Pierside serves the engine again, and Pierside says so when another program is in the way.
- **Desktop app: an update must be signed for the version it says it is.** An older, genuine installer can no longer be offered as a new version.
- Desktop app: the backend's session token is no longer in the arguments of a `docker` command, where other users of a Linux computer could read it.

### AI access

- **AI access: a question shows all of what you allow.** Before, the text of an action was cut at 500 characters without a sign, so the end of a long command, or a folder or user given after it, could go unseen. Now every argument is shown, with the content of files to be written (its first 20,000 characters, and how many are missing), the container's id, image and age, and a script's lines wrapped and numbered. Characters that can't be seen are written out. An action too long to show is refused.
- **AI access: your answer counts for the container you saw.** An action went to whatever container had the name when you answered, so a rename or a new container in between could send it to another one. The question also warns when an assistant has renamed the container lately.
- **AI access:** "Allow all … of this script" no longer covers the same tool on another engine, or one with more reach (a folder of the host, replacing the container).
- **AI access: editing a connection saves only what you changed.** An open dialog could undo what was allowed or taken away meanwhile; now it tells you and shows the current values. Containers, projects and paths are separated by lines only: an entry with a comma used to be split into two when the connection was saved again.
- **AI access:** an assistant's edit that would recreate a container on a newer image, or together with containers in its network, must say so in the action you are asked about.
- **AI access: hidden environment values can't be read through an edit any more.** A connection that may edit containers and read logs could make a container print them. Changing variables, the image or adding volumes on a container with such values now needs **Run commands** or the option to show values; the same for a Swarm service's image.
- **Security: AI access.** The menu under **Allow longer** closes when another question comes, so a click can't answer that one. **Show the values of environment variables** is a choice of its own now and no longer stays on unseen. A planned script stops when you change the connection to ask about more while its plan waits.
- **AI access, more limits:** a Swarm service an assistant creates can't join the host's network. The options of a volume, such as a network share's password, are hidden like environment values. A volume or folder used by a container with hidden values can be mounted read-only only. With **Only deleting, overwriting and running commands** you are now also asked about a Compose up that removes or recreates containers, and about stopping a container that was started with `--rm`.
- **AI access:** build arguments and values with spaces in an image's history are hidden like other environment values, and WSL's own system folders can't be mounted.
- **Fixed: an AI script that calls tools from several threads** could get another call's answer.
- **Claude Code add-on (experimental):** an action too long to read there can only be denied there and is allowed in Pierside, and a double click no longer also answers the next question.

### Containers, images and Compose

- **Edit and Pull & recreate finish what they started.** Switching the engine, closing Pierside or losing the server in the middle could leave a container stopped under another name. It is now put back, or the update finished, as soon as Pierside reaches the engine again, and the notification center says so.
- **Edit and Pull & recreate keep containers that share a network.** Containers started with `--network container:<name>` (behind a VPN container, for example) stopped working for good when that one was replaced, and couldn't be edited themselves. They are now named in the question and recreated with it.
- **Edit no longer changes the image without a word.** When a newer image had been pulled under the same tag, any edit that recreates the container also moved it to that image. The dialog now says so and can keep the one it runs.
- **Edit keeps all options.** A cleared entrypoint, a fixed MAC address, a network's gateway priority, and what a mount has besides its path (`z`, a subpath, a tmpfs size) were lost by a recreate or a change of that row. Values and commands with several lines are kept and can be pasted.
- **Compose: Up and Down keep how a project was started.** `--env-file` and `--project-directory` from the terminal were forgotten, so **Up** could recreate containers with missing or other values. Both are now kept, and the env files can be seen and changed in the dialog.
- **Fixed: Pull & recreate used the settings from before the pull,** so a rename or a new limit made while a long pull ran was undone.
- **Fixed: starting a container connected it again to a network you had taken it off.**
- **Fixed: an image that declares a volume couldn't be run from the Run dialog** without naming a volume or removing the row.
- **Fixed: arguments with quotes inside a word** (`--label="a b"`) were split in the wrong place in Run, Edit, Build and Compose options.
- **Build dialog:** a note that build arguments end up in the image's history, and what to use for passwords instead.
- **Fixed: the tag list in the Pull dialog** could keep asking a faulty registry without end.
- **Older versions stay installable.** The images of all releases are now kept, from 2.4.0 on (on Docker Hub from 2.6.0 on); before, only the newest few were, and an older app that couldn't download its own blamed the internet connection.

### Files

- **Files: unsaved changes are no longer lost without a question.** Going to another page, switching the engine or reloading dropped an open edit, and so did a restart of the container. Pierside now asks first, and an edit stays open when its container restarts, stops or is removed. What you type while a file is being saved also stays.
- **Saving a file asks before it overwrites someone else's change:** when the file was changed, deleted or created on the server or in the container since you opened it, Pierside says so and keeps your text.
- **Files: replacing a file by an upload keeps its owner and permissions.** A private file became readable for everyone, a script could no longer be run, and a link turned into a file. An upload onto a link is now refused, with the path it leads to.
- **Files: a full disk no longer destroys the file you save.** Its old contents are put back, also on SSH servers.
- **Fixed: Files could delete the wrong file, or say "deleted" for one that was still there,** when a name held a line break or wasn't in UTF-8. The first now show under their real name, the second are listed only.
- **Fixed: changes to a stopped container's files could vanish.** When a folder the container mounts was deleted from the computer, an edit or upload under it was reported as saved. It is now refused.
- **Fixed: deleting or changing permissions of a big folder** in a volume or a container without a shell stopped after a minute, half done.
- Files: a program in a container can no longer use an upload or a new folder to become the owner of another file.

### Several engines and servers

- **Two windows: an action can no longer land on the wrong engine.** When one window switched to another engine, a second window still showed the old one's volumes, images, networks and projects, and deleting one there deleted the one of the same name on the new engine. Now such an action is refused, also when the switch comes in the middle of it, and the second window starts over on the new engine. It waits, and says so, while a dialog is open, a file isn't saved or a command is running in it.
- **Fixed: port forwards to SSH engines in the desktop app** didn't carry any data. A forward also comes back when its helper container was removed, and reaches a port that is published on one address only.
- **Fixed: a push, build or Compose run on a server that had already finished** was shown as stopped when you pressed Cancel at the end.
- **Fixed: server file downloads that were cancelled** kept a session on the server; after ten, nothing over SSH worked until a reconnect.
- **Root terminal:** what runs in it now also ends when the connection to the server is lost, as it says, at the latest after 15 minutes.
- **Alerts:** a Swarm service whose tasks run out of memory or are unhealthy is one alert that can be muted, not one for every new container. A server with a dead network mount no longer collects hanging `df` processes; Pierside says so once and goes on watching memory and load.
- **Fixed: merged logs stopped for good** when the engine couldn't be reached for a moment, and a server's Compose run, build or push was shown as failed although it went on.
- **Fixed:** opening the notification of a local Compose run while on a server showed the server's project of the same name. Pressing Enter on a notification's small buttons also opened the notification.

### Desktop app

- **Desktop app: a port that is already in use no longer stops the start.** When another program holds the port Docker picked for the backend, which Docker in WSL doesn't notice, Pierside moves its backend to a free one. Before, every start failed after a minute.
- **Desktop app: an open window stays on its engine.** When the docker command's current context changed while Pierside was open (`docker context use`, or Docker Desktop starting), Compose, pushes and the console went to the other engine while the window still showed the first. They now stay on the window's engine; the next start follows the change.
- **Desktop app: Docker's settings file stays whole.** When `config.json` couldn't be read for a moment while Pierside added its folder for Compose, it was replaced, with your registry logins and other settings gone. The same is fixed for the user's `Path`.
- **Desktop app:** choosing another engine while Pierside is starting no longer sends the rest of that start's steps to the newly chosen engine.
- **Fixed: Pierside could disappear when Windows refused to start an update's installer** (a virus scanner or a company policy), and couldn't be opened again until its process was ended. It now starts again and says why the update wasn't installed.
- **Fixed: Install WSL… asked for a Windows restart although nothing was installed** when you said no to Windows' permission prompt, or when the setup couldn't start. It now says what happened.
- Desktop app: the small helper that sets up AI clients is built with a current version of Go, which still gets security fixes.

### Pierside's own engine

- **Pierside's own engine: networks with an address range of their own work and are separated.** Containers in a network with its own `subnet:` (as in some Compose files) had no internet, and could reach containers in other such networks. Both are fixed, also for networks with IPv6, which could reach each other over it.
- **Pierside's own engine: an update that is cut off is finished at the next start.** The update replaced the very programs it ran on, so a crash or power cut in the middle could leave an engine that no longer started. The new version is now unpacked and checked beside the old one first, and puts itself in place with tools of its own.
- **Pierside's own engine: a failed download no longer stops Pierside from starting.** When the new version of the engine can't be downloaded (you are offline, for example), the engine you have starts, **About** says why, and the next start tries again.
- **Pierside's engine:** a start that takes longer than a minute, with many containers on a slow disk, no longer counts as failed, so good settings aren't taken back. When Windows can't remove the engine at an uninstall, its data stays and you are told how to remove it.
- **Pierside's own engine: log settings that can't work are refused.** Choosing another log driver kept the size limits, with which the engine didn't start, and a mistyped size stopped every new container from starting.
- **Pierside's own engine: compacting its disk runs nothing another program can change.** The commands for Windows' `diskpart`, which run with administrator rights, were in a file that any program of yours could rewrite just before. They are now in a new folder only administrators can write to.
- **Fixed: saying No to Windows' permission prompt while compacting the engine's disk** was reported as a failure, with garbled letters on a Windows that isn't in English. Pierside now says that nothing was compacted because permission was refused.
- Pierside's own engine: containerd 2.4.4.

### Also fixed

- **Fixed: Pierside could run out of memory** through very long log lines, a registry's oversized answer, an image with a huge package list, a container whose shell prints without end, or an AI script. Each now has a limit, with a message that says so.
- **Fixed:** a notification marked as unread became read again when the notification center closed.

## 2.7.2 - 2026-12-20

- **Desktop app on Windows: shutting down Windows stops the containers on Pierside's own engine cleanly.** When you shut down, restart or sign out while Pierside runs, also in the tray, it now stops them as `docker stop` would. Before, they were cut off. Windows waits for this, up to 20 seconds, and may show "Stopping the containers on Pierside's engine" meanwhile. If Pierside itself crashes, the engine now stops its containers cleanly too.

## 2.7.1 - 2026-12-19

- **Fixed: "wsl.exe - Application Error (0xc0000142)" when Windows shuts down while Pierside runs.** With Pierside's own engine, also in the tray, shutting down, restarting or signing out of Windows could show this error. Pierside now starts nothing more while Windows shuts down. The engine's containers are still cut off then instead of being stopped: choose **Quit Pierside** in the tray icon's menu before you shut down.

## 2.7.0 - 2026-12-19

- **Desktop app on Windows: closing the window can keep Pierside in the tray.** The first time you close the window, Pierside asks whether to quit or to keep running next to the clock. In the tray, Pierside's own engine (or your WSL distro) keeps running with its containers, and port forwards, AI access and desktop notifications go on. Click the icon to open the window again; its menu quits Pierside. **About → When I close the window** changes the choice, and with it **Start minimized** starts Pierside in the tray. See [Closing the window](docs/desktop-app.md#closing-the-window-windows).
- **Desktop app: an update stops Pierside's own engine cleanly.** Installing an update on Windows ended the app without stopping the engine's containers first.
- **Desktop app: a busy engine no longer fails the start.** When the engine answered too slowly, Pierside took its backend container for missing and stopped with "Pierside's backend couldn't be created". It now asks again, and the start screen keeps retrying by itself.

## 2.6.0 - 2026-12-18

- **Pierside fits smaller windows.** It now works down to 900 pixels wide (the desktop app's smallest window), also at 125 % or 150 % display scaling: the sidebar collapses by itself in a narrow window, the bottom bar shows its buttons as icons, the tabs of a container's (image's, volume's …) page scroll instead of being cut off, and the buttons at the top of such a page move under its name. In the file browser (a container's Files, a volume's stored data, Server files) an opened file slides in over the list when there is no room beside it (Esc or a click on the list closes it), the list leaves out Modified and Mode when narrow (permissions are then on each row's lock button), names no longer break letter by letter, and the file's header keeps its name, showing its buttons as icons and the rest in a **⋮** menu.
- **SSH engines: passwords and passphrases only until Pierside restarts.** When you add an SSH engine or sign in to it, **Remember** decides whether its password or key passphrase is saved; unticked (the default), Pierside keeps it only in memory and asks again after it restarts. Keys stay saved until you remove them. The engine's **⋮** on the Engines page forgets the password or passphrase or removes the key. An engine Pierside can't log in to is shown as **Signed out** (Engines page, Engines at a glance, the active engine's views), with **Sign in…**; a watched one isn't watched meanwhile, and you are told once. A password or key the server refuses is never tried again by itself, so a server that blocks addresses after failed logins doesn't lock you out. See [Signed out](docs/remote-engines.md#signed-out).
- **Export and import your settings.** **About → Your settings → Export…** saves your SSH engines, AI access connections, terminal commands, Compose projects, alert settings and more in one file; **Import…** in another Pierside (the desktop app, an extension, the app on another local engine, another computer) shows what it would change and takes it over, without deleting anything there. SSH keys and passwords go along only if you choose, encrypted with a password of yours. An SSH engine without its key or password gets **Sign in…** on the Engines page. See [Move your settings](docs/install.md#move-your-settings).
- **Desktop app: Pierside's own engine from your terminal.** While Pierside runs on its own engine, `docker --context pierside ps` (and Compose, Buildx, `docker run -it`) works in any terminal, as with Docker Desktop. Pierside creates the docker context `pierside` by itself, but never makes it your terminal's default without asking: it offers once to switch (`docker context use pierside`). On a computer without a `docker` command, Pierside downloads the Docker CLI with Compose and Buildx, in the engine's versions, and adds it to your `PATH`. **About → Pierside's engine → Settings… → Terminal** shows the state and switches it off. See [From your terminal](docs/desktop-app.md#from-your-terminal).
- **Fixed: SSH keys with a passphrase in OpenSSH format** (what `ssh-keygen` makes by default) couldn't be opened ("OpenSSH private key encryption requires bcrypt with KDF support"). They now work like keys in PEM format.
- **Fixed: the desktop app's start screen stopped counting while it unpacked a new version** (for example at "Unpacking: 14 of 18 layers") although the download had finished.

## 2.5.0 - 2026-12-17

- **Desktop app: settings for Pierside's own engine.** **About → Pierside's engine → Settings…** changes the engine's Docker settings (registry mirrors, insecure registries, log driver and log limits, or any other setting as JSON), checked before anything restarts. If the engine doesn't start with them, the settings before are put back. **Reset to defaults** empties them. The settings survive engine updates. The engine's address range can be changed too, while the engine has no networks of its own. **Disk** shows how large the engine's disk is and compacts it, so the space freed by deleted images and containers goes back to Windows: optionally after clearing the build cache, untagged images and stopped containers, with Windows asking for administrator permission. **Resources** shows the memory, processors and swap WSL gives the engine, and where to change them. When Pierside runs on the engine, a change restarts it through the start screen and Pierside then says how it went. See [Engine settings](docs/desktop-app.md#engine-settings).
- **Edit a container.** **⋮ → Edit…** (and **Edit settings** on a container's page) opens the container's settings, filled in: name, image and tag, ports, volumes, environment variables, restart policy, memory and CPU limits, and under Advanced the command, entrypoint, networks and labels. Before you save it says whether the change applies at once without a restart (restart policy, limits, networks, name) or recreates the container. A recreate keeps the volumes and port forwards and puts the old container back if the new one fails. A port you stop publishing is no longer exposed either, unless the image exposes it itself. Files changed inside the container that a recreate would lose are listed first, with the option to keep the old container stopped as `<name>-before-edit`. Compose containers can be edited too, with a reminder that the next `compose up` puts the Compose file's settings back. The **Run** dialog has the same new settings. See [Edit and rename containers](docs/edit-containers.md).
- **AI access: edit containers.** The assistant can now change a container's settings with **edit_container**: name, image, environment variables, ports, volumes, networks, restart policy and memory and CPU limits. It gives only what changes, so everything else stays, including settings it can't see, such as hidden environment values. Before, it had to delete the container and run a new one, and whatever it didn't copy was lost. Changes that need a recreate keep the volumes and put the old container back if the new one fails. A container with changed files inside is kept, stopped, as `<name>-before-edit`. Compose containers are refused unless the assistant is told to go ahead anyway. A new image, environment variables or volumes for a container with more rights than the assistant could give one itself (privileged, the Docker socket mounted, the host's namespaces) need the **Run commands** permission. With **Ask before each action** set to **Only deleting, overwriting and running commands**, Pierside asks only before an edit that recreates the container. See [AI access](docs/ai-access.md).
- **Fixed: recreating lost a volume created with `--mount type=volume,target=…`.** Such an unnamed volume was replaced by a new, empty one when Pierside recreated the container (Pull & recreate, Edit, the assistant's recreate). It is now mounted again, and the Edit dialog no longer refuses to save such a container.
- **Fixed: the Edit dialog cut off the top of the Container name label.**
- **Rename a container.** Click its name at the top of its page, or **⋮ → Rename…**. It keeps running, and its port forwards follow.
- **Pull & recreate** now gives the new container the new image's defaults (environment variables, working directory, command, labels) where the container only had the old image's, instead of keeping the old image's. Port forwards to the container now follow it to the new container.
- **Fixed: Pierside freezing on a busy engine.** On an engine where containers keep starting and stopping, such as CI runner jobs or Swarm replacing tasks, every stopped container's live CPU and memory reading kept a connection to Docker open. After about a hundred of them, every page waited forever, and switching to another engine hung. These connections are now closed when the container stops. On an engine with more than 40 running containers, Pierside reads their CPU and memory a few at a time in turn instead of keeping one connection open for each. If Docker still has no free connection for 30 seconds, the request fails with a message instead of waiting forever.
- **Desktop app: Pierside's own engine** now runs Docker 29.10.2 on Alpine Linux 3.25.1. It updates itself the next time Pierside starts, keeping its containers, images and volumes.

## 2.4.0 - 2026-12-15

- **Stopped containers: files and a snapshot shell.** The Files tab now works on a stopped container too: browse, preview, download, search, upload, edit, create folders and change permissions, without starting it. Pierside reads its files from a snapshot (a copy it removes afterwards) and writes your changes straight into the container. Deleting files and changing a whole folder's permissions still need it running. The Exec tab of a stopped container offers **Open snapshot shell**: a shell in a copy of the container, without network and with its volumes read-only, with Pierside's tools and the container's own programs. **Changes…** lists what you changed there and writes the ones you choose into the container, with their owners and permissions. Leaving a snapshot shell with changes not written yet asks first: write them, discard them, or stay; coming back to the Exec tab within 10 minutes continues the same snapshot. Pierside only takes a snapshot while the container is stopped, and writes nothing once the container has run since: a file that changed in the container meanwhile is left alone and listed as a conflict. Deletions and files on a tmpfs can't be written back. Before copying a container that changed more than 1 GB, Pierside asks first. See [Files and volumes](docs/files-and-volumes.md#stopped-containers).
- **Debug shell for images.** An image's ⋮ menu and its page have a **Shell** to look inside it: a throwaway container from the image, without network, with Pierside's tools. Nothing you change there is kept.
- **Containers without a shell.** The Files tab now works on containers that have no `sh`, such as distroless and `scratch` images: Pierside reaches their files with its own tools, from a short-lived helper container that shares the container's processes. You see the files as the container does, a tmpfs included. The **debug shell** in the Exec tab now puts you in the container's own filesystem (`/` is the container's), with Pierside's tools (`ls`, `ps`, `top`, `vi`, `wget`, `nc` and more) and the container's own programs. The debug shell no longer opens for a container that shares the host's process namespace (`--pid host`), where it reached the host's files instead of the container's. See [Files and volumes](docs/files-and-volumes.md).
- **AI access:** the assistant can now read, list, search and change files in running containers without `sh`, also on a tmpfs, with the same checks as elsewhere. **Also write to running containers that have no shell** is needed only where Pierside's helper can't reach such a container.
- **Search Docker Hub when pulling.** The **Pull** dialog now searches Docker Hub as you type, with each image's description, stars, pulls and **Docker Official Image** or **Verified Publisher** badges. Pick one to see its tags, with their architectures (yours highlighted), sizes and when they were pushed, and pull the tag you choose. A tag without an image for your engine's architecture gets a warning. **Tags…** lists the tags of an image you typed in full, also from other registries such as ghcr.io. Typing a full name and pressing Enter still pulls it at once. See [Pull, tag and push images](docs/images.md).
- **Private registries.** Pulls, update checks, tag lists and the scanner now work with private images. When a registry asks for a login, Pierside uses your `docker login` for it: from your computer (the docker configuration and its credential helpers, such as the Windows Credential Manager) for the local engine, or from the server for an SSH engine. It is read only when a registry asks, kept in memory for a while, and sent only to that registry, never stored and never shown to the AI. Private images now show **Update** too, and the scanner can download its database and image from a private company mirror. When a login is missing or refused, the update badge and the pull error say so, with the `docker login` command to run. **About → Use my docker logins for private registries** switches it off. The separate window can't read the logins on your computer. See [Image updates](docs/image-updates.md#private-images).
- **Builds.** A new **Builds** page builds images from a Dockerfile (folder, Dockerfile, target stage, image names, build arguments, platforms) or a bake file, with the command shown before it runs. A build's page follows its steps and log live, lists the images it made and, when it fails, the step and what the error means. **Build again** repeats a build with the same options. Builds started from a terminal are listed too, from BuildKit's history. The page also shows the build cache's size, with **Clear build cache**. Builds run with your own docker CLI and logins on your computer for the local engine (not in the separate window), and on the server from a folder there for an SSH engine. See [Builds](docs/builds.md).
- **Tag and push images.** An image's ⋮ menu, and the buttons at the top of its page, now have **Add tag…** and **Push…**. A push runs `docker push` with your own registry logins: on your computer for the local engine, or on the server for an SSH engine, with the server's logins. Pierside never sees your passwords. The dialog shows the progress and explains common failures: not logged in (with the `docker login` command to run), a Docker Hub name without your account (it offers to add the account and push), or an unreachable or plain-HTTP registry. The image page's Tags tab can add tags, and each tag has × to remove it. Push isn't available on the local engine in the separate window. See [Pull, tag and push images](docs/images.md#push).
- **Desktop app: faster start.** Pierside's backend now answers sooner: about 0.3 seconds sooner on the first start after an update, about 0.1 seconds on every other start. The app no longer runs an extra command in the backend before it opens the window. The start screen now opens in the light or dark colours you chose in About.
- **Desktop app: a clearer start screen.** It now shows which engine Pierside starts on, with **Change** to pick another one at any time, also during a download. When the backend is already running, the window opens without showing the start screen. Downloads show a progress bar, and Pierside's own engine also shows its speed and the time left. A step that takes longer than usual says so, with what may help and, while it waits for the backend, **Show backend logs**. The list of engines appears at once and fills in as each part is read, and each docker context is checked: green when its engine answers, grey when it isn't running, red with the error. An engine on another computer that can't be reached is tried again by itself, with a countdown. A start at sign-in that fails or keeps waiting while the window is minimized now shows a desktop notification. **Enter**, **Esc** and a double-click work in the list. The button **Choose another context** is now **Choose another engine**. See [Desktop app](docs/desktop-app.md#first-start-which-engine-it-uses).
- **What's new after an update.** After Pierside is updated, the notification center says so once, and About links to what's new in your version.

## 2.3.0 - 2026-12-09

- **Volume backup, restore and copy.** A volume's ⋮ menu can now **Back up to file** (`.tar.gz`, saved while it streams, so large volumes work too), **Restore from backup…**, **Clone** it on the same engine, and **Copy to another engine…**, for example from Docker Desktop or Rancher Desktop to a server. **Restore** at the top of the Volumes list restores a backup into a new volume. Owners, permissions and links are kept. When containers using the volume are running, Pierside offers to stop them during the backup or copy and start them again afterwards. Copies run in the background and keep going when you switch engines. See [Back up, restore, clone and copy volumes](docs/files-and-volumes.md#back-up-restore-clone-and-copy-volumes).
- **Image updates.** Pierside now shows when a newer image is out for a running container. **Update** appears next to its image in the Containers list, and on a Compose project's row with how many of its containers have one. A click pulls the newest image and recreates the container with the same settings, or a Compose service or project through Compose; **⋮ → Pull & recreate** does the same at any time. Pierside asks each image's registry for the newest digest of its tag, without downloading it, at most every six hours. Private images can't be checked. On **Engines at a glance**, **Alert on newer images** sends an alert when a new image comes out for an engine you don't have open. It can be switched off in About. See [Image updates](docs/image-updates.md).
- **AI access:** **recreate_container** gave the new container new, empty anonymous volumes (the image's `VOLUME`s that weren't named), so their data was no longer used. It now mounts the old ones again. A port published without a fixed host port also keeps its port. With `pull=true`, when the pull was still going on in the background, it recreated the container from the old image; it now says so and recreates nothing.
- **AI access:** the assistant could delete Kubernetes and Rancher Desktop system images (such as `rancher/k3s` or `rancher/mirrored-pause`) one by one, which prune always kept. It now can't remove them, not even with **Allow everything**. It can still remove its own extra tag on such an image.
- **AI access:** a script whose changes you approved as a plan could act on a container that didn't exist when you approved it: if someone created a container under a name the plan used between the plan and its run, the planned change went to that container. The run now stops there instead; only containers the script itself created as planned count.
- **AI access:** a connection edit that Pierside refused (for example a file path that doesn't start with /) could still partly take effect: the settings before the refused one, such as **Allow everything**, applied anyway and were saved with the next change. A refused edit now changes nothing.
- **AI access:** a script that kept printing while one of its tool calls waited for your approval could fill Pierside's memory, past the script's own memory limit. Such a script now just waits until Pierside reads its output again.
- **AI access:** file path patterns let the assistant reach more than they named. With a pattern for one level of a folder (`/app/*`), it could delete that folder or change its permissions recursively, down to every level below. With a pattern naming one file in a folder, it could list the whole folder. Now, deleting a folder or changing its permissions recursively needs a pattern that allows everything below it (`/app/**`). Listing or searching a folder needs one that allows every name directly in it (`/app/*` or `/app/**`).
- **AI access:** a call that first waited for your approval could take longer than the 5 minutes the assistant's connection waits, for example a large pull or a slow Compose up. The assistant then got no answer although the work went on. Every call now answers in time. A pull, scan or Compose run that isn't done yet goes on in the background, and the assistant is told to check on it later. A command's time limit is shortened by the time spent waiting for you, and the answer says so.
- **AI access:** a pull or Compose run left going in the background could be cut off: when another call to the same engine failed to reach it, or 10 minutes after the assistant's last call. It now runs to its end.
- **AI access:** a connection left without any engine (for example after its engines were removed from Pierside) refused every tool, so the assistant couldn't even ask you for an engine. It can now list the engines, read what the connection allows and ask for one with **request_access**.
- **AI access:** when the assistant's command ran past its time or output limit, Pierside stops it with a short-lived helper container. If Pierside lost the engine at that moment, for example when the SSH connection dropped, the helper was left on the engine. The engine now removes it by itself.
- **AI access:** a container or Swarm service started by the assistant with unbalanced quotes in its command was reported as an internal Pierside error. The assistant is now told its command line has a quoting mistake, so it can fix it.
- **AI access:** listing, searching, deleting or changing the permissions of a folder with a very long path (over about 1,000 characters) failed as an internal Pierside error, even with **Allow everything**. The folder's path is now checked like any other.

## 2.2.0 - 2026-12-07

- **Notifications.** A new **Notifications** item in the sidebar keeps what happened for a week: alerts (also from engines watched in the background while no window was open), the end of image copies, scans, pulls and Compose actions, the messages shown after actions (so an error that went by unread can be read in full), a new version, and AI access questions nobody answered. Its count shows only what needs attention; a problem that keeps coming back is one entry with a count. Click an entry to go to what it is about, also on another engine. Read and unread is shared by every window on the same backend. Muting and pausing alerts now applies to every window, and **Alert settings** lists what is muted, with **Unmute**, and can pause alerts until you resume them. **Recent alerts** on Engines at a glance now survive a restart. After you stop, restart or remove a container, its problem counts as over: if it fails again once started, it is reported at once instead of waiting for the two-hour reminder. See [Notifications](docs/alerts.md#notifications).
- **Vulnerability scanning: Java archives.** Scans can now also check the libraries inside JAR, WAR and other Java archives, with Trivy's Java database. It is a large download (about 1 GB, 1.6 GB on disk, refreshed weekly), so it is off by default and switched on per engine: **Also check Java archives** in the scanner settings (the gear next to **Update database**, formerly **Scanner source**), where a company mirror can be set for it too. With it off, every scan still counts the image's Java archives, and an image that has some says how many weren't checked, with a link to switch it on. See [Java archives](docs/image-scanning.md#java-archives).
- **Licences:** **About → Open-source licenses** is now complete, covering everything Pierside ships. New entries: the libraries compiled into the backend's Python packages (OpenSSL, libuv, libffi, LibYAML, llhttp and their Rust crates), Python itself, the Debian packages of the image, the Go licence of the setup helper in the desktop app, and the AppImage's runtime and tools. In Pierside's own engine, Docker Compose's Go modules and the Rust crates of libpathrs (used by runc) are now listed too. Each release now also carries the complete source of the image's Debian packages and of the libraries the AppImage bundles, next to the engine's. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Compose:** a new option in the Containers filter menu, **Keep Compose projects after their containers are removed** (on by default). Turn it off and Pierside no longer lists a project as Down after its containers are gone.
- **Disk usage:** the largest containers, images and volumes no longer include what the Containers, Images and Volumes lists hide by default, such as Pierside's own container, Kubernetes containers, system images and extension volumes. The totals still count everything on the engine.

## 2.1.0 - 2026-12-05

- **Desktop app: choose the engine at the first start.** The first start opens the list of engines, with the usual choice selected: the docker command's current context, or Pierside's own engine on Windows without Docker. It comes first until a start has worked once; existing installations aren't asked. When the docker command is missing later, the list opens by itself too. After **Install WSL…**, Pierside's engine stays selected across the restart of Windows. The docs have a new section, [New to Docker?](docs/desktop-app.md#new-to-docker-windows), and an empty Containers list now points to **Images → Run**.
- **Desktop app: Pierside's own engine (Windows).** The app can bring its own Docker engine, a small WSL 2 distro used only by Pierside, so it no longer needs Docker Desktop, Rancher Desktop or a `docker` command on Windows. Choose **Pierside's engine** on the start screen: the first start downloads it (about 110 MB) and sets it up without administrator rights; it runs while Pierside runs, updates with the app keeping your containers, images and volumes, and can be removed from **About**. It keeps out of the way of other engines in WSL (its own bridge, firewall rules and address range). The licences and notices of its packages are under **About → Open-source licenses**, and their source code is attached to each release. Where WSL isn't installed yet, **Install WSL…** runs Microsoft's setup. Swarm created from Pierside on a WSL engine now uses data path port 4790, and a Swarm task that fails because UDP port 4789 is taken says how to fix it. See [Pierside's own engine](docs/desktop-app.md#piersides-own-engine-windows).
- **Desktop app:** the start screen's list of engines starts with the two usual choices, the docker command's current context and Pierside's own engine (**Recommended**), then every docker context by name (choosing one there keeps Pierside on it) and the WSL distros, and links to [Which engine to choose](docs/desktop-app.md#which-engine-to-choose).
- **Vulnerability scanning: your own registry.** The gear button next to **Update database** (**Scanner source**) sets, for each engine, where the scanner image and its vulnerability database come from, such as a company Nexus, Artifactory or Harbor mirror, with an option to skip TLS verification for a company certificate. See [Your own registry](docs/image-scanning.md#your-own-registry-a-company-mirror).
- **Vulnerability scanning:** **New database out** no longer shows up for a database that **Update database** can't download yet. Pierside checked ghcr.io, while Trivy downloads from Google's mirror, which gets a new database up to half an hour later; Pierside now checks the mirror first, as Trivy does.
- **Vulnerability scanning:** clicking the vulnerability counts in the Images list, or next to an image in the Containers list, opens that image's **Vulnerabilities** tab.
- **Desktop app: no browser menu.** Right-clicking in the app no longer opens the web view's own menu (Back, Save as, Print, Share…); text fields, the file editor and selected text keep a menu with only Cut, Copy and Paste. Back and Forward (Alt+← / Alt+→, the mouse's side buttons) still move between Pierside's pages but no longer leave them for the start screen.
- **Desktop app:** pasting into a terminal or the file editor no longer asks for permission to read the clipboard the first time after each start.

## 2.0.2 - 2026-12-03

- **Vulnerability scanning.** Scan images for known vulnerabilities with Trivy, on the engine they're on, without an account and without the image leaving the engine: from an image's ⋮ menu, the selection, or **Scan all**. The Images list gets a **Vulnerabilities** column, the image details a **Vulnerabilities** tab (filters, links to each CVE, SBOM download as CycloneDX or SPDX), and containers whose image has critical or high findings show them next to the image (Filters → **Show vulnerability counts of images** hides them). **Update database**, above the Images list and in the tab, downloads the newest database now, and says when a newer one is out. Java archives (JAR, WAR, …) are skipped. AI assistants can read the results with **See images** and start scans with the new **Scan images** permission. See [Vulnerability scanning](docs/image-scanning.md).
- **Podman is recognised.** An engine that turns out to be Podman (through its Docker-compatible socket, locally or on a server over SSH) now gets a clear "Podman isn't supported" message instead of lists that half work. The desktop app says so on its start screen.
- Experimental: an add-on for Claude Code that shows Pierside's AI access questions in Claude Code, for those who want to try it. See [AI access](docs/ai-access.md#experimental-answering-in-claude-code).

## 2.0.1 - 2026-11-30

- **Desktop app: start at sign-in.** **About → Start Pierside when you sign in** starts the app when you sign in to Windows or your Linux desktop, by default minimized to the taskbar (**Start minimized**). If your engine isn't running yet, the start screen waits for it. See [Desktop app](docs/desktop-app.md#first-start-which-engine-it-uses).
- **Desktop app: Docker Engine in WSL (Windows).** The app can now use Docker Engine installed directly in a WSL2 distro, without Docker Desktop and without a `docker` command on Windows. Choose the distro under **Docker Engine in WSL** on the start screen (**Choose another context**, or **About → Local engine → Change…**). Compose, the Docker console and the AI access command use the distro's own `docker`; Compose files picked on Windows are handed over as the distro sees them; while the app is open it keeps the distro running; and when the distro's engine isn't running, the start screen offers to start it. See [Docker Engine in WSL](docs/desktop-app.md#docker-engine-in-wsl).
- **Volumes:** the desktop app's data volume `pierside-app-data` is now hidden with the extension volumes (Filters → Show extension volumes), kept by **Prune** unless they're shown, warned about before deleting, and never shared with AI assistants.
- **Desktop app:** Rancher Desktop started from Pierside's start screen no longer shows a series of "A JavaScript error occurred in the main process" (EPIPE) dialogs when it is quit or stopped later. It used to log into Pierside's output pipe; it is now started without one.

## 2.0.0 - 2026-11-28

Pierside is now a desktop app for Windows and Linux, for all your Docker engines, on your machine and on your servers over SSH. The Rancher Desktop extension, where Pierside started, continues, and Pierside now also runs as a Docker Desktop extension. All three share one version and the same features; see [Choose how to run Pierside](docs/install.md).

- **Desktop app for Windows and Linux (new).** Pierside in a window of its own, for the Docker engine you already have: Rancher Desktop, Docker Desktop, or Docker Engine on Linux. It uses your current docker context, starts its backend there as the container `pierside-app` (settings in the volume `pierside-app-data`, kept running after the window closes) and updates itself from **About → Update and restart**. Compose, the Docker console, file pickers, desktop notifications and the one-click Claude Code / Devin CLI setup work as in the extension. Downloads: `Pierside_<version>_x64-setup.exe`, `.AppImage` and `.deb` on each release. See [Desktop app](docs/desktop-app.md).
- The desktop app's start: it waits for an engine that isn't running yet instead of failing, and offers to start Rancher Desktop or Docker Desktop; shows the backend download's progress; lets you choose another docker context (also later, from **About → Local engine**) without changing your `docker` command's; offers to continue with the installed backend when an update can't be downloaded; removes the backend image it no longer uses after an update; and has **Copy details** for problems. A second start brings the open window to the front, and the window opens where and as large as you left it. See [Desktop app](docs/desktop-app.md#first-start-which-engine-it-uses).
- **Docker Desktop extension (new).** Pierside also runs inside Docker Desktop: `docker extension install ghcr.io/hemi131/pierside-extension:latest`, after turning off **Allow only extensions distributed through the Docker Marketplace** in Docker Desktop's Settings → Extensions. Everything works as in Rancher Desktop except system notifications, which Docker Desktop doesn't allow for extensions. See [Docker Desktop extension](docs/docker-desktop.md).
- **Light or dark, your choice.** **About → Appearance** sets Pierside to **Light** or **Dark** regardless of the theme around it, or back to **System**, which follows Rancher Desktop's or Docker Desktop's theme setting, or your computer's in the desktop app and the separate window. In the desktop app the title bar follows too. See [Light or dark](docs/install.md#light-or-dark).
- **Open-source licenses in About.** The licence texts of everything Pierside ships are now included and shown under **About → Open-source licenses**: the web UI's libraries, the backend's Python packages and the setup helper in the image (also as files in `/licenses/`), and in the desktop app its own components, the WebView2 loader on Windows and the libraries the AppImage brings along on Linux.
- Kubernetes node containers of Docker Desktop's Kubernetes are now treated like Rancher's Kubernetes containers: hidden unless shown, and never shared with AI access or removed by its prune.
- Volumes and networks of Docker Desktop extensions, Pierside's own among them, are now recognised as extensions' like Rancher Desktop's: never shared with AI access, kept by **Prune** unless extension volumes are shown, and marked with a warning before you delete them. Before, AI access listed the Pierside extension's data volume on Docker Desktop.
- Building from source on Windows: a checkout of the source now keeps the shell scripts and the files the image build reads with Unix line endings, so `docker build` no longer fails there. Building as a release (`-Version` / `VERSION=`) now also applies to the Docker Desktop image (`dd-install`, `dd-reinstall`).
- Building the desktop app's Windows installer with Docker only, for a computer without Rust, Node.js or Visual Studio: `./make.ps1 app-build-docker` (or `make app-build-docker`). See [Building from source](docs/building.md#windows-installer-with-docker-only).
- The separate window no longer reports "session expired" when Server files asks for permission to use Docker, so that question now works there too.

## 1.5.1 - 2026-11-26

- Server files and Server disk no longer freeze when Docker on the server stops answering while SSH still works. Folders your SSH user may not read, the usual places and the sizes measured through Docker now give up after 30 seconds (60 seconds for a step in a helper) and say that Docker isn't answering, and one stuck folder no longer holds up all the others. Folders you can read yourself keep working meanwhile, and the Server files and Server disk pages open within a few seconds. A slow Docker no longer greys out the switch for using Docker there; only a server where Docker can't help at all (rootless, user remapping) does. When the usual places on the Server disk page can't be listed, the page says so and offers **Try again** instead of leaving the list out.

## 1.5.0 - 2026-11-25

- **AI access: scripts.** With the new permission **Run scripts** (off by default), an assistant can send a short Python script that calls Pierside's tools, and only what the script prints comes back to it. A job such as "count the errors in the logs of every running container" then takes one step and far less of the assistant's context. Every call the script makes is checked like a direct one. The script runs in a sandbox on this computer with no network and no access to Docker or your files, and you can see each script before it runs. Changes a script makes can be shown to you as a list first, asked about at the first change of each kind, or one by one. See [AI access](docs/ai-access.md#scripts).
- Two Pierside installs on one engine (for example a local build next to the published one, or two computers using the same SSH server) no longer remove each other's helper containers when they start, stop or switch engines. Before, this could cut off the other install's open volume browser, Server files, debug shell or root terminal.
- Narrow windows (for example Pierside snapped to half the screen): the AI access connections and the Engines list no longer run off the right edge. Like the Containers list, they hide their less important columns to fit, keep the actions visible, and have a **Columns** button to choose. Page buttons such as **New connection** keep their label on one line and move below the title when there's no room, and the Containers list's **Only show running containers** switch moves below the search box. Smaller tables (details, Ports, Swarm) scroll sideways inside their frame instead of widening the page.
- AI access: a connection's **Last used** now shows when the assistant last used a tool. Before, it showed "just now" for as long as the assistant was open, because its background checks were counted too.
- AI access: the assistant's engine list now also names the engines its connection may not use, marked as without permission, so it can ask you for one in Pierside instead of not knowing it exists. It sees only their names, not their addresses, and Pierside doesn't connect to them for it. Naming such an engine in a call now says that permission is missing, not that the engine is unknown.
- AI access: the assistant now gets each Compose project's state (running, partly running, paused, exited or down) and, for a project that is down, when it was last seen. Asking for the logs of a project that is down, or starting it, now says that it's down and how to bring it up, instead of that there's no such project. In the Containers list, **Down** explains itself when you hover over it.

## 1.4.5 - 2026-11-24

- **AI access: structured results.** Every tool can also return its result as structured data with a schema, for clients that use MCP's `structuredContent`: add `--structured` to the connection command (see [AI access](docs/ai-access.md#structured-results)). Without it nothing changes for the assistant.
- **AI access:** long results are cut at whole lines or entries and say what was left out and how to continue: the newest log lines are kept (before, the newest could be the ones cut off), big folders and lists come in pages (`offset`), and a long file, Compose file or Compose configuration continues at the next line instead of being cut off or refused. Searching files works in folders with long paths up to the 20,000-file limit. With structured results, a file's content keeps its line endings and says whether it was read whole, so it can be edited and written back unchanged. A command whose exit code isn't known (its output was too long to read to the end, or the engine didn't report it in time) says so instead of reporting 0.
- **AI access:** a command the assistant runs in a container is now stopped, with the processes it started, when it passes its time limit or prints more than can be read. Before, it kept running in the container after the answer (for example `tail -f` or `ping`). Background programs left behind by a command that has itself already ended are not stopped (see [AI access](docs/ai-access.md)).
- **AI access:** reading, listing or searching files in a running container (or a volume) can no longer be led outside the allowed paths by a process in that container that replaces a folder with a symbolic link right after Pierside checked the path (in containers that have `sh` and `cat`; see [AI access](docs/ai-access.md) for the details). Folders are now listed as root, like files are read, so a listing no longer depends on the container's own user. A path starting with `//` is read like the same path with one `/`.
- **AI access:** writing, creating, deleting files and changing permissions in a running container can no longer be led outside the allowed paths by a process in that container that replaces a folder with a symbolic link right after Pierside checked the path. This holds also while a whole folder is deleted or its permissions are changed. An existing file is now written in place, so it keeps its hard links too. In a running container without `sh` the assistant can't write files unless you tick **Also write to running containers that have no shell** under **Change files** (off by default); stopped containers are written as before. See [AI access](docs/ai-access.md#files).
- **AI access:** a command stopped at its time or output limit now also takes along what it sent into the background by forking twice (`(cmd &)`), which used to keep running in the container. Only a program that detaches itself with `setsid` escapes, and the message says so.
- **AI access:** port forwards follow a renamed container and are removed when their container is deleted, also on SSH engines (within a minute; before, only at the next connection to the port). Until then the assistant sees such a forward marked as having lost its container and can remove it; before, it couldn't see it at all after a rename.
- **AI access:** answers are kept to about 60,000 characters (from 200,000), so that Claude Code shows them directly instead of saving them to a file; longer results continue as before (next page, next lines).
- **AI access:** smaller fixes. A log request above the connection's maximum says it was cut to it. A file line too long for one answer says where the file goes on. An image's long build commands are marked as shortened, and the assistant can get one whole (`layer`). A Compose project that is down but remembered shows its files in its details. Writing a file into a missing folder names that folder. Killing a container with a signal waits a moment before reporting its state. Swarm service logs name the task of each line. The `docker run` command of a container (also **Copy docker run command** in the containers list) includes its other networks and network aliases.
- **AI access requests:** the request for **Run commands** says that it can read every file and environment value in the containers. A new request's allow buttons react only after a moment, so a click meant for the previous question can't answer it, and a message says what you decided. Requests for containers that are never shared (extensions, Kubernetes) are refused, and the request says such containers never match. Editing a connection still ends what you allowed for single sessions, but now says how many sessions lost it, and the assistant is told it can ask again (also when it uses a tool it had a moment ago).
- **Files:** uploading, editing and creating a folder below a tmpfs or a mount the container made itself (the `/tmp` of a Docker-in-Docker image, for example) now changes what the container sees. Before, the change went into the folder hidden underneath: Pierside reported success, but the file never showed up.
- **Files, volume Stored data and Server files:** an upload that breaks off (window closed, connection lost) no longer replaces the existing file with the part that arrived. Uploads go to a temporary file next to the target and replace it only once complete; on a server reached over SSH, an existing file keeps its owner and permissions. A saved edit is likewise complete before the file is changed. In a container started with `--cap-drop ALL`, where root may not write into another user's folder, the change is made as the container's own user.
- **Files:** a paused container's file actions say to resume it, instead of failing with an engine error.
- **AI access:** reading and writing files no longer reaches the folder hidden under a tmpfs. A paused container's files are refused with a request to resume it (before, they could be read and written through Docker's file copy, which sees what lies under the container's mounts). In a running container without a shell, paths on a tmpfs are refused, also with **Also write to running containers that have no shell** on, and a file on a tmpfs is reported as such instead of "doesn't exist".
- **Files, volume Stored data and Server files:** a delete or permission change that fails is now reported as failed; before, it could look successful when the engine reported the result late. When it fails for many files at once, the message shows the first three and how many more. A container without `find` / `stat` (or without a shell) says that its files can't be browsed, instead of showing an empty folder, and a file preview no longer shows an empty file when the file couldn't be read.

## 1.4.4 - 2026-11-19

- **Website:** Pierside has its own site, [pierside.dev](https://pierside.dev), with an overview of what it does, the installation guide, the documentation (with search) and this changelog. Pierside's About dialog (click the version in the footer) links to it.

## 1.4.3 - 2026-11-18

- Terminals: **Ctrl+S** no longer freezes the shell. It used to stop all output until Ctrl+Q (the terminal's old flow control), which looked like a hung shell. Full-screen programs such as `nano` still get it.
- Terminals (the server terminal of an SSH engine and a container's shell): **right click** works as in Windows Terminal: it copies the selected text, or pastes when nothing is selected.
- The server terminal of an SSH engine edits the command line by word, as a container's shell already did: **Ctrl+Backspace** and **Ctrl+Delete** delete a word, **Ctrl+Left** / **Ctrl+Right** move by word, and text is selected with **Shift+arrows**, by word with **Ctrl+Shift+Left** / **Right**, or to the line's ends with **Shift+Home** / **End** (then **Ctrl+C** copies it). On the command line a selection works as in an editor: **Left** / **Right** go to its start / end, **Backspace** / **Delete** remove it, typing or pasting replaces it, and **Ctrl+X** cuts it (the command line is found after a prompt ending in `$`, `#`, `>` or `%`). Full-screen programs such as `vim` or `top` still get the keys unchanged.

## 1.4.2 - 2026-11-18

- **Alerts no longer spam.** A problem is reported once while it goes on, with a reminder every two hours, instead of again every few minutes for each kind of trouble: a restart loop that also makes the container unhealthy is one alert, and a Swarm service whose tasks all fail (for example an image that doesn't exist) is one alert, not one per replica. Alerts arriving together are one message, desktop notifications come at most every 30 seconds, and the message has **Mute 1 h** and **Pause all 15 min**. See [Alerts](docs/alerts.md#how-often).
- **Cancel switch on a slow server:** pressed after Pierside had already connected (an overloaded server answers slowly, so the switch can finish while you reach for the button), it used to do nothing, and you then waited for the slow server to load. Now it takes you back to the engine you came from. Leaving a slow server is also quicker: Pierside waits at most 10 seconds to clean up there.

## 1.4.1 - 2026-11-06

- Rancher Desktop 1.25: the extension lost its own look (very large headings, uppercase buttons, default colours) because Rancher now provides a minimal theme of its own. Pierside uses its own theme again.

## 1.4.0 - 2026-10-31

- **Root terminal** (SSH engines): a switch in the terminal's header opens that server's terminal as root, through a privileged helper container. Off by default, remembered per server, and it asks before turning on. See [Remote engines](docs/remote-engines.md#root-terminal).
- A file or process action on a server (upload, delete, change permissions, save, end a process) could finish on the other server if you switched engines while it ran. It now stops with a message instead, also when a second window still shows the previous server.
- **Cancel switch** stops the switch you see, not whichever one happens to be connecting, and only one switch runs at a time in a window.
- A server setting (Root terminal, or using Docker where you have no permission) is refused if the active engine changed while you were answering, instead of landing on another server.
- Containers: the icons of containers inside a Compose project are no longer cut off after a column has been resized.

## 1.3.2 - 2026-10-28

- Server performance no longer scrolls sideways in a narrow window: the process list leaves out the Running, User, Disk and Container columns as it gets narrower (the command's tooltip shows what they would), and the charts and the switches at the top fit the width.

## 1.3.1 - 2026-10-19

- Switching away from an SSH engine whose server had been turned off could take minutes, and other engines seemed impossible to switch to meanwhile. Requests waiting for the lost server now get its answer together instead of each trying to reconnect in turn, and the switch no longer waits for clean-up on a server it can't reach.
- A switch to an engine that doesn't answer can be cancelled: **Cancel switch** in the engine menu, or **Cancel** in place of **Switch** on Manage engines and Engines at a glance.
- Server performance: on a narrow window, the "Order held" note no longer moves the process list down when it appears, which ended the hold at once.

## 1.3.0 - 2026-10-17

- **Server performance** (SSH engines, in the bottom bar): like `htop` for the server, with the container of each process. CPU, memory, disks and network with 10-minute charts, a note when something stands out (low memory, swapping, waiting for the disk, high load), and the processes sorted by CPU, memory or disk I/O, or grouped by container. Processes can be ended, forced to end or given a lower priority. Nothing has to be installed on the server.
- **Server alerts:** switch on **Alert me about this server** to be told when an SSH server's memory is almost full, it keeps swapping, its load stays high, or a disk is almost full, checked every 30 seconds whichever engine is active.
- **Security:** a request to Pierside's local port that claimed to come from a development web page (`Origin: http://localhost:3000`) was let in without the session token, so any program on your computer, or a web page served on that port, could get full access to Docker through it. Every request now needs the token.
- **Security:** AI access accepted names such as `../containers/x` for images and networks, which reached other parts of the Docker API: an assistant could delete a container outside its scope or put a container on the host's network. Such names are refused now.
- Fixed: AI access could start a container on the host's network when given that network's ID instead of its name.
- Fixed: switching off **Watch in the background** (or removing a watched engine) left its connection open and could stop the page from updating.
- Fixed: an unreachable engine could make healthy watched engines look unreachable too.
- **AI access:** environment values with spaces were only partly hidden in `container_run_command`, and `compose_config` / `read_compose_files` showed secrets; with "Show environment values" off, variables are no longer filled in, values in environment, build arguments, driver options, inline contents and `x-` blocks are hidden, and `read_compose_files` shows the merged configuration instead of the raw files. A volume used by containers outside a connection's scope is no longer visible to it, and lists name only the containers it shares. Starting a container with a host folder mounted now counts as destructive for "ask before destructive actions".
- Fixed: Swarm "task keeps failing" alerts never came on servers whose clock isn't set to UTC.
- Fixed: Engines at a glance showed 0 CPU / memory for engines with many containers (now what could be measured, marked "≥"), counted Kubernetes' and Pierside's own containers on the active engine, and could call a container "restarting" hours after it stopped.
- Fixed: switching engines removed Pierside's helper containers on the new engine instead of the old one, and left shells of the old engine running.
- Fixed: pruning volumes stopped running file downloads, Server files and disk measurements and debug shells.
- Fixed: after a brief connection drop (e.g. an SSH hiccup), logs repeated up to 1000 lines; a single failed check could mark a container "removed". Merged Compose logs now also start in time order across slow and fast services.
- Fixed: **Images → Clean up → All unused** also deleted the images of Rancher Desktop, Kubernetes and extensions without a running container.
- Fixed: Swarm stack delete reported success when nothing could be deleted; Compose **Start all** also started `docker compose run` one-off containers; **Copy docker run command** wrote an invalid `-p 127.0.0.1:80` for ports with any host port and quoted a multi-word entrypoint as one word.
- Fixed: a settings file that couldn't be read (engines, port forwards) was overwritten empty on the next change; it is now kept as a copy.
- Fixed: a second confirmation (e.g. two port conflicts when starting several containers) replaced the first, and the action then never finished.
- Fixed: in a file browser, a file that loaded slowly could show up, and be saved, under the name of the file clicked after it.
- Fixed: pausing a container ended its Exec shell and dropped unsaved changes in its Files tab; both now carry on after Resume.
- Fixed: logs of a container with a terminal (TTY) could clear or switch the log view's screen; only colours and links are kept from such codes now.
- Fixed: removing an AI connection that was set up "for this project folder only" left it registered in the assistant (for connections set up from now on).
- Fixed: closing the bottom Docker console left commands such as `logs -f` running; Ctrl+F no longer takes the key from a shell (vim, less); Images: deleting from an image's page warns about Rancher Desktop's images and removes only the tag shown; IPv6 port links; Swarm secrets and configs show load errors instead of spinning; cancelling a Compose run right after starting it works; lists catch up after the live connection was briefly lost.

## 1.2.0 - 2026-10-15

- **Engines at a glance** is its own page now, opened from the second line of the engine switcher at the top of the sidebar. It keeps itself up to date (every 30 seconds by default; 10 seconds to 5 minutes, or only on Refresh), shows the CPU and memory each engine's containers use, and a click on a problem opens the container on its engine.
- **Watch an engine in the background:** a switch on each engine's card. A watched engine's alerts (restart loops, out of memory, unhealthy, failing Swarm services) arrive while another engine is active, named with the engine, and you are told when it can't be reached and when it is back. Recent alerts from all engines are listed on the page.
- **Command palette** in the Exec tab: save the commands you type often under your own labels and run them in any container's shell with **Commands** or Ctrl+Shift+P. Each command either runs right away or is only typed so you can change it first, and can be offered everywhere, for an image (`postgres`, `mycorp/*`) or for a Compose project / service. One list for all engines, in Rancher and in the separate window.
- Fixed: with a search in the logs, every batch of new lines moved to the next match and scrolled there. The current match and the view now stay where they are; new matches are still highlighted.
- Fixed: containers started again and again by something other than Docker, such as a GitLab Runner's job containers, were reported as "keeps restarting" / "keeps crashing". Only containers that Docker itself restarts (restart policy `always`, `unless-stopped`, or `on-failure` after a failure) are reported now.
- Fixed: on smaller screens, a tooltip near the right edge (such as Refresh on the Server disk page) could make the whole page jump a little to the left.

## 1.1.1 - 2026-10-11

- Fixed: desktop notifications never appeared inside Rancher Desktop on Windows. They are now shown through Rancher Desktop's own notification call there; the separate window keeps using the browser's.

## 1.1.0 - 2026-10-11

- **Alerts:** restart loops are found more reliably. A container whose command keeps finishing cleanly and being restarted is now reported too (with different advice than a crashing one), stopping and starting a container by hand is no longer mistaken for a crash, and slow loops (Docker waits up to a minute between attempts) are no longer missed. New: a **Swarm service whose task keeps failing** is reported, on any node. See [docs/alerts.md](docs/alerts.md).
- **Desktop notifications** for these alerts when Pierside is open but not in front; switch them on in the dialog behind the version number.
- **Engines: At a glance.** The Engines page shows for every engine whether it can be reached, how many containers run and which need attention, without switching to it.
- **Server disk: the usual places.** A list of where space usually goes on a server (Docker's data, container logs, the journal, package caches, temporary files, home folders), measured with one click.
- File editor: typing in large files is faster.
- Fixed: switching to the SSH engine that is already active (for example from a second window) broke its connection until you switched away and back.
- **AI access, security:**
  - New containers can no longer reach host system folders through a symbolic link: a host path with a link in it is refused, and so is a path inside a folder that a container the assistant can reach mounts writable. The list of refused system folders now also has `/etc`, `/root`, `/usr`, `/boot`, `/bin`, `/sbin`, `/lib` and, on Windows, Rancher Desktop's WSL socket folder.
  - Answering an assistant's request for more access applies only to the request you saw: if the assistant changed its request meanwhile, nothing is granted and the new request is shown.
  - Engine events no longer show Swarm service, secret and config names to a connection without the Swarm permission.
  - `prune` of all unused images keeps the images of Rancher Desktop extensions and Kubernetes, as it promised.
  - Asking for a wider file path or name pattern than a connection has (e.g. `/app/**` when it has `/app/*`) now reaches you instead of being answered "already allowed".
- **Adding an SSH engine** shows the server's host-key fingerprint first; your password or key is sent only after you confirm it.
- **Downloads** from volumes, containers and server files fail visibly if they are cut short, instead of saving a shorter file; long downloads and uploads through Pierside's helper containers are no longer interrupted after a minute.
- **Logs:** lines are no longer dropped when a container writes to stdout and stderr at the same moment.
- **Live views** (logs, shell, stats, pull progress, terminal) reconnect by themselves after Pierside's backend restarts, instead of staying disconnected until Pierside is reopened.
- **Port forwards to SSH engines** follow a container that was recreated (new address or port), and go away when it is removed, instead of reaching whatever now has its old address.
- **Server files:** uploading into, or downloading from, a place your SSH user can't access asks whether Docker may be used, instead of showing "[object Object]".
- **Containers:** "Remove service" on a Swarm service asks first and reports the result.
- Cancelling `docker compose` on an SSH engine stops it on the server; stopping Server disk stops its measurements there too.

## 1.0.0 - 2026-10-10

Pierside 1.0: next to Docker itself, it now also works with the server behind an SSH engine.

- **Server files:** with an SSH engine active, **Server files** in the bottom bar browses and edits the files of that server with the same file browser and editor, as your SSH user. Where that user has no permission but may use Docker, Pierside can work through a short-lived helper container instead (asked once per server, marked with a badge, read-only unless you change something).
- **Server disk:** next to it, **Server disk** shows how full the server's filesystems are and which folders take the space. Folders are measured one by one as you open them, at low priority, with a time limit and a stop button; folders you can't read can be measured through Docker. It only reads.
- **Find by name** in every file browser (containers, volumes, server files): typing narrows the current folder, Enter searches its subfolders.
- **File editor:**
  - **Review changes** shows your edit as a diff before saving.
  - Syntax errors in JSON and YAML are underlined, and Compose files are checked against the official Compose schema (bundled, nothing is downloaded).
  - VS Code keyboard shortcuts (Ctrl+D, Alt+Up/Down, Ctrl+/, Ctrl+L and more).
  - Bracket pair colours and indentation guides.
- **AI access:**
  - **Add to Claude Code** / **Add to Devin CLI** registers a connection with one click, for all your projects or for one project folder you choose, through a small helper program Rancher Desktop installs with the extension. The dialog shows the command the button runs. Removing a connection also removes it from the assistant.
  - The connection dialog is simpler, and says when a connection is trusted instead of promising a question that won't come.
- **Containers:** a Compose project that is partly running has a start button for its stopped containers next to Stop all, in the list and on the project page.
- **Files in containers:** a folder the container's user can't read now says "Permission denied" instead of looking empty.
- **Docs:** [What works where](docs/what-works-where.md) lists what differs between the Pierside tab in Rancher Desktop and the separate window, and between the local engine and SSH engines, with the reason for each.

## 0.4.1 - 2026-10-07

- AI access: the connection dialog also shows the command for Devin CLI (`devin mcp add`).

## 0.4.0 - 2026-10-07

- **AI access:** a built-in MCP server for assistants such as Claude Code, with 66 tools covering containers, files, Compose projects, images, volumes, networks, ports, engine information, clean-up and Swarm, on the local engine and on SSH engines. Each connection has its own limits: which engines and containers, which of 20 permissions, and which file paths; or "Allow everything". By default no secret is stored with the assistant: you allow each session in Pierside, or trust a connection for a period or for good, actions that change something can ask every time, and the assistant can ask you for more access when it needs it; an access token is available for unattended use. Calls are listed under Recent activity. See [docs/ai-access.md](docs/ai-access.md).
- Troubleshooting: what to do when installing reports `invalid extension metadata`.

## 0.3.0 - 2026-10-06

First release under the name Pierside.

- **Containers:** live list grouped by Compose project; start, stop, restart and delete for single containers, projects and selections; port links; port-conflict hints; health checks; alerts for containers that crash, restart in a loop or run out of memory.
- **Container details:** logs (search, timestamps, download, copy as Markdown), inspect, bind mounts, interactive shell, debug shell for containers without one, file browser, live stats.
- **Compose:** merged colour-coded logs; Up, Down, Pull and recreate and View configuration with the common flags; projects stay listed after `down`.
- **Files:** upload, edit in a code editor with syntax highlighting, delete and change permissions, in containers and volumes.
- **Images:** pull, run with options, layers, prune, copy to another engine.
- **Volumes and networks:** create, inspect and prune; connect and disconnect containers. Items that belong to Rancher Desktop extensions are hidden unless you show them, are skipped by Prune, and deleting one asks with a warning first.
- **Disk usage:** what takes space, with one-click cleanup.
- **Ports:** forward container ports to `localhost`, also from remote servers.
- **Remote engines over SSH**, each with its own name and colour.
- **Swarm:** stacks, services, tasks, nodes, secrets and configs.
- **Terminal:** Docker console locally, a full shell on SSH engines.
- **Updates:** the footer shows the version and tells you when a newer release exists; old Pierside images are removed automatically.
