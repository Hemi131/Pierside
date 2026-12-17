# Pierside's own engine: the rootfs of a WSL2 distro (Alpine + dockerd), imported by the desktop app
# with `wsl --import`. Built by `make.ps1 engine-rootfs` / `make engine-rootfs` / CI into
#   out/pierside-engine-<VERSION>-x86_64.tar.gz  (+ .sha256); VERSION = app/engine/'s git tree
#   out/engine-licenses.txt
#   docker build --target out --output type=local,dest=out --build-arg VERSION=<v> app/engine
# notices/ and license-texts/ come from notices.sh, run in the target base: make.ps1 engine-notices.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS base
# Pinned by version prefix: Alpine drops a package's old revisions from its mirrors.
# tar: GNU tar for updates (it replaces a file instead of writing into it, see pierside-engine.sh
# apply-update). A Docker or Alpine security fix needs a change here (a new engine version), else an
# installed engine keeps its packages: dev/RELEASING.md.
# apk upgrade: the base image's own packages (busybox, musl, ...) follow the mirror too, so they match
# aports 3.25-stable, which notices.sh takes their source from (a fix released after the image was made).
RUN apk upgrade --no-cache && apk add --no-cache \
      docker~29.10 docker-cli-compose~5.8 docker-cli-buildx~0.39 \
      iptables~1.8 ip6tables~1.8 nftables~1.1 iproute2~7.3 \
      ca-certificates tar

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
