# Docker Desktop extension

For people who want to stay on Docker Desktop, or to try Pierside without switching anything: Pierside also runs as a Docker Desktop extension and adds a **Pierside** tab to Docker Desktop. It is the same Pierside, published as its own image, **`pierside-extension`**, because Docker Desktop and Rancher Desktop expect an extension's files in different places.

**Want the app instead?** The [desktop app](desktop-app.md) works with Docker Desktop's engine too, in a window of its own, and updates itself. See [Choose how to run Pierside](install.md).

## Install

1. In Docker Desktop, open **Settings → Extensions**. Turn on **Enable Docker Extensions**, and turn off **Allow only extensions distributed through the Docker Marketplace**: Pierside isn't in the Marketplace yet.
2. Install:

   ```sh
   docker extension install ghcr.io/hemi131/pierside-extension:latest
   ```

   Docker Desktop asks you to confirm, because the extension doesn't come from the Marketplace.
3. Open **Pierside** under **Extensions** in Docker Desktop's sidebar.

The same tags work as for the other images (`latest`, a version number, `edge`; see [Which tag?](install.md#which-tag)). The image is also on Docker Hub as `hemi131/pierside-extension`.

## Update

Pierside's footer shows **Update available** with the commands for your installation. Docker Desktop updates an extension in place, keeping its settings:

```sh
docker extension update ghcr.io/hemi131/pierside-extension:2.0.0
```

If you installed `latest`, download the new `latest` first:

```sh
docker pull ghcr.io/hemi131/pierside-extension:latest
docker extension update ghcr.io/hemi131/pierside-extension:latest
```

## Differences from the other two

- **Desktop notifications:** Docker Desktop doesn't let extensions show system notifications. Pierside's alerts still appear inside its window; the test in **About** says so.
- **Extension containers are hidden:** Docker Desktop hides every extension's containers, Pierside's backend included, unless **Settings → Extensions → Show Docker Extensions system containers** is on. Pierside works either way.
- **Extension volumes and networks are known by name:** since the containers are hidden, Pierside recognises an extension's volumes and networks by its Compose project name, which ends in `-desktop-extension` (Pierside's own volume is `pierside_pierside-extension-desktop-extension_pierside-data`). Like Rancher Desktop's, they are never shared with [AI access](ai-access.md#what-is-never-shared), kept by **Prune** unless extension volumes are shown, and marked with a warning before you delete them. A Compose project of your own whose name ends in `-desktop-extension` is treated the same way.
- **The separate window** works as in Rancher Desktop; see [What works where](what-works-where.md).

## Uninstall

```sh
docker extension rm ghcr.io/hemi131/pierside-extension:latest
```

This also deletes the image from Docker Desktop's engine. Pierside's saved data (engines, SSH keys, settings) stays in its Docker volume until you remove that volume.
