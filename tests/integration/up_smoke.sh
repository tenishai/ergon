#!/bin/sh
# Issue 11's done-when, end to end: install ergon with the pinned suite from PyPI, `ergon up`
# the packaged lab set, check every child answers, then `ergon down` and check nothing is left.
#
#   tests/integration/up_smoke.sh
set -eu
here=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
export ERGON_HOME="$work/ergon-home"

# Issue 11's install line, literally: uv tool install, into a throwaway tool dir.
export UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin"
uv tool install -q --python "${UP_SMOKE_PYTHON:-3.12}" "$here"
ergon="$work/bin/ergon"

# No model key may reach the lab; prove it by setting one in ergon's own environment.
ANTHROPIC_API_KEY=sk-must-not-leak "$ergon" up > "$work/up.out" 2>&1 &
up_pid=$!
ok=0
for _ in $(seq 1 120); do
  if grep -q "is up" "$work/up.out"; then ok=1; break; fi
  kill -0 "$up_pid" 2>/dev/null || break
  sleep 1
done
cat "$work/up.out"
if [ "$ok" != 1 ]; then
  echo "FAIL: ergon up didn't come up"
  for f in "$ERGON_HOME"/lab-6b/logs/*.log; do echo "== $f"; tail -n 25 "$f"; done
  kill "$up_pid" 2>/dev/null || true; wait "$up_pid" 2>/dev/null || true
  exit 1
fi
"$ergon" status
# Checks every agent's real environment; a check that found no agents is a failure, not a pass.
python3 - "$ERGON_HOME/lab-6b/run" <<'PY'
import glob, json, sys
pids = [json.load(open(f))["pid"] for f in glob.glob(sys.argv[1] + "/agent-*.json")]
if len(pids) != 3:
    sys.exit(f"FAIL: expected 3 agent sidecars, found {len(pids)}")
for pid in pids:
    env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
    if any(e.startswith(b"ANTHROPIC_API_KEY=") for e in env):
        sys.exit(f"FAIL: the model key reached pid {pid}")
    if any(e.startswith(b"ERGON_LIMINAL") for e in env):
        sys.exit(f"FAIL: pid {pid} was given a liminal variable, but ergon starts no liminal")
    if any(e.startswith(b"ERGON_COLLEAGUE_TOKEN=") for e in env):
        sys.exit(f"FAIL: pid {pid} holds a colleague pass its bundle didn't ask for")
print(f"PASS: {len(pids)} agents checked; none holds ANTHROPIC_API_KEY, an unasked colleague pass or a liminal variable")
PY
# Through cabal's router to agent-a over A2A with a cabal-signed token. The lab has no model,
# so the task must fail at the model, which proves the dispatch reached the agent.
"$ergon" cbl dispatch agent-a "hello" > "$work/dispatch.out" 2>&1 || true
cat "$work/dispatch.out"
grep -q "ergon-no-model" "$work/dispatch.out" || { echo "FAIL: dispatch didn't reach agent-a's model step"; tail -n 20 "$ERGON_HOME/lab-6b/logs/agent-a.log"; "$ergon" down; exit 1; }
echo "PASS: cabal dispatched to agent-a, which failed at its (absent) model as it should"
"$ergon" down
wait "$up_pid" || true
# /proc, not pgrep: the CI runner image may not carry procps.
leftovers() {
  python3 -c 'import glob,re
for f in glob.glob("/proc/[0-9]*/cmdline"):
    try: c = open(f,"rb").read().replace(b"\0",b" ").decode(errors="replace")
    except OSError: continue
    if re.search(r"cbl daemon up|daedalus run", c) and "python3 -c" not in c: print(f.split("/")[2], c[:80])'
}
left=$(leftovers)
if [ -n "$left" ]; then echo "FAIL: processes left after down: $left"; exit 1; fi
echo "PASS: ergon up brought lab-6b up and ergon down left nothing behind"

# Recovery: if `ergon up` itself is killed hard, its children outlive it. `ergon down` must
# find them from their sidecars and stop them.
"$ergon" up > "$work/up2.out" 2>&1 &
up_pid=$!
for _ in $(seq 1 120); do grep -q "is up" "$work/up2.out" && break; sleep 1; done
grep -q "is up" "$work/up2.out" || { echo "FAIL: second ergon up didn't come up"; cat "$work/up2.out"; exit 1; }
kill -9 "$up_pid"; wait "$up_pid" 2>/dev/null || true
[ -n "$(leftovers)" ] || { echo "FAIL: expected orphans after kill -9, found none"; exit 1; }
"$ergon" down
left=$(leftovers)
if [ -n "$left" ]; then echo "FAIL: ergon down left orphans of a killed up: $left"; exit 1; fi
echo "PASS: after ergon up was killed, ergon down stopped its orphans from their sidecars"
