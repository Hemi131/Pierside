#!/bin/sh
# Run in the image build after the backend is installed (Dockerfile). Writes the licence texts (and
# NOTICE files) of every installed Python package to /licenses/backend.txt, and fails when a package's
# licence isn't in licenses-allowed.txt: a new GPL or unknown licence must be looked at first.
set -eu
here=$(dirname "$0")
# Pinned: 6.0.0 no longer finds licence files in dist-info/licenses/ (PEP 639) and writes UNKNOWN.
pip install -q pip-licenses==5.5.5
skip="pip-licenses prettytable wcwidth pierside-backend"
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
