# Alerts and notifications

While Pierside is open it watches the active engine and tells you about problems you would otherwise only find by looking:

| Problem | When Pierside reports it |
|---|---|
| **Out of memory** | A container was killed by the system for using more memory than it may. |
| **Unhealthy** | A container's health check started failing. |
| **Keeps restarting** | A container exited by itself three times within five minutes and Docker started it again each time. |
| **Swarm task keeps failing** | The same task of a Swarm service failed three times within five minutes, on any node. |

Each one appears as a message at the bottom right of the window, and is kept in **Notifications** (see [below](#notifications)).

## How often

Pierside tells you about a problem once, not about every failure:

- **While it goes on, it stays quiet.** A container that was reported isn't reported again, for any reason, while it keeps failing: a container in a restart loop also turns unhealthy after each start, and that isn't a second alert. A Swarm service is one alert, however many of its tasks fail.
- **A reminder every two hours** if it never stops, saying how long it has been going on.
- **After fifteen minutes without a failure the problem is over.** If it starts again after that, it is reported again.
- **Stopping, restarting or removing the container yourself ends it too**, in Pierside or with `docker`. If it fails again after you started it, for example because a fix didn't work, you hear about it at once.
- **Alerts arriving together are one message** ("3 alerts"), not a queue of messages one after another. The message stays while the pointer is on it.

In the message:

- **Mute 1 h** silences what the message is about (that container, by its name, so also when it is recreated; that Swarm service; that engine) for an hour. **Mute these 1 h** does that for every alert in a message with several.
- **Pause all 15 min** silences every alert for a quarter of an hour, for example while you are fixing the problem.
- **All notifications** opens the list of everything that happened.

Both also silence the desktop notifications, last when you switch engines, and apply to every Pierside window. A muted alert is still kept in Notifications, as read. To see what is muted, unmute something or pause alerts for longer (1 hour, or until you resume them), open **Alert settings**: the gear in Notifications, or **Muted and paused alerts…** in About.

## Restart loops

A container is in a restart loop when it has a restart policy (`always`, `unless-stopped`, `on-failure`) and keeps exiting. Pierside tells two kinds apart, because the fix differs:

- **It keeps crashing** (exit code other than 0): something is wrong in the container. The message gives the exit code; look at its logs.
- **Its command keeps finishing** (exit code 0): the container does its job, ends, and Docker starts it again. If it is meant to run once, change its restart policy to `no` or `on-failure`.

Stopping, restarting or killing a container yourself is never counted, whether you do it in Pierside, with `docker`, or with Compose: Docker marks those differently from a container that exits by itself. Docker waits longer before each new attempt, up to a minute, which is why the window is five minutes.

A container without such a restart policy is never reported, however often it exits: Docker doesn't restart it, so something else is starting it again. CI runners do this, for example GitLab Runner reuses its job containers for each stage of a job.

On the Containers page, a container that is restarting or unhealthy also shows in the sidebar's red badge.

## Swarm services

A failing Swarm task is replaced by a new one each time, possibly on another node, so Pierside looks at the service's tasks instead of at single containers, twice a minute. It reports a service when the same task slot (for a global service: the same node) failed or was rejected three times within five minutes, and gives Swarm's reason, for example a non-zero exit code or an image that can't be found. Several replicas of a service each finishing once is not reported. When several of a service's tasks keep failing, as with an image that doesn't exist, it is one alert for the service. A task that runs out of memory or turns unhealthy is reported for its service too, once, not for each container Swarm starts for it. The same Swarm added as more than one engine (several managers) is reported once. This needs the active engine to be a Swarm manager.

## Server alerts

For an SSH engine, switch on **Alert me about this server** on its **Server performance** page. Pierside then checks that server every 30 seconds, whichever engine is active, and tells you when:

- **memory is almost full** (less than 10 % available, on two checks in a row);
- **it keeps swapping** (more than 1 MB/s on two checks in a row): memory is short, and everything slows down;
- **the load stays high** (more than 1.5 per CPU over 5 minutes, on three checks in a row);
- **a disk is almost full** (90 %, and as an error from 97 %).

A short spike isn't reported. The same alert comes again after half an hour at the earliest, a full disk after six hours.

## Newer images

On **Engines at a glance**, **Alert on newer images** reports, once per new image, when a running container's image has a newer one in its registry, also while another engine is active. See [Image updates](image-updates.md#alerts).

## Desktop notifications

Open **Notifications** in the sidebar, click the gear (**Alert settings**; also from **About → Alert settings…**) and switch on **Desktop notifications**. Pierside then also shows a notification of your operating system for each alert, at most one every 30 seconds: alerts in between come together in the next one. Switching it on shows a sample, so you can see that it works on your computer.

- **In the desktop app** it is a notification of your operating system, shown for every alert, also while you are looking at Pierside. On Linux the desktop needs a notification service (GNOME, KDE and most others have one).
- **In Docker Desktop** there are none: Docker Desktop doesn't let extensions show system notifications, and the sample says so. Alerts still appear in Pierside's window.
- **In Rancher Desktop** the notification is shown by Rancher Desktop itself. Its title is always "Warning" or "Error"; the text starts with "Pierside" and says what happened and on which engine. Clicking it does nothing. It appears for every alert, also while you are looking at Pierside.
- **In the separate window** it is your browser's notification, which asks for permission once. Clicking it goes to the container's logs or the service. It appears only when the Pierside window isn't the one in front.

With Pierside open in Rancher Desktop and in the separate window at the same time, each shows its own notification, so you get two.

Alerts cover the engine that is active, and every engine you watch in the background (**Engines at a glance**, see [Remote engines](remote-engines.md#watching-an-engine-in-the-background)); an alert about another engine than the active one starts with its name. A watched engine that can't be reached is reported too, and again when it is back.

Notifications need Pierside to be open: the desktop app's window (on Windows also while it is [in the tray](desktop-app.md#closing-the-window-windows)), the Pierside tab shown in Rancher Desktop or Docker Desktop, or the separate window. Watched engines are watched while Pierside's backend runs, even with Pierside closed (the app's backend keeps running after you quit it, except on [Pierside's own engine](desktop-app.md#piersides-own-engine-windows), which stops with the app, and on a Docker Engine in a WSL distro, which WSL stops soon after unless something else keeps it running; an extension's runs while Rancher Desktop or Docker Desktop does); what happened in the meantime waits for you in **Notifications**, and under **Recent alerts** on the Engines at a glance page. The active engine is watched only while Pierside is open, unless you watch it in the background too.

## Notifications

**Notifications** in the sidebar (above **AI access**) keeps what happened, for a week (at most 200 entries):

- every alert above;
- the end of longer jobs: an image copied to another engine, a vulnerability scan with what it found (or a failed database update), an image pulled, `docker compose up` / `down` and the other Compose actions;
- the messages that appear at the bottom left after an action, so an error that went by while you looked elsewhere can still be read in full;
- a newer version of Pierside;
- AI access: a question an assistant asked that nobody answered in time, one you denied, and one answered in Claude Code.

The number next to **Notifications** counts only what needs your attention: alerts, errors and warnings, jobs that ended while no Pierside window was showing them, a question nobody answered, a new version. It is red when one of them is an error. Everything else, such as a container started or a pull you watched to its end, is listed as already read. A problem that keeps coming back is one entry with a count (×3), not one per time.

In the list:

- **Click an entry** to go to what it is about: the container's logs, the Swarm service, the project, the image's vulnerabilities, the server's performance or disk page, AI access, or About for a new version. An entry about another engine switches to it first. When the container an alert was about is gone (recreated or removed), the Containers list opens with its name in the search.
- **All / Unread / Problems / Jobs**, and a choice of engine when there is more than one, filter the list.
- What was unread is marked read when you close the list; entries keep their unread mark while it is open, so you can still see what was new. On the right of an entry: mark it read or unread, mute alerts about it for an hour, copy its text, remove it.
- **Mark all as read** (✓✓), and in the ⋮ menu **Clear read** and **Clear all**.

Read and unread is the same in every Pierside window that uses the same backend, such as Rancher Desktop's tab and its separate window, and the list survives restarts.
