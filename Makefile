IMAGE ?= pierside/extension
TAG ?= dev
# Build as this release (e.g. VERSION=2.0.0): the image reports it, and the app runs that release's
# backend image and updates like the published app. Empty: a development build (app 0.0.0 on :edge).
VERSION ?=
REF = $(IMAGE):$(TAG)
DD_REF = pierside/pierside-extension:$(TAG)
# Docker Desktop's engine (its own context on macOS / Windows; on Linux it may be desktop-linux too).
DD_CONTEXT ?= desktop-linux
# Rancher names the compose project rd-extension-<sanitised image id>.
BACKEND_FILTER = label=com.docker.compose.service=pierside

.PHONY: build install uninstall reinstall dev logs test dd-build dd-install dd-reinstall dd-uninstall dd-dev dd-logs app-sidecar app-dev app-build app-build-docker engine-rootfs engine-test engine-cli engine-notices

build:
	docker build $(if $(VERSION),--build-arg VERSION=$(VERSION)) -t $(REF) .

install: build
	rdctl extension install $(REF)

uninstall:
	-rdctl extension uninstall $(REF)

# Rancher treats an install of an already-installed tag as a no-op, so uninstall first.
reinstall: build uninstall
	rdctl extension install $(REF)

# The backend's TCP port is picked by Docker; hand it and the session token to the dev UI.
dev:
	id=$$(docker ps -q --filter label=com.pierside.backend=true | head -n1); \
	cd ui && VITE_PIERSIDE_BACKEND=http://127.0.0.1:$$(docker port $$id 8080/tcp | head -n1 | sed 's/.*://') \
	VITE_PIERSIDE_TOKEN=$$(docker exec $$id cat /run/pierside-token) npm run dev

# Every suite in dev/tests (see make.ps1's Test-All): the Python ones in the image, with the working copy's
# backend mounted and a fresh /data. SUITE=<part of a file name> runs only the matching ones; FULL=1 runs
# the symlink races in full (before a release). One after another (make.ps1 runs up to 3 at a time).
test:
	printf 'FROM $(REF)\nRUN pip install -q httpx==0.28.1\n' | docker build -q -t $(IMAGE):test - >/dev/null
	@failed=""; for f in $$(cd dev/tests && ls test_*.py test_*.mjs | grep -- "$(SUITE)"); do \
	  echo "==== $$f"; \
	  case $$f in \
	    *.mjs) node dev/tests/$$f ;; \
	    *) docker run --rm --entrypoint python -v "$(CURDIR)/backend/app:/src/app:ro" -v "$(CURDIR)/backend/app:/src/backend/app:ro" \
	         -v "$(CURDIR)/dev/tests:/t:ro" -v "$(CURDIR)/backend/pyproject.toml:/pyproject.toml:ro" -v /var/run/docker.sock:/var/run/docker.sock --tmpfs /data -w /src $(if $(FULL),-e PIERSIDE_TEST_FULL=1) $(IMAGE):test /t/$$f ;; \
	  esac || failed="$$failed $$f"; \
	done; \
	if [ -n "$$failed" ]; then echo "FAILED:$$failed"; exit 1; fi; echo "ALL SUITES PASS"

logs:
	docker logs -f --tail 200 $$(docker ps -q --filter $(BACKEND_FILTER) --filter label=com.docker.compose.project | head -n1)

# Docker Desktop extension: the main image built in Docker Desktop's engine, then the small variant
# with the compose file at the root (docker-desktop/Dockerfile). --force: a local image isn't from the
# Marketplace. `update` keeps the extension's data.
dd-build:
	docker --context $(DD_CONTEXT) build $(if $(VERSION),--build-arg VERSION=$(VERSION)) -t $(REF) .
	docker --context $(DD_CONTEXT) build -f docker-desktop/Dockerfile --build-arg BASE=$(REF) -t $(DD_REF) .

dd-install: dd-build
	docker extension install --force $(DD_REF)

dd-reinstall: dd-build
	@if docker extension ls | awk '{print $$1}' | grep -qx '$(firstword $(subst :, ,$(DD_REF)))'; then \
		docker extension update --force $(DD_REF); \
	else docker extension install --force $(DD_REF); fi

dd-uninstall:
	-docker extension rm $(DD_REF)

# Docker Desktop hides extension containers unless Settings -> Extensions -> "Show Docker Extensions
# system containers" is on; dd-dev and dd-logs need to see the backend.
DD_BACKEND = docker --context $(DD_CONTEXT) ps -q --filter label=com.pierside.backend=true --filter ancestor=$(DD_REF) | head -n1
DD_HIDDEN = echo "Pierside's backend is not visible: make dd-install, then turn on Show Docker Extensions system containers" >&2; exit 1

dd-dev:
	id=$$($(DD_BACKEND)); [ -n "$$id" ] || { $(DD_HIDDEN); }; \
	cd ui && VITE_PIERSIDE_BACKEND=http://127.0.0.1:$$(docker --context $(DD_CONTEXT) port $$id 8080/tcp | head -n1 | sed 's/.*://') \
	VITE_PIERSIDE_TOKEN=$$(docker --context $(DD_CONTEXT) exec $$id cat /run/pierside-token) npm run dev

dd-logs:
	id=$$($(DD_BACKEND)); [ -n "$$id" ] || { $(DD_HIDDEN); }; docker --context $(DD_CONTEXT) logs -f --tail 200 $$id

# ---- Desktop app (app/, Tauri) ---------------------------------------------------------------------
# Needs Rust (rustup), Node.js 18+ and, on Linux, the WebKitGTK build packages (app/build-linux.sh
# checks them and can install them).
TRIPLE = $(shell rustc -vV 2>/dev/null | sed -n 's/^host: //p')
SIDECAR = app/src-tauri/binaries/pierside-mcp-setup-$(TRIPLE)
# Where the setup helper comes from when Go isn't installed: a Pierside image, which has it built for
# every platform. app-dev uses the image built here.
SIDECAR_IMAGE ?= ghcr.io/hemi131/pierside:$(or $(VERSION),edge)
APP_CONFIG = $(if $(VERSION),--config '{"version":"$(VERSION)"}')
APP_BUNDLES_Linux = appimage,deb
APP_BUNDLES_Darwin = app
APP_BUNDLES ?= $(APP_BUNDLES_$(shell uname -s))

# The Claude Code / Devin CLI setup helper (host/mcpsetup), named by target triple as Tauri wants it:
# built with Go if it is installed, else copied out of $(SIDECAR_IMAGE).
# A public image needs no credentials, but a credential helper without a keyring (headless Linux; WSL,
# whose PATH has Rancher Desktop's docker-credential-secretservice) fails even that pull. Then once
# more on the same engine with an empty Docker config, and without that helper on the PATH: with no
# store configured, the CLI uses any docker-credential-secretservice it finds.
app-sidecar:
	@test -n "$(TRIPLE)" || { echo "Rust is not installed: https://rustup.rs" >&2; exit 1; }
	@mkdir -p app/src-tauri/binaries
	@if command -v go >/dev/null 2>&1; then \
	  echo "setup helper: building with Go"; \
	  cd host/mcpsetup && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o ../../$(SIDECAR) .; \
	else \
	  case "$(TRIPLE)" in \
	    x86_64-*-linux-*) f=linux/pierside-mcp-setup-amd64 ;; \
	    aarch64-*-linux-*) f=linux/pierside-mcp-setup-arm64 ;; \
	    x86_64-apple-*) f=darwin/pierside-mcp-setup-amd64 ;; \
	    aarch64-apple-*) f=darwin/pierside-mcp-setup-arm64 ;; \
	    *) echo "No prebuilt setup helper for $(TRIPLE): install Go" >&2; exit 1 ;; \
	  esac; \
	  echo "setup helper: from $(SIDECAR_IMAGE) ($$f)"; \
	  id=$$(docker create $(SIDECAR_IMAGE)) || \
	  { echo "setup helper: trying again without credentials (the image is public)"; \
	    nohelper=$$(printf %s "$$PATH" | tr : "\n" | while read -r d; do [ -x "$$d/docker-credential-secretservice" ] || printf %s: "$$d"; done); \
	    id=$$(DOCKER_HOST=$$(docker context inspect --format '{{.Endpoints.docker.Host}}') DOCKER_CONFIG=$$(mktemp -d) PATH="$$nohelper" "$$(command -v docker)" create $(SIDECAR_IMAGE)); } || exit 1; \
	  docker cp "$$id:/host/$$f" $(SIDECAR); ok=$$?; docker rm "$$id" >/dev/null; exit $$ok; \
	fi

app/node_modules:
	npm --prefix app ci --no-audit --no-fund

# Runs the app against the image built here (the container pierside-app is recreated when it changes).
app-dev: build
	$(MAKE) app-sidecar SIDECAR_IMAGE=$(REF)
	$(MAKE) app/node_modules
	python3 app/licenses.py prepare
	cd app && PIERSIDE_IMAGE=$(REF) npm run tauri dev -- $(APP_CONFIG)

# Bundles in app/src-tauri/target/release/bundle/ (Linux: AppImage and .deb). Without VERSION the app is
# 0.0.0 and runs the :edge backend image; PIERSIDE_IMAGE=<image> at start-up names another. The licence texts
# go into the bundle (app/licenses.py); only CI adds the AppImage's library list (linux-libs).
app-build: app-sidecar app/node_modules
	python3 app/licenses.py prepare
	npm --prefix app run tauri build -- --bundles $(APP_BUNDLES) $(APP_CONFIG)
	@echo "Bundles: app/src-tauri/target/release/bundle/"

# The Windows installer built in a Linux container (app/docker/Dockerfile), on any computer with Docker:
# no Rust, Node.js or Visual Studio needed. Installer in app/src-tauri/target/docker/.
app-build-docker:
	DOCKER_BUILDKIT=1 docker buildx build -f app/docker/Dockerfile --build-arg SIDECAR_IMAGE=$(SIDECAR_IMAGE) 	  --build-arg VERSION=$(VERSION) --output type=local,dest=app/src-tauri/target/docker .

# Pierside's own engine (Windows, WSL2): the distro's rootfs, its sha256 and licence list in app/engine/out/.
# Its version is app/engine/'s git tree (an installed engine is updated only when that changes).
ENGINE_VERSION = $(or $(shell git rev-parse --short=12 HEAD:app/engine 2>/dev/null),dev)$(if $(shell git status --porcelain -- app/engine 2>/dev/null),-dev)
engine-rootfs:
	DOCKER_BUILDKIT=1 docker buildx build --target out --build-arg VERSION=$(ENGINE_VERSION) \
	  --output type=local,dest=app/engine/out app/engine

# Its firewall rules and updates, in privileged throwaway containers.
engine-test:
	bash dev/tests/engine/run.sh

# After a package change: the packages' licence files and texts (committed), sources/ (gitignored).
# --no-cache: apk add takes Alpine's newest revisions now, as CI does (a cached layer keeps old ones).
# The docker CLI for Windows terminals the app downloads on demand (cli_download.rs), from the engine's
# own docker sources (sources/, from engine-notices; only those folders: BuildKit refuses some others).
engine-cli:
	rm -rf /tmp/pierside-cli-sources && mkdir -p /tmp/pierside-cli-sources
	cp -r $(wildcard app/engine/sources/docker-[0-9]*) $(wildcard app/engine/sources/docker-cli-compose-*) \
	  $(wildcard app/engine/sources/docker-cli-buildx-*) /tmp/pierside-cli-sources/
	DOCKER_BUILDKIT=1 docker buildx build --target cli-out --build-context sources=/tmp/pierside-cli-sources \
	  --build-context extra=app/licenses-extra --build-arg VERSION=$(ENGINE_VERSION) \
	  --output type=local,dest=app/engine/out app/engine
	rm -rf /tmp/pierside-cli-sources

engine-notices:
	DOCKER_BUILDKIT=1 docker buildx build --no-cache --target base --load -t pierside-engine-base:notices app/engine
	docker run --rm -v "$(CURDIR)/app/engine:/e" pierside-engine-base:notices sh -c \
	  "cp /lib/apk/db/installed /tmp/installed && apk add -q --no-cache curl git tar xz bzip2 zstd go && sh /e/notices.sh /tmp/installed /e/licenses-allowed.txt /e"
