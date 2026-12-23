#!/bin/sh
# 6a: does the suite co-install? (docs/design.md §6a)
#
#   smoke/run.sh <python> [venv-dir]
#
# Installs requirements.txt (ergon's version set) from PyPI into one fresh venv,
# then check.py imports each package and checks it is the pinned release. Needs uv.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
py=${1:?usage: run.sh <python> [venv-dir]}
venv=${2:-$here/.venv}

echo "== install ($("$py" --version 2>&1), uv $(uv --version | cut -d' ' -f2))"
uv venv -q --seed --python "$py" "$venv"
uv pip install -q --python "$venv/bin/python" -r "$here/requirements.txt"
exec "$venv/bin/python" -I "$here/check.py" "$here/requirements.txt"
