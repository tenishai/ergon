#!/bin/sh
# Python: the image's own 3.12 and uv already serve a wright working on a Python repo, which
# makes its own venv (uv venv) in its checkout. Nothing to add; the pack exists so the list
# of toolchains a -dev image carries says so.
set -eu
python --version && uv --version
