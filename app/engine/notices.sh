#!/bin/sh
# Collects the licence, copyright and NOTICE files of every package in Pierside's own engine from
# the source Alpine built it from (the package's aports recipe, then the source archives it names),
# and the SPDX text of every allowed licence. licenses.sh puts both into engine-licenses.txt and
# fails on a package without notices, so run this after a package change:
#   make.ps1 engine-notices / make engine-notices  (in the Dockerfile's target base, app/engine mounted)
# Writes notices/<origin>.txt and license-texts/<SPDX id>.txt (both committed) and sources/ (the
# recipes and source archives, gitignored). CI runs it too and attaches sources/ to the release as
# pierside-engine-<version>-sources.tar, which engine-licenses.txt names.
#   notices.sh <installed apk db> <allowed licences> <out dir>
set -eu
db=$1
allowed=$2
out=$3
ref=${APORTS_REF:-3.25-stable}
# Alpine's own mirror of aports on GitHub: GitLab refuses CI runners' downloads (verified).
aports=${APORTS_GIT:-https://github.com/alpinelinux/aports.git}
# Alpine keeps a copy of every source archive it built from, all on one host: asked first. The
# upstream address only when it lacks one (several upstreams refuse or time out CI runners: Alpine's
# GitLab answers 418, gmplib.org doesn't connect; seen in CI).
distfiles=https://distfiles.alpinelinux.org/distfiles/v${ref%-stable}
spdx=https://raw.githubusercontent.com/spdx/license-list-data/main/text
# Retries only what may pass (timeouts, 429, 5xx), not a refusal; a stalled transfer is given up.
get() { curl -fsSL --connect-timeout 20 --speed-limit 1024 --speed-time 60 --retry 3 --retry-delay 3 "$@"; }
mkdir -p "$out/notices" "$out/license-texts" "$out/sources"

while read -r id; do
	[ -n "$id" ] || continue
	get -o "$out/license-texts/$id.txt" "$spdx/$id.txt"
done <"$allowed"

# Licence files: at the top of the source tree (<dir>/<file>) or in its doc/, in a LICENSES/ folder, and
# those of vendored Go modules and Rust crates, also in an archive that is only the vendor tree
# (vendor/<crate>/LICENSE: libpathrs's vendor archive, and the ones made below for Go modules).
is_notice='^([^/]+/LICENSES/[^/]+|([^/]+/)*vendor/(.*/)?(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE)[^/]*|[^/]+/(doc/)?(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|UNLICENSE)[^/]*)$'
# ... but not folders or source files named so (license.go, notice.c).
not_text='(/|\.(go|c|h|cc|cpp|py|js|ts|rs|s|sh|java|pl|rb|in|am|m4|json|yaml|yml|html|xml|tmpl))$'

# origin and version (the packages of one origin share both)
awk -F: '/^V:/ { v = substr($0, 3) } /^o:/ { o = substr($0, 3) }
	/^$/ { if (o != "") print o " " v; o = v = "" } END { if (o != "") print o " " v }' "$db" |
	sort -u >/tmp/origins

# The recipes of all origins, one sparse clone (only when a recipe isn't in sources/ yet).
clone() {
	[ -d /tmp/aports ] && return
	git clone -q --depth 1 --branch "$ref" --filter=blob:none --sparse "$aports" /tmp/aports </dev/null
	(cd /tmp/aports && git sparse-checkout set --no-cone $(awk '{ print "/main/" $1 "/"; print "/community/" $1 "/" }' /tmp/origins))
}

missing=""
while read -r o v; do
	echo "$o $v" >&2
	dir="$out/sources/$o-$v"
	rec="$dir/aports"
	if [ ! -f "$rec/APKBUILD" ]; then
		clone
		for repo in main community; do
			if [ -f "/tmp/aports/$repo/$o/APKBUILD" ]; then
				rm -rf "$rec" && mkdir -p "$dir" && cp -r "/tmp/aports/$repo/$o" "$rec"
				break
			fi
		done
	fi
	[ -f "$rec/APKBUILD" ] || { echo "$o: no recipe in aports $ref" >&2; exit 1; }
	# The recipe's version and sources (sourced in a subshell, as abuild does).
	(
		set +eu
		cd "$rec"
		CARCH=x86_64 CHOST=x86_64-alpine-linux-musl CTARGET=x86_64-alpine-linux-musl CBUILD=x86_64-alpine-linux-musl
		startdir=$PWD srcdir=/nonexistent pkgdir=/nonexistent
		. ./APKBUILD
		echo "$pkgver-r$pkgrel"
		for s in $source; do echo "$s"; done
	) >/tmp/recipe
	got=$(head -1 /tmp/recipe)
	[ "$got" = "$v" ] || { echo "$o: installed $v, but aports $ref has $got" >&2; exit 1; }

	urls=""
	: >/tmp/files
	: >/tmp/archives
	for s in $(tail -n +2 /tmp/recipe); do
		case $s in *://*) ;; *) continue ;; esac
		case $s in *::*) name=${s%%::*} url=${s#*::} ;; *) url=$s name=${s##*/} ;; esac
		urls="$urls $url"
		if [ ! -s "$dir/$name" ]; then
			get -o "$dir/$name.part" "$distfiles/$name" 2>/dev/null || get -o "$dir/$name.part" "$url" ||
				{ echo "$o: $name: neither in Alpine's distfiles nor at $url" >&2; exit 1; }
			mv "$dir/$name.part" "$dir/$name"
		fi
		case $name in *.tar* | *.tgz | *.tbz2 | *.txz) ;; *) continue ;; esac
		echo "$name" >>/tmp/archives
		# A Go module without a vendor tree (docker-cli-compose): the build downloads its modules, which
		# are then compiled into the binary. Their sources, with their licence files, as a vendor archive
		# next to it (in the sources tar too), made with the module's own go.sum.
		case $name in *.vendor.tar.gz) continue ;; esac
		tar -tf "$dir/$name" >/tmp/names
		top=$(head -1 /tmp/names | cut -d/ -f1)
		grep -qx "$top/go.mod" /tmp/names || continue
		grep -qx "$top/vendor/modules.txt" /tmp/names && continue
		vendor="${name%%.t*}.vendor.tar.gz"
		if [ ! -s "$dir/$vendor" ]; then
			command -v go >/dev/null || { echo "$o: $name needs go to vendor its modules (apk add go)" >&2; exit 1; }
			rm -rf /tmp/gm && mkdir /tmp/gm
			# go mod vendor wants the packages too: the whole tree, then only vendor/ is kept.
			tar -xf "$dir/$name" -C /tmp/gm
			(cd "/tmp/gm/$top" && GOTOOLCHAIN=local GOFLAGS=-mod=mod go mod vendor </dev/null) ||
				{ echo "$o: go mod vendor failed for $name" >&2; exit 1; }
			tar -czf "$dir/$vendor.part" -C "/tmp/gm/$top" vendor && mv "$dir/$vendor.part" "$dir/$vendor"
			rm -rf /tmp/gm
		fi
		echo "$vendor" >>/tmp/archives
		urls="$urls (and $vendor: its Go modules, made with go mod vendor)"
	done
	while read -r name; do
		tar -tf "$dir/$name" | grep -E -i "$is_notice" | grep -v -E -i "$not_text" >/tmp/list || true
		[ -s /tmp/list ] || continue
		rm -rf /tmp/x && mkdir /tmp/x
		tar -xf "$dir/$name" -C /tmp/x -T /tmp/list
		# Each text once (vendored modules repeat the same licence), headed by every file that has it.
		(cd /tmp/x && while read -r f; do [ -f "$f" ] && md5sum "$f"; done) </tmp/list | sort >/tmp/sums
		for h in $(cut -d' ' -f1 /tmp/sums | uniq); do
			# The top folder left out, except a vendor archive's (vendor/<module>/LICENSE).
			grep "^$h " /tmp/sums | cut -d' ' -f3- | sed -e '/^vendor\//s|^|--- |' -e '/^--- /!s|^[^/]*/|--- |' >>/tmp/files
			first=$(grep -m1 "^$h " /tmp/sums | cut -d' ' -f3-)
			{ printf '\n'; cat "/tmp/x/$first"; printf '\n'; } >>/tmp/files
		done
	done </tmp/archives
	{
		echo "$o $v"
		echo "source:${urls:- Alpine Linux's own (aports $ref, $o)}"
		echo
		if [ -s /tmp/files ]; then
			cat /tmp/files
		else
			echo "(no licence file in its source; the licence named in the list applies, its text is below)"
		fi
	} >"$out/notices/$o.txt"
	[ -s /tmp/files ] || missing="$missing $o"
done </tmp/origins

echo "origins: $(wc -l </tmp/origins); no licence file in the source:${missing:- none}"
