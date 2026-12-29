# Ports and forwarding

The **Ports** page lists three things:

- ports Pierside is forwarding,
- ports that containers publish (on an SSH engine, one published only on the server's own `127.0.0.1` can't be opened from here: forward it),
- ports that containers expose but nobody publishes.

## Forward a port

**Forward a port** (on the Ports page, or in a container's ⋮ menu) makes a container port reachable at `localhost:<port>` on your computer without recreating the container.

- **Local engine:** useful for a container that was started without `-p`.
- **SSH engine:** brings a remote container's port to your computer through Pierside's SSH connection, even when the port isn't published on the server. Nothing is opened on the server.

Each forward is a small helper container on your local engine, made again if something removes it. It listens on your computer only (`127.0.0.1`), and other containers can't use Pierside's connection to the server through it. While the desktop app has forwards to an SSH engine, there is a network `pierside-forward-…` for them on the local engine. Forwards survive switching engines and restarting Pierside, disappear when their target container is removed, and are removed when Pierside is uninstalled.

## Port conflicts

Starting a container whose host port is already taken shows which container holds the port and offers to stop it.
