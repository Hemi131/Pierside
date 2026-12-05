#!/bin/sh
# Writes the licence file of Pierside's own engine: every Alpine package in it with its licence,
# where its source is published (the release's sources tar), each package's licence / copyright /
# NOTICE files from its source (notices/<origin>.txt) and the full text of every licence named (license-texts/<id>.txt).
# Fails on a licence that isn't in licenses-allowed.txt and on a package or licence without its
# file: run notices.sh (make.ps1 engine-notices) after a package change.
#   licenses.sh <dir with licenses-allowed.txt, notices/, license-texts/> <out> <engine version>
set -eu
dir=$1
out=$2
version=$3
release=$(cat /etc/alpine-release)
branch=v$(echo "$release" | cut -d. -f1,2)

awk -F: '
	/^P:/ { p = substr($0, 3) }
	/^V:/ { v = substr($0, 3) }
	/^o:/ { o = substr($0, 3) }
	/^L:/ { l = substr($0, 3) }
	/^$/ { if (p != "") print p " " v " (" o "): " l; p = v = o = l = "" }
	END { if (p != "") print p " " v " (" o "): " l }
' /lib/apk/db/installed | sort >/tmp/packages

# Every licence named in an expression (AND / OR / WITH, brackets) must be allowed and have its text.
sed -n 's/^.*): //p' /tmp/packages | tr '()' '  ' | tr ' ' '\n' |
	grep -v -e '^$' -e '^AND$' -e '^OR$' -e '^WITH$' | sort -u >/tmp/ids
bad=$(grep -vxF -f "$dir/licenses-allowed.txt" /tmp/ids || true)
if [ -n "$bad" ]; then
	echo "licences not allowed in the engine: $bad" >&2
	grep -F "$bad" /tmp/packages >&2 || true
	exit 1
fi
sed -n 's/^[^(]*(\([^)]*\)):.*$/\1/p' /tmp/packages | sort -u >/tmp/origins
missing=""
for o in $(cat /tmp/origins); do [ -s "$dir/notices/$o.txt" ] || missing="$missing notices/$o.txt"; done
for id in $(cat /tmp/ids); do [ -s "$dir/license-texts/$id.txt" ] || missing="$missing license-texts/$id.txt"; done
if [ -n "$missing" ]; then
	echo "missing in app/engine (run make.ps1 engine-notices):$missing" >&2
	exit 1
fi

{
	echo "Pierside's own engine $version (a WSL2 distro) is made of Alpine Linux $release packages."
	echo "Each package's source: its build recipe in Alpine's aports at"
	echo "https://gitlab.alpinelinux.org/alpine/aports/-/tree/${branch#v}-stable (main/<origin>, community/<origin>)"
	echo "and the source archives the recipe names, kept by Alpine at"
	echo "https://distfiles.alpinelinux.org/distfiles/$branch/"
	echo
	echo "Source code. The complete source of every package in this engine, as Alpine Linux built it"
	echo "(the aports build recipes and patches, and the source archives they name), is published next"
	echo "to the engine's download, as pierside-engine-$version-sources.tar on the same release at"
	echo "https://github.com/Hemi131/Pierside/releases (some packages are under the GNU GPL, LGPL or"
	echo "MPL, named below)."
	echo
	echo "Contents: Part 1, the packages and their licences; Part 2, each package's licence, copyright"
	echo "and NOTICE files from its source; Part 3, the full text of each licence."
	echo
	echo "Part 1: package, version (origin): licence"
	echo
	cat /tmp/packages
	echo
	echo "Part 2: licence, copyright and NOTICE files of each package (by origin)"
	for o in $(cat /tmp/origins); do
		echo
		echo "================================================================================"
		cat "$dir/notices/$o.txt"
	done
	echo
	echo "Part 3: licence texts"
	for id in $(cat /tmp/ids); do
		echo
		echo "================================================================================"
		echo "$id"
		echo
		cat "$dir/license-texts/$id.txt"
	done
} >"$out"
