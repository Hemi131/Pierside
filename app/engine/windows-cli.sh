#!/bin/sh
# The docker CLI for Windows terminals, which the desktop app downloads on demand
# (app/src-tauri/src/cli_download.rs): docker.exe, and compose / buildx in cli-plugins/, cross-built
# from the very source archives the engine's own packages (docker-cli, docker-cli-compose,
# docker-cli-buildx) were built from, as their Alpine recipes build them. So the versions match the
# engine's, and the engine's notices and sources tar (pierside-engine-<version>-sources.tar) cover
# them. Run in the Dockerfile's windows-cli stage (the engine's packages installed, go added):
#   windows-cli.sh <sources dir from notices.sh> <out dir> <engine version>
set -eu
src=$1
out=$2
version=$3
export GOOS=windows GOARCH=amd64 CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS="-trimpath -buildvcs=false"
# Reproducible: the build time the docker CLI prints comes from here.
export SOURCE_DATE_EPOCH=0
mkdir -p "$out/docker-cli/cli-plugins" /b

# The source folder notices.sh made for an installed package: sources/<origin>-<version>.
pick() {
	awk -F: -v p="$1" '/^P:/ { n = substr($0, 3) } /^V:/ { v = substr($0, 3) } /^o:/ { o = substr($0, 3) }
		/^$/ { if (n == p) print o "-" v; n = v = o = "" } END { if (n == p) print o "-" v }' /lib/apk/db/installed
}
dir() {
	d="$src/$(pick "$1")"
	[ -n "$(pick "$1")" ] || { echo "$1 isn't installed in the engine" >&2; exit 1; }
	[ -d "$d/aports" ] || { echo "$d is missing: run make.ps1 engine-notices" >&2; exit 1; }
	echo "$d"
}
recipe() { sed -n "s/^$2=\\([^ #]*\\).*/\\1/p" "$1/aports/APKBUILD" | head -1; }

# docker (cli): GOPATH mode, as its own scripts and Alpine's recipe build it.
d=$(dir docker-cli)
v=$(recipe "$d" pkgver)
tar -xzf "$d/cli-$v.tar.gz" -C /b
mkdir -p /b/go/src/github.com/docker
mv "/b/cli-$v" /b/go/src/github.com/docker/cli
(
	cd /b/go/src/github.com/docker/cli
	GOPATH=/b/go VERSION=$v GITCOMMIT=$(recipe "$d" _cli_commit) GO_STRIP=1 DISABLE_WARN_OUTSIDE_CONTAINER=1 \
		./scripts/build/binary
	cp build/docker-windows-amd64.exe "$out/docker-cli/docker.exe"
)

# compose: its modules come from the vendor archive notices.sh made with the module's own go.sum.
d=$(dir docker-cli-compose)
v=$(recipe "$d" pkgver)
tar -xzf "$d/docker-cli-compose-$v.tar.gz" -C /b
tar -xzf "$d/docker-cli-compose-$v.vendor.tar.gz" -C "/b/compose-$v"
pkg=$(sed -n 's/^[[:space:]]*PKG=//p' "$d/aports/APKBUILD" | head -1)
(
	cd "/b/compose-$v"
	go build -mod=vendor -ldflags "-s -w -X '$pkg/internal.Version=v$v'" -o "$out/docker-cli/cli-plugins/docker-compose.exe" ./cmd
)

# buildx: vendored in its own source.
d=$(dir docker-cli-buildx)
v=$(recipe "$d" pkgver)
tar -xzf "$d/buildx-$v.tar.gz" -C /b
pkg=github.com/docker/buildx
(
	cd "/b/buildx-$v"
	go build -mod=vendor -ldflags "-s -w -X $pkg/version.Version=v$v -X $pkg/version.Revision=$(recipe "$d" _commit) -X $pkg/version.Package=$pkg" \
		-o "$out/docker-cli/cli-plugins/docker-buildx.exe" ./cmd/buildx
)

# The modules in each binary, for cli-licenses.sh: compose and buildx name them in their build info;
# the docker CLI (GOPATH mode) is built from its whole vendor tree.
go version -m "$out/docker-cli/cli-plugins/docker-compose.exe" "$out/docker-cli/cli-plugins/docker-buildx.exe" |
	awk '$1 == "dep" || $1 == "=>" { print $2 }' >/tmp/modules
# Only modules with a package in the tree (modules.txt also lists required ones nothing imports).
awk '/^# / { m = $2; next } /^#/ { next } NF && m != "" { print m }' /b/go/src/github.com/docker/cli/vendor/modules.txt >>/tmp/modules
sort -u /tmp/modules >/b/modules
echo "built: $(ls -l "$out/docker-cli" "$out/docker-cli/cli-plugins" | grep -c '\.exe') binaries, $(wc -l </b/modules) modules"
