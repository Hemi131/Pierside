#!/bin/sh
# Run in the image build after the backend is installed (Dockerfile). Writes the licence texts (and
# NOTICE files) of every installed Python package to /licenses/backend.txt, and fails when a package's
# licence isn't in licenses-allowed.txt: a new GPL or unknown licence must be looked at first.
# Then /licenses/backend-native.txt: what the packages have compiled in besides their own code (native.py),
# with the Rust crates' licences from the Dockerfile's native-licenses stage.
#   licenses.sh <cargo about output of the native-licenses stage>
set -eu
here=$(dirname "$0")
rust=$1
# Pinned: 6.0.0 no longer finds licence files in dist-info/licenses/ (PEP 639) and writes UNKNOWN. With what it
# needs, fixed by checksum: echo "pip-licenses==5.5.5" | uv pip compile --universal --python-version 3.12 \
#   --generate-hashes - -o licenses-tool.txt --custom-compile-command "see licenses.sh"
pip install -q --require-hashes --only-binary :all: -r "$here/licenses-tool.txt"
skip="pip-licenses prettytable wcwidth"
allowed=$(grep -v '^#' "$here/licenses-allowed.txt" | paste -sd ';')
# shellcheck disable=SC2086
pip-licenses --from=mixed --with-system --ignore-packages $skip --allow-only="$allowed" > /dev/null
mkdir -p /licenses
{
  printf 'Python packages installed in the Pierside image (unmodified)\n\n'
  printf 'AsyncSSH is offered under EPL-2.0 OR GPL-2.0-or-later; Pierside uses it under the\n'
  printf 'Eclipse Public License 2.0. Its source is in this image (site-packages/asyncssh) and at\n'
  printf 'https://github.com/ronf/asyncssh.\n\n'
  # shellcheck disable=SC2086
  pip-licenses --from=mixed --with-system --ignore-packages $skip --with-urls \
    --with-license-file --with-notice-file --no-license-path --format=plain-vertical
} > /licenses/backend.txt
pip uninstall -y -q pip-licenses prettytable wcwidth
python3 "$here/native.py" check
python3 "$here/native.py" write "$rust" /licenses/backend-native.txt
# The Python interpreter itself (built by the official python image from python.org's source).
cp "$(python3 -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')/LICENSE.txt" /licenses/python.txt
# The Debian packages (the base image's and busybox-static): each with its version, source package and copyright file, and
# the common licence texts those files refer to. Their sources: each release's image sources tar.
{
  printf 'Debian packages in the Pierside image (from its base image, python:3.12-slim, and busybox-static; unmodified)\n\n'
  printf 'Their complete source is attached to each Pierside release on GitHub as\n'
  printf 'pierside-image-<version>-sources.tar, and is also at https://sources.debian.org.\n\n'
  # deb_sources.py --check reads these lines.
  dpkg-query -W -f='${binary:Package} ${Version} (source: ${source:Package} ${source:Version})\n${Built-Using}\t${Static-Built-Using}\n' \
    | awk -F'\t' '/ \(source: /{ print; next } { for (i = 1; i <= NF; i++) if ($i != "") print "  built using: " $i }'
  # The busybox of the other architecture (Dockerfile) was built apart, maybe with another libc.
  other=/opt/pierside/busybox/built-using
  if [ -s "$other" ]; then sed 's/^/  built using: /' "$other"; fi
  for d in /usr/share/doc/*/; do
    p=$(basename "$d")
    [ -f "$d/copyright" ] || continue
    printf '\n%s\n%s\n\n' "------------------------------------------------------------------------------" "$p"
    cat "$d/copyright"
  done
} > /licenses/debian.txt
for lic in /usr/share/common-licenses/*; do
  [ -f "$lic" ] || continue
  if grep -q "common-licenses/$(basename "$lic")" /licenses/debian.txt; then
    printf '\n%s\n%s\n\n' "==============================================================================" "$lic" >> /licenses/debian.txt
    cat "$lic" >> /licenses/debian.txt
  fi
done
