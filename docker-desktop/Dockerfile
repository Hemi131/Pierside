# Pierside as a Docker Desktop extension: the same image, with the compose file at the image root.
#
# Docker Desktop copies only the compose file named in metadata.json (vm.composefile) and doesn't create
# its folder, so the file must be at the root. Rancher Desktop copies the compose file's whole folder,
# so the main image keeps it in /compose (at the root that would be the entire file system, ~211 MB).
# The metadata is derived from the main image's own file at build time, so the two never drift apart.
#
#   docker build -f docker-desktop/Dockerfile --build-arg BASE=pierside/extension:dev -t pierside/pierside-extension:dev .
ARG BASE=ghcr.io/hemi131/pierside:edge
FROM ${BASE}

RUN python - <<'PY'
import json, shutil
with open("/metadata.json") as f:
    meta = json.load(f)
meta["vm"]["composefile"] = "docker-compose.yaml"
with open("/metadata.json", "w") as f:
    json.dump(meta, f, indent=2)
shutil.copy("/compose/docker-compose.yaml", "/docker-compose.yaml")
PY

LABEL org.opencontainers.image.description="Pierside as a Docker Desktop extension: a desktop UI for your Docker engines, local and over SSH"
