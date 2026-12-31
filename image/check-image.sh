#!/usr/bin/env bash
# Smoke-check a Fates image (image.yml, and by hand after a local build). No model is called
# and nothing is started.
#
#   image/check-image.sh IMAGE [ARCH [VARIANT]]      (DOCKER names another docker command)
#
# Passes when the image runs on ARCH (uname -m, if given) as the non-root `agent` user, which
# owns /data; has ergon, claude, gh, git, kubectl and the fates command; embeds with the baked model
# and downloads off; refuses `up` with no
# FATES_REPOS (exit 2); and writes a set file that ergon itself accepts. Exits non-zero, with an ::error:: line, on the
# first check that fails. An image with any of the four scanners must run them all.
# With VARIANT (fates, wright or scan; image.yml gives it), the image must also be that one: only a scan image
# (built with SCANNERS) has scanners, and only a wright image has toolchain packs.
# A wright image (built with WRIGHT_TOOLCHAINS) must also run pi and
# node, have no npm, have daedalus's pi engine, and pass a check for each pack it lists; a Fates image must have no pi or node.
set -euo pipefail

image="${1:?usage: check-image.sh IMAGE [ARCH [VARIANT]]}"
arch="${2:-}"
variant="${3:-}"
case "$variant" in ""|fates|wright|scan) ;; *) echo "check-image.sh: no variant $variant" >&2; exit 2 ;; esac
found=fates
docker_cmd=${DOCKER:-docker}
fail() { echo "::error::$image: $*"; exit 1; }
sh_in() { $docker_cmd run --rm --entrypoint sh "$image" -c "$1"; }

if [ -n "$arch" ]; then
  got="$(sh_in 'uname -m')"
  [ "$got" = "$arch" ] || fail "runs as $got, not $arch"
  echo "runs as $got"
fi
[ "$(sh_in 'id -un')" = agent ] || fail "does not run as the agent user"
[ "$(sh_in 'stat -c %U /data')" = agent ] || fail "/data is not owned by agent"
sh_in 'ergon --help >/dev/null && claude --version >/dev/null && gh --version >/dev/null && git --version >/dev/null && command -v fates >/dev/null' \
  || fail "ergon, claude, gh, git or the fates command is missing"
# The Fates' runner-pod clients run kubectl with PATH=/usr/local/bin:/usr/bin:/bin (ergon issue 149).
# Read the whole output first: grep -q stops at the first line, and kubectl then dies writing
# the rest to a closed pipe, which fails the pipeline under pipefail.
kv=$(sh_in 'PATH=/usr/local/bin:/usr/bin:/bin kubectl version --client') || kv=
grep -q '^Client Version: v1\.' <<<"$kv" || fail "kubectl is missing from the runner-pod client's PATH"

# A wright image (built with WRIGHT_TOOLCHAINS) lists its packs in /opt/ergon-image/toolchains/
# installed: each must work, pi must run, and npm must be gone (image/Dockerfile says why).
if packs="$(sh_in 'cat /opt/ergon-image/toolchains/installed 2>/dev/null')" && [ -n "$packs" ]; then
  sh_in 'PI_OFFLINE=1 pi --version >/dev/null && node --version >/dev/null' || fail "pi or node doesn't run"
  sh_in 'python -c "import daedalus.engines.pi"' || fail "the pinned daedalus has no pi engine (it came in 0.17.0)"
  sh_in '! command -v npm >/dev/null' || fail "npm is still in the wright image"
  for p in $packs; do
    case "$p" in
      node) ;;
      go) sh_in 'go version >/dev/null' || fail "the go pack doesn't run" ;;
      git-ssh) sh_in 'command -v ssh >/dev/null && nc -h 2>&1 | grep -q -- "-X proxy_protocol"' || fail "the git-ssh pack has no ssh or CONNECT-capable nc" ;;
      python) sh_in 'python --version >/dev/null && uv --version >/dev/null' || fail "the python pack doesn't run" ;;
      *) fail "no check for toolchain pack $p (add one to check-image.sh)" ;;
    esac
  done
  found=wright
  echo "wright image: pi, node and $(echo $packs | tr ' ' ',')"
else
  sh_in '! command -v pi >/dev/null && ! command -v node >/dev/null' || fail "the Fates image has pi or node"
fi

if [ -n "$(sh_in 'for t in gitleaks trufflehog osv-scanner semgrep; do command -v $t || :; done')" ]; then
  sh_in 'gitleaks version && trufflehog --version && osv-scanner --version && semgrep --version' >/dev/null 2>&1 \
    || fail "a scanner is missing or doesn't run"
  [ "$found" = fates ] || fail "a $found image has scanners"
  found=scan
  echo "scan image: gitleaks, trufflehog, osv-scanner, semgrep"
fi
[ -z "$variant" ] || [ "$found" = "$variant" ] || fail "this is a $found image, not a $variant one"

sh_in 'python -c "from techne.core.embeddings import _get_embedding_model; list(_get_embedding_model(allow_download=False).embed([\"check\"]))"' >/dev/null 2>&1 \
  || fail "the embedding model doesn't load without a download"

set +e
out="$($docker_cmd run --rm "$image" up 2>&1)"; rc=$?
set -e
[ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q FATES_REPOS \
  || fail "up without FATES_REPOS did not refuse with exit 2 (got $rc: ${out:0:200})"

sh_in 'export FATES_REPOS=tenishai/kobo ERGON_HOME=/tmp/e && mkdir -p /tmp/e \
  && python /opt/ergon-fates/fates_entry.py setfile > /tmp/e/fates.toml && ergon check /tmp/e/fates.toml' >/dev/null \
  || fail "the set file the entrypoint writes doesn't pass ergon check"
# agents issue 208: the Fates' runner is another user agent can reach only through the one
# sudo rule, and it can't read agent's home or /data.
sh_in 'sudo -n -u runner /opt/ergon-fates/runner-exec probe' | grep -q "^runner-exec: uid 10002" \
  || fail "agent can't reach runner-exec as the runner user"
$docker_cmd run --rm --user runner --entrypoint sh "$image" -c 'ls /data || ls /home/agent' >/dev/null 2>&1 \
  && fail "the runner user can read /data or agent's home"
sh_in 'export FATES_REPOS=tenishai/kobo ERGON_HOME=/tmp/e && python /opt/ergon-fates/fates_entry.py setfile' \
  | grep -q '^runner = \["sudo"' || fail "the set file doesn't hand the Fates the runner"
# agents issue 266: Temperance and Constance can start python3, so a pull request's code reaches a
# command of theirs. Start each one's tool server as daedalus would, from the bundle ergon renders
# here, and have it run such code: it must be the runner, and unable to read a file only agent can.
probes="$($docker_cmd run --rm -i --entrypoint sh "$image" -c 'export FATES_REPOS=tenishai/kobo ERGON_HOME=/tmp/e \
  && mkdir -p /tmp/e && python /opt/ergon-fates/fates_entry.py setfile > /tmp/e/fates.toml \
  && ergon fates /tmp/e/fates.toml >/dev/null && exec /opt/ergon/bin/python -' < "$(dirname "$0")/check_probes.py" 2>&1)" \
  || fail "a Fate's probes don't run as the runner: ${probes: -600}"
echo "$probes"
echo "$image: tools, user, runner, embedding model, refusal and set file check out"
