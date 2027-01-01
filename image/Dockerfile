# The Fates image: ergon with a packaged Fates set (one cabal with its review engine, and
# Constance, Temperance and Prudence on Claude Code). image/README.md is the how-to;
# image/fates_entry.py is the entrypoint. Built from the root of this repo:
#
#   docker build -f image/Dockerfile -t ergon:local .
#
# ergon is installed from this checkout, and the suite from PyPI at the versions
# pyproject.toml pins.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

# git and gh: fates-dispatch.sh clones each PR and reads its description; tini reaps the
# children ergon starts; procps, jq and sqlite3 for the commands the Fates run.
# APT_REFRESH: change it to rebuild this layer and pick up Debian's fixes; the upgrade is
# otherwise cached at the revisions of its first build.
ARG APT_REFRESH=2026-12-01
RUN echo "apt refresh: $APT_REFRESH" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends git ca-certificates curl tini procps jq sqlite3 sudo \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# kubectl, for the Fates' runner-pod clients when `[fates] runner = "pod"` (ergon issue 149).
# The official release for the k3s minor we run, checked against dl.k8s.io's published sha256
# for each platform; /usr/local/bin is on the client's fixed PATH.
ARG KUBECTL_VERSION=v1.36.8
ARG KUBECTL_SHA256_AMD64=ce77dd448bc306a1dee7b5913fa805b2dd1d6039340b8032b17be1b1c0c79f4d
ARG KUBECTL_SHA256_ARM64=3ad73beb978d0457a1f5368c79dd8bbc0b2205bce24ed74c7a14c305bb7b7beb
ARG TARGETARCH
RUN case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) sum=$KUBECTL_SHA256_AMD64; arch=amd64 ;; \
      arm64) sum=$KUBECTL_SHA256_ARM64; arch=arm64 ;; \
      *) echo "no kubectl checksum for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${arch}/kubectl" \
 && echo "${sum}  /usr/local/bin/kubectl" | sha256sum -c - \
 && chmod 0755 /usr/local/bin/kubectl \
 && kubectl version --client >/dev/null

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

COPY pyproject.toml README.md LICENSE /src/
COPY src /src/src
RUN uv venv -q /opt/ergon \
 && VIRTUAL_ENV=/opt/ergon uv pip install -q --no-cache /src \
 && rm -rf /src \
 && ln -s "$(/opt/ergon/bin/python -c 'import claude_agent_sdk, os; print(os.path.dirname(claude_agent_sdk.__file__))')/_bundled/claude" /usr/local/bin/claude \
 && claude --version
ENV PATH=/opt/ergon/bin:$PATH

# The wright image (`ghcr.io/tenishai/ergon:<tag>-dev`): WRIGHT_TOOLCHAINS names the packs to install, one script
# each in image/toolchains (node, go, python, git-ssh). Any pack at all makes it a wright image, which
# gets node (pi needs it) and pi, the wright coder engine, pinned with its whole tree by
# image/pi/package-lock.json and installed without its install scripts. npm goes once pi is
# in. pi calls npm only to install pi packages (extensions), which a wright bundle doesn't
# list, and an RPC session starts without it. Node 26.15.1's npm bundles a tar with 22 high
# findings that only tar 8 fixes (npm 12.2.3 still takes ^7.5.22). Empty, the default, leaves
# out both: that is the Fates image, and with SCANNERS=1 the `-scan` one.
ARG WRIGHT_TOOLCHAINS=
COPY image/toolchains /opt/ergon-image/toolchains
COPY image/pi /opt/pi
RUN set -eu; \
    if [ -z "$WRIGHT_TOOLCHAINS" ]; then rm -rf /opt/pi; exit 0; fi; \
    packs="$(printf '%s' "node,$WRIGHT_TOOLCHAINS" | tr ',' '\n' | awk 'NF && !seen[$0]++')"; \
    for p in $packs; do \
      [ -f "/opt/ergon-image/toolchains/$p.sh" ] || { echo "no toolchain pack named $p" >&2; exit 1; }; \
      sh "/opt/ergon-image/toolchains/$p.sh"; \
    done; \
    printf '%s\n' $packs > /opt/ergon-image/toolchains/installed; \
    cd /opt/pi && npm ci --omit=dev --ignore-scripts --no-audit --no-fund --loglevel=error \
 && ln -s /opt/pi/node_modules/.bin/pi /usr/local/bin/pi \
 && PI_OFFLINE=1 pi --version \
 && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
      /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack

# The scan image (`ghcr.io/tenishai/ergon:<tag>-scan`): SCANNERS=1 adds the four scanners Nemesis runs.
ARG SCANNERS=
COPY image/scanners /opt/ergon-image/scanners
RUN [ -z "$SCANNERS" ] || sh /opt/ergon-image/scanners/install.sh

COPY image/fates_entry.py /opt/ergon-fates/fates_entry.py
# `fates <command>` inside the container, e.g. `docker exec fates fates status`.
RUN printf '#!/bin/sh\nexec /opt/ergon/bin/python /opt/ergon-fates/fates_entry.py "$@"\n' > /usr/local/bin/fates \
 && chmod 755 /usr/local/bin/fates
RUN useradd --uid 10001 --create-home agent \
 && mkdir -p /data && chown agent:agent /data
# The Fates run PR code as `runner`, never as `agent` (agents issues 208, 211 and 266): one sudo
# rule, and 0700 homes and /data, so the runner can't read the tokens, the Claude Code
# login or the set's state. fates_entry.py hands the seats the prefix when runner-exec exists.
COPY src/ergon/archetypes/fates/scripts/runner-exec /opt/ergon-fates/runner-exec
COPY image/runner.sudoers /etc/sudoers.d/runner
RUN useradd --uid 10002 --create-home --shell /usr/sbin/nologin runner \
 && chmod 700 /home/agent /data \
 && chown root:root /opt/ergon-fates/runner-exec /etc/sudoers.d/runner \
 && chmod 0755 /opt/ergon-fates/runner-exec && chmod 0440 /etc/sudoers.d/runner \
 && visudo -cf /etc/sudoers.d/runner

# The Fates ergon ships (src/ergon/archetypes/fates/) unless FATES_AGENTS names a
# tenishai/agents release tag.
ARG FATES_AGENTS_DEFAULT=builtin
ENV FATES_AGENTS_DEFAULT=${FATES_AGENTS_DEFAULT} ERGON_HOME=/data
# LiteLLM would otherwise fetch its model cost map and Anthropic beta-header config from its
# GitHub main branch at import. Use the copies bundled with the pinned version instead: no
# live data from a moving branch, and no refused requests at the egress proxy (ergon issue 157).
ENV LITELLM_LOCAL_MODEL_COST_MAP=True LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS=True
USER agent
WORKDIR /home/agent
# The Fates' memory recall wants an embedding model, and the set runs with downloads off,
# so bake it in (ergon issue 69), as daedalus-runtime does. Through techne's own loader,
# which hands fastembed a cache_dir under Path.home(), and after `USER agent`, so it lands in
# /home/agent/.cache where the Fates look. Then prove, in a fresh interpreter (the loader is
# a process singleton), that it embeds with downloads off.
RUN python -c "from techne.core.embeddings import _get_embedding_model; list(_get_embedding_model().embed(['warm the cache']))" \
 && python -c "from techne.core.embeddings import _get_embedding_model; list(_get_embedding_model(allow_download=False).embed(['build proof']))"
VOLUME /data
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/ergon/bin/python", "/opt/ergon-fates/fates_entry.py"]
CMD ["up"]
