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

FROM ${PYTHON_IMAGE}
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

WORKDIR /backend
COPY backend/pyproject.toml ./
COPY backend/app ./app
RUN --mount=type=cache,target=/root/.cache/pip pip install .
# Licence texts of the Python packages (/licenses/backend.txt); fails on a licence not allowed.
RUN --mount=type=cache,target=/root/.cache/pip --mount=type=bind,source=backend,target=/tmp/lic \
    sh /tmp/lic/licenses.sh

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
