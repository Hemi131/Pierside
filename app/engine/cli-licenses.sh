#!/bin/sh
# The licence file of the docker CLI for Windows terminals (windows-cli.sh): in its download as
# LICENSES.txt and in the app's About → Open-source licenses (docker-cli.txt, app/licenses.py).
# Its source is the engine's: the notices of the docker, docker-cli-compose and docker-cli-buildx
# origins (notices/, made by notices.sh) and Go's own licence (the standard library is in every
# binary). Fails on a Go module in a binary without a licence file in those notices.
#   cli-licenses.sh <dir with notices/, license-texts/> <modules list> <app/licenses-extra/go.txt> <out> <engine version>
set -eu
dir=$1
modules=$2
golicense=$3
out=$4
version=$5
notices="$dir/notices/docker.txt $dir/notices/docker-cli-compose.txt $dir/notices/docker-cli-buildx.txt"
for f in $notices "$golicense" "$dir/license-texts/Apache-2.0.txt" "$dir/license-texts/BSD-3-Clause.txt"; do
	[ -s "$f" ] || { echo "missing: $f (run make.ps1 engine-notices)" >&2; exit 1; }
done

# The folders that have a licence file (--- vendor/<module path>/LICENSE …).
cat $notices | sed -n 's|^--- vendor/\(.*\)/[^/]*$|\1|p' | sort -u >/tmp/licensed
missing=""
while read -r m; do
	[ -n "$m" ] || continue
	# The module's own folder, or one above it (a repository's licence covering its submodules).
	p=$m
	found=""
	while [ -n "$p" ]; do
		if grep -qxF "$p" /tmp/licensed; then found=1; break; fi
		case $p in */*) p=${p%/*} ;; *) p="" ;; esac
	done
	[ -n "$found" ] || missing="$missing $m"
done <"$modules"
if [ -n "$missing" ]; then
	echo "Go modules in the docker CLI without a licence file in app/engine/notices:$missing" >&2
	exit 1
fi

{
	echo "The docker CLI for Windows that Pierside downloads for terminals (engine version $version):"
	echo "docker.exe (Docker CLI, github.com/docker/cli), cli-plugins/docker-compose.exe (Docker Compose,"
	echo "github.com/docker/compose) and cli-plugins/docker-buildx.exe (Docker Buildx, github.com/docker/buildx),"
	echo "each under the Apache License 2.0, built for Windows by Pierside from the same source archives as"
	echo "the Alpine Linux packages docker-cli, docker-cli-compose and docker-cli-buildx in Pierside's own"
	echo "engine. Docker is a trademark of Docker, Inc.; Pierside is not affiliated with Docker, Inc."
	echo
	echo "Source code: the source archives (with the Go modules compiled in) and Alpine's build recipes are"
	echo "in pierside-engine-$version-sources.tar on the same release at"
	echo "https://github.com/Hemi131/Pierside/releases (folders docker-*, docker-cli-compose-*,"
	echo "docker-cli-buildx-*), and the build steps in Pierside's app/engine/windows-cli.sh."
	echo
	echo "Contents: Part 1, the licence, copyright and NOTICE files from the sources (the projects' own and"
	echo "those of every Go module they include); Part 2, the Go standard library's licence; Part 3, the"
	echo "full text of the Apache License 2.0 and the BSD 3-Clause licence."
	echo
	echo "Part 1"
	for f in $notices; do
		echo
		echo "================================================================================"
		cat "$f"
	done
	echo
	echo "Part 2: Go (the standard library, compiled into each binary)"
	echo
	# go.txt's heading names the setup helper: only the licence itself.
	sed -n '/^Copyright/,$p' "$golicense"
	echo
	echo "Part 3"
	for id in Apache-2.0 BSD-3-Clause; do
		echo
		echo "================================================================================"
		echo "$id"
		echo
		cat "$dir/license-texts/$id.txt"
	done
} >"$out"
echo "$out: $(wc -c <"$out") bytes"
