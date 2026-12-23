# syntax=docker/dockerfile:1.7
# 6a: does the suite co-install? (docs/design.md §6a, issue #1)
#
# The same test CI runs (smoke/run.sh), in a clean container, for running it
# anywhere with Docker or Podman. The build is the test: it fails if the set
# doesn't install from PyPI or check.py fails.
#   docker build -t ergon-smoke:6a smoke/
#   docker run --rm ergon-smoke:6a      # prints the resolved set again

# 3.12 is the suite's floor (cabal, liminal and tenish-kobo require >=3.12).
FROM python:3.12-slim
# A pinned uv.
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv

COPY requirements.txt check.py run.sh /smoke/
RUN sh /smoke/run.sh python3 /venv

CMD ["/venv/bin/python", "-I", "/smoke/check.py", "/smoke/requirements.txt"]
