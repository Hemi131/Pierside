# Pull, tag and push images

The **Images** list has **Pull** at the top. An image's ⋮ menu, and the buttons at the top of its page, have **Add tag…** and **Push…**.

## Pull and search Docker Hub

**Pull** opens one field: **Search Docker Hub or type an image**.

- **A word** (`nginx`, `postgres`) searches Docker Hub as you type. Each result shows its description, stars and pulls, and a **Docker Official Image** or **Verified Publisher** badge where it has one. **More results** loads the next page. Pressing **Enter** instead pulls the word as it is, with `:latest` (`nginx:latest`).
- **A full name** (anything with `/`, `:` or `@`, such as `nginx:1.27`, `ghcr.io/owner/app:1.2` or `alpine@sha256:…`) is pulled as typed when you press **Enter** or **Pull**. Docker Hub isn't searched then.

**Choose a tag.** Click a search result, or **Tags…** next to a full name, to see the repository's tags. **Filter tags** narrows the list; **More tags** loads the next page.

- **From Docker Hub** each tag shows its architectures (your engine's highlighted), its size for your engine's architecture, and when it was pushed. A tag with no image for your engine's architecture gets a warning: it may not run on this engine, or only under emulation.
- **From other registries** (ghcr.io, your own) the list has only the tags' names, because that is all a registry lists.

**←** goes back to the search. **Pull** then shows each layer's progress; **Cancel** stops the pull.

**Where the search goes.** Pierside's backend sends what you type to Docker Hub's search, and the chosen repository's name to Docker Hub for its tags, without any login. Answers are kept for 10 minutes. If Docker Hub's search can't be reached, Pierside uses its older search (without the publisher badges) or the engine's own basic search, and says so under the results. A tag list from another registry, or of a private Docker Hub repository, is read from the registry with your login for it (see below).

### Private registries

When a registry asks for a login, the pull uses your `docker login` for it, as the `docker` command would: on your computer for the local engine, on the server for an SSH engine. While it is read the dialog says **Reading your docker login…**. The login is kept in memory only and sent only to that registry. If it is missing or refused, the error says so, with the `docker login` command to run. Details, and how to switch it off: [Image updates: Private images](image-updates.md#private-images).

## Add a tag

**Add tag…** gives an image another name, like `docker tag`. Type the **New name** as `name:tag` (without a tag it is `:latest`), for example `registry.example.com/team/app:1.4` or `myaccount/app:dev`. Pierside checks the name as you type: lowercase letters, digits and `. _ -`, with `/` between its parts. **Tag** adds it; **Tag and push…** adds it and opens **Push** for it.

On an image's page, the **Tags** tab lists every tag with **×** to remove it (like `docker rmi <tag>`; the image stays while it has other tags) and **Add tag**. Removing the last tag deletes the image, so it asks first, as **Delete** does.

Names used by Rancher Desktop's and Kubernetes' own images can't be given to another image.

## Push

**Push…** sends a tag of the image to the registry its name points to: `ghcr.io/owner/app:1.4` to ghcr.io, `myaccount/app:dev` to Docker Hub. When the image has several tags, choose which one. The dialog says where it goes and whose logins it uses before you press **Push**. An image without a tag can't be pushed: add one first.

**Where it runs.** Pierside runs `docker push` with the registry logins of the machine where you ran `docker login`, so it never sees or keeps your passwords:

- **Local engine:** on your computer, with your docker CLI and its logins (also its credential helper, such as the Windows Credential Manager). This works in the desktop app and in the Rancher Desktop and Docker Desktop tabs, not in the separate window, which can't run commands on your computer.
- **SSH engine:** on the server, as your SSH user, with that user's logins. Run `docker login` on the server first.

**Progress.** The dialog counts the layers as they are pushed; **Show output** shows what `docker push` printed. **Cancel** stops it. When it finishes, the dialog closes and a message names the pushed image and its digest; it is also kept in the notification center, as is a failure.

**When it fails,** the dialog explains the common causes, and **Push again** tries once more:

- **Not logged in,** or the account may not push to that repository: with the `docker login` command to run (with **Copy**), on your computer or on the server.
- **A Docker Hub name without your account** (`nginx:mine` means Docker's official `library/nginx`, which only Docker can push to): enter your **Docker Hub account** and **Tag as account/… and push** tags it under your account and pushes that.
- **The tag is gone:** the image was untagged in the meantime. Tag it again.
- **A registry that speaks plain HTTP:** the engine has to allow it as an insecure registry (`"insecure-registries"` in its `daemon.json`). Pierside itself, for update checks and tag lists, sends a login over plain HTTP only [for the local engine](image-updates.md#private-images).
- **A certificate the engine doesn't trust:** add the registry's CA to the engine (`certs.d`), or allow it as an insecure registry.
- **A registry, or the engine, that can't be reached.**
- **No docker CLI** on your computer or on the server.

Pushing isn't available to AI assistants.

## See also

- [Image updates](image-updates.md): when a running container's image has a newer version.
- [Vulnerability scanning](image-scanning.md).
- [Builds](builds.md): build images, then tag and push them here.
- [Copy an image to another engine](files-and-volumes.md#copy-an-image-to-another-engine), without a registry.
- [What works where](what-works-where.md).
