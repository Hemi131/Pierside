# syntax=docker/dockerfile:1

# CI pins it by digest (python:3.12-slim@sha256:...) and names it in the release notes.
ARG PYTHON_IMAGE=python:3.12-slim

FROM --platform=$BUILDPLATFORM node:22-alpine AS ui-build
WORKDIR /ui
COPY ui/package.json ui/package-lock.json* ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY ui/ ./
RUN npm run build

# pierside-mcp-setup: run on the user's computer by the AI access page to register the MCP server
# with Claude Code / Devin CLI (host/mcpsetup). Shipped as Rancher Desktop "host binaries".
FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS host-build
WORKDIR /src
COPY host/mcpsetup/ ./
RUN CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -trimpath -ldflags="-s -w -H windowsgui" -o /out/windows/pierside-mcp-setup.exe . \
 && for os in darwin linux; do for arch in amd64 arm64; do \
      CGO_ENABLED=0 GOOS=$os GOARCH=$arch go build -trimpath -ldflags="-s -w" -o /out/$os/pierside-mcp-setup-$arch . ; \
    done; cp pierside-mcp-setup.sh /out/$os/pierside-mcp-setup; done \
 && chmod 755 /out/darwin/* /out/linux/*

# The backend's dependencies, apart from its own code (a code change doesn't reinstall them).
FROM ${PYTHON_IMAGE} AS backend-deps
WORKDIR /backend
COPY backend/pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

# What the Python packages have compiled in besides their own code (backend/native.py): every package
# with compiled code must be in backend/native-packages.txt; the sdists of those with Rust crates.
FROM backend-deps AS native-sources
RUN --mount=type=bind,source=backend,target=/tmp/lic \
    python /tmp/lic/native.py check && python /tmp/lic/native.py sdists /sdists

# The licences of those Rust crates, from each sdist's Cargo.lock (cargo about, as for the desktop app).
FROM --platform=$BUILDPLATFORM rust:1-slim AS native-licenses
ARG BUILDARCH
ARG CARGO_ABOUT=0.9.3
RUN case "$BUILDARCH" in \
      amd64) a=x86_64; sum=3ad1e94ea1e63d69d1961f4fb15ccbbe9575d906111f96d2cb4dce6df48f71b4 ;; \
      arm64) a=aarch64; sum=eb4d9ff6ebd2518152a8308729431a04b3836e71d2bd5ead7aea69f91a71162e ;; \
      *) echo "no cargo-about for $BUILDARCH" >&2; exit 1 ;; \
    esac \
 && apt-get update -q && apt-get install -y -q --no-install-recommends wget && rm -rf /var/lib/apt/lists/* \
 && f="cargo-about-$CARGO_ABOUT-$a-unknown-linux-musl.tar.gz" \
 && wget -q "https://github.com/EmbarkStudios/cargo-about/releases/download/$CARGO_ABOUT/$f" \
 && echo "$sum  $f" | sha256sum -c - \
 && tar -xzf "$f" --strip-components=1 -C /usr/local/bin "cargo-about-$CARGO_ABOUT-$a-unknown-linux-musl/cargo-about" \
 && rm "$f"
COPY --from=native-sources /sdists /sdists
COPY backend/about.toml backend/about.hbs /cfg/
# A crate in a subfolder of its sdist (bcrypt: src/_bcrypt) is the one folder with a Cargo.lock.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    mkdir -p /out && while read -r name version file; do \
      mkdir -p "/src/$name" && tar -xzf "/sdists/$file" -C "/src/$name" --strip-components=1 \
      && m="/src/$name/Cargo.toml" \
      && if [ ! -f "$m" ]; then \
           locks=$(find "/src/$name" -name Cargo.lock) \
           && [ "$(printf '%s\n' "$locks" | grep -c .)" = 1 ] \
           || { echo "$file: no Cargo.toml at the root and not exactly one Cargo.lock: $locks" >&2; exit 1; }; \
           m="$(dirname "$locks")/Cargo.toml"; \
         fi \
      && cargo about generate --fail --workspace -c /cfg/about.toml -m "$m" /cfg/about.hbs -o "/out/$name-$version.txt" \
      || exit 1; \
    done < /sdists/list

FROM backend-deps
# Release number (CI passes the git tag); shown in the UI and used by the update notice.
ARG VERSION=dev
LABEL org.opencontainers.image.title="Pierside" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="https://github.com/Hemi131/Pierside" \
      org.opencontainers.image.description="Desktop UI for your Docker engines, local and over SSH, with an MCP server for AI assistants" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="Pierside" \
      org.opencontainers.image.url="https://pierside.dev" \
      org.opencontainers.image.documentation="https://pierside.dev" \
      com.docker.desktop.extension.api.version="0.3.4" \
      com.docker.desktop.extension.icon="icon.svg" \
      com.docker.extension.categories="utility-tools,container-orchestration,volumes" \
      com.docker.extension.publisher-url="https://pierside.dev" \
      com.docker.extension.additional-urls='[{"title":"Documentation","url":"https://pierside.dev"},{"title":"Source code","url":"https://github.com/Hemi131/Pierside"},{"title":"Issues","url":"https://github.com/Hemi131/Pierside/issues"},{"title":"Privacy","url":"https://pierside.dev/privacy/"}]' \
      com.docker.extension.detailed-description="<p>A desktop for all your Docker engines, on your machine and on your servers over SSH.</p><ul><li>Containers, Compose projects with merged logs, images, volumes, networks and Swarm</li><li>Logs, a real terminal, a file browser and editor, live stats</li><li>Remote engines over SSH, with their files, disk and performance</li><li>An MCP server for AI assistants, with access you approve</li></ul><p>Familiar if you come from Docker Desktop. Also available as a desktop app for Windows and Linux. Free and open source (Apache-2.0); not affiliated with Docker, Inc. or SUSE.</p>" \
      com.docker.extension.screenshots='[{"alt":"Containers grouped by Compose project","url":"https://raw.githubusercontent.com/Hemi131/Pierside/main/docs/images/containers.png"},{"alt":"Merged logs of a Compose project","url":"https://raw.githubusercontent.com/Hemi131/Pierside/main/docs/images/compose-logs.png"},{"alt":"Files of a container in the editor","url":"https://raw.githubusercontent.com/Hemi131/Pierside/main/docs/images/files-editor.png"},{"alt":"Engines at a glance: the local engine and a server over SSH","url":"https://raw.githubusercontent.com/Hemi131/Pierside/main/docs/images/engines-glance.png"},{"alt":"AI access: Pierside asks before an assistant changes something","url":"https://raw.githubusercontent.com/Hemi131/Pierside/main/docs/images/ai-approval.png"}]' \
      com.docker.extension.changelog="<p>What's new in this version: see the <a href='https://github.com/Hemi131/Pierside/blob/main/CHANGELOG.md'>changelog</a>.</p>"

# Static busybox for the debug helper (services/debughelper.py): run chrooted into a container that has no
# shell, it brings its own sh, find, stat… (Debian's build has the standalone shell and prefers its
# applets). Both CPU kinds, since an SSH engine can be the other one. This image's own is installed (so
# licenses.sh and the release's sources tar take it like every other Debian package); the other one is
# the same source package, downloaded. Each must be named busybox (another name: "applet not found").
ARG TARGETARCH
RUN case "$TARGETARCH" in amd64) other=arm64 ;; arm64) other=amd64 ;; *) echo "no busybox for $TARGETARCH" >&2; exit 1 ;; esac \
 && dpkg --add-architecture "$other" && apt-get update -q \
 && apt-get install -y -q --no-install-recommends busybox-static \
 && mkdir -p "/opt/pierside/busybox/$TARGETARCH" "/opt/pierside/busybox/$other" /tmp/bb \
 && cp "$(readlink -f "$(command -v busybox)")" "/opt/pierside/busybox/$TARGETARCH/busybox" \
 && cd /tmp/bb && apt-get download -q "busybox-static:$other" \
 && src=$(dpkg-query -W -f='${source:Package} ${source:Version}' busybox-static) \
 && osrc=$(dpkg-deb -f busybox-static_*.deb Source | sed 's/ *(\(.*\))/ \1/') \
 && case "$osrc" in *" "*) ;; *) osrc="$osrc $(dpkg-deb -f busybox-static_*.deb Version)" ;; esac \
 && { [ "$src" = "$osrc" ] || { echo "busybox-static for $other is from $osrc, not $src: its source wouldn't be in the sources tar" >&2; exit 1; }; } \
 && dpkg-deb -f busybox-static_*.deb Built-Using > /opt/pierside/busybox/built-using \
 && dpkg-deb -x busybox-static_*.deb x && cp x/usr/bin/busybox "/opt/pierside/busybox/$other/busybox" \
 && cd / && rm -rf /tmp/bb /var/lib/apt/lists/* && dpkg --remove-architecture "$other" \
 && chmod 755 /opt/pierside/busybox/*/busybox
COPY backend/app ./app
# Bytecode in the image: the backend runs from /backend/app (WORKDIR), which pip doesn't compile, so
# every new container compiled it on its first start (~0.3 s after each update; measured on 2.3.0).
RUN --mount=type=cache,target=/root/.cache/pip pip install . && python -m compileall -q /backend/app
# Licence texts of the Python packages (/licenses/backend.txt, and backend-native.txt for what they have
# compiled in); fails on a licence not allowed.
RUN --mount=type=cache,target=/root/.cache/pip --mount=type=bind,source=backend,target=/tmp/lic \
    --mount=type=bind,from=native-licenses,source=/out,target=/tmp/rust \
    sh /tmp/lic/licenses.sh /tmp/rust

COPY metadata.json icon.svg LICENSE NOTICE THIRD_PARTY_NOTICES.md /
# Rancher copies the compose file's whole directory out of the image, so keep it in its own dir.
COPY docker-compose.yaml /compose/docker-compose.yaml
COPY --from=ui-build /ui/build /ui
COPY --from=host-build /out /host
COPY --from=host-build /usr/local/go/LICENSE /licenses/go.txt
COPY LICENSE NOTICE THIRD_PARTY_NOTICES.md /licenses/
RUN cp /ui/third-party-licenses.txt /licenses/ui.txt

ENV PYTHONUNBUFFERED=1 \
    PIERSIDE_VERSION=${VERSION}
CMD ["python", "-m", "app.server"]
