# syntax=docker/dockerfile:1.7
# The desktop app's Windows installer built in a Linux container, for a computer without Rust, Node.js
# or Visual Studio: ./make.ps1 app-build-docker / make app-build-docker (docs/building.md). It
# cross-compiles with cargo-xwin, which Tauri calls experimental; the usual builds come first.
# cargo-xwin downloads Microsoft's C runtime and Windows SDK; using it accepts Microsoft's licence for them.
#
#   docker buildx build -f app/docker/Dockerfile --build-arg VERSION=2.0.0 \
#     --build-arg SIDECAR_IMAGE=ghcr.io/hemi131/pierside:2.0.0 --output type=local,dest=<folder> .
#
# The tool versions are pinned so a build stays the same; raise them together and build again.

# The Claude Code / Devin CLI setup helper (host/mcpsetup), already built for Windows in the image.
ARG SIDECAR_IMAGE=ghcr.io/hemi131/pierside:edge
FROM ${SIDECAR_IMAGE} AS sidecar

# trixie: bookworm's NSIS 3.08 lacks Win\RestartManager.nsh, which Tauri's installer script includes.
FROM rust:1.100-trixie AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends clang lld llvm nsis nodejs npm python3 \
 && rm -rf /var/lib/apt/lists/*
RUN rustup target add x86_64-pc-windows-msvc \
 && cargo install --locked cargo-xwin@0.24.2 \
 && cargo install --locked cargo-about@0.9.3 --features cli \
 && rm -rf /usr/local/cargo/registry
ENV XWIN_CACHE_DIR=/xwin

WORKDIR /src
COPY LICENSE NOTICE THIRD_PARTY_NOTICES.md ./
# app/licenses.py imports it.
COPY backend/deb_sources.py backend/
COPY app/package.json app/package-lock.json app/
RUN cd app && npm ci --no-audit --no-fund
COPY app/ app/
COPY --from=sidecar /host/windows/pierside-mcp-setup.exe app/src-tauri/binaries/pierside-mcp-setup-x86_64-pc-windows-msvc.exe

# Empty: app 0.0.0, which runs the :edge backend image and never updates itself.
ARG VERSION=
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/app/src-tauri/target \
    --mount=type=cache,target=/xwin \
    set -e; \
    python3 app/licenses.py prepare --strict; \
    cp app/licenses-extra/webview2.txt app/src-tauri/licenses/; \
    cfg=""; \
    if [ -n "$VERSION" ]; then printf '{"version": "%s"}' "$VERSION" > /tmp/version.json; cfg="--config /tmp/version.json"; fi; \
    bundle=app/src-tauri/target/x86_64-pc-windows-msvc/release/bundle/nsis; \
    rm -rf "$bundle"; \
    (cd app/src-tauri && PIERSIDE_COMMAND_VERSION="$VERSION" cargo xwin build --locked --release --target x86_64-pc-windows-msvc -p pierside-cli --bin pierside); \
    cp app/src-tauri/target/x86_64-pc-windows-msvc/release/pierside.exe app/src-tauri/binaries/; \
    cd app && npx tauri build --runner cargo-xwin --target x86_64-pc-windows-msvc --bundles nsis $cfg && cd ..; \
    mkdir -p /out; cp "$bundle"/*.exe /out/

FROM scratch
COPY --from=build /out/ /
