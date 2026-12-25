# Pierside's own engine: the rootfs of a WSL2 distro (Alpine + dockerd), imported by the desktop app
# with `wsl --import`. Built by `make.ps1 engine-rootfs` / `make engine-rootfs` / CI into
#   out/pierside-engine-<VERSION>-x86_64.tar.gz  (+ .sha256); VERSION = app/engine/'s git tree
#   out/engine-licenses.txt
#   docker build --target out --output type=local,dest=out --build-arg VERSION=<v> app/engine
# notices/ and license-texts/ come from notices.sh, run in the target base: make.ps1 engine-notices.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS base
# Pinned by version prefix: Alpine drops a package's old revisions from its mirrors.
# tar: GNU tar for updates (it replaces a file instead of writing into it, see pierside-engine.sh
# apply-update). busybox-static: the tools an update runs on while it replaces all others (finish-update).
# A Docker or Alpine security fix needs a change here (a new engine version), else an
# installed engine keeps its packages: dev/RELEASING.md.
# apk upgrade: the base image's own packages (busybox, musl, ...) follow the mirror too, so they match
# aports 3.25-stable, which notices.sh takes their source from (a fix released after the image was made).
RUN apk upgrade --no-cache && apk add --no-cache \
      docker~29.10 docker-cli-compose~5.8 docker-cli-buildx~0.39 \
      iptables~1.8 ip6tables~1.8 nftables~1.1 iproute2~7.3 \
      ca-certificates tar busybox-static

FROM base AS rootfs
COPY wsl.conf /etc/wsl.conf
COPY --chmod=755 pierside-engine.sh /usr/local/sbin/pierside-engine
COPY licenses.sh licenses-allowed.txt /tmp/lic/
COPY notices/ /tmp/lic/notices/
COPY license-texts/ /tmp/lic/license-texts/
ARG VERSION=0.0.0
# manifest: the files this version brings, so an update can delete the ones a newer one drops.
RUN mkdir -p /etc/pierside /usr/share/pierside \
 && echo "$VERSION" >/etc/pierside/engine-version \
 && sh /tmp/lic/licenses.sh /tmp/lic /usr/share/pierside/engine-licenses.txt "$VERSION" \
 && rm -rf /tmp/lic /var/cache/apk/* \
 && find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp \) -prune \
      -o ! -type d -print \
    | grep -v -x -e /etc/hosts -e /etc/hostname -e /etc/resolv.conf -e /.dockerenv \
    | sort >/etc/pierside/manifest

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS pack
RUN apk add --no-cache tar gzip
COPY --from=rootfs / /r
ARG VERSION=0.0.0
RUN mkdir /out \
 && rm -f /r/.dockerenv \
 && tar -C /r --numeric-owner --sort=name -cf - . | gzip -9n >/out/pierside-engine-$VERSION-x86_64.tar.gz \
 && cd /out && sha256sum pierside-engine-$VERSION-x86_64.tar.gz >pierside-engine-$VERSION-x86_64.tar.gz.sha256 \
 && cp /r/usr/share/pierside/engine-licenses.txt /out/

FROM scratch AS out
COPY --from=pack /out/ /

# The docker CLI for Windows terminals, which the desktop app downloads on demand (cli_download.rs):
# cross-built from the source archives of the engine's own docker packages (sources/, made by
# notices.sh: make.ps1 engine-notices), so the versions match the engine's. Built by
# `make.ps1 engine-cli` / CI into out/pierside-docker-cli-<VERSION>-windows-x86_64.tar.gz (+ .sha256)
# and out/cli-licenses.txt. Two named contexts: `sources`, a folder with only the docker, docker-cli-compose
# and docker-cli-buildx folders of sources/ (all of sources/ isn't sendable: BuildKit refuses some of
# aports' files), and `extra`, app/licenses-extra (Go's licence, go.txt):
#   docker buildx build --target cli-out --build-context sources=<that folder> \
#     --build-context extra=app/licenses-extra --build-arg VERSION=<v> \
#     --output type=local,dest=app/engine/out app/engine
FROM base AS windows-cli
RUN apk add --no-cache go
COPY windows-cli.sh cli-licenses.sh /cli/
COPY notices/ /cli/notices/
COPY license-texts/ /cli/license-texts/
COPY --from=extra go.txt /cli/go.txt
ARG VERSION=0.0.0
RUN --mount=type=bind,from=sources,target=/sources \
    sh /cli/windows-cli.sh /sources /out "$VERSION" \
 && sh /cli/cli-licenses.sh /cli /b/modules /cli/go.txt /out/cli-licenses.txt "$VERSION" \
 && cp /out/cli-licenses.txt /out/docker-cli/LICENSES.txt \
 && f=pierside-docker-cli-$VERSION-windows-x86_64.tar.gz \
 && tar -C /out/docker-cli --numeric-owner --owner=0 --group=0 --mtime=@0 --sort=name -cf - . | gzip -9n >/out/$f \
 && cd /out && sha256sum $f >$f.sha256

FROM scratch AS cli-out
COPY --from=windows-cli /out/pierside-docker-cli-* /out/cli-licenses.txt /
