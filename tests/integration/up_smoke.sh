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
    if re.search(r"cbl daemon up|daedalus run|ergon.runner", c) and "python3 -c" not in c: print(f.split("/")[2], c[:80])'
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

# An agent that takes dispatches (issue 150), through the real cabal and daedalus: refused without a
# target, nothing to judge, a brief that reaches the model part, and a cancel while it prepares.
set_dir="$work/dispatch"
mkdir -p "$set_dir/tester/scripts"
cp "$here"/src/ergon/sets/lab-6b/agent-a/* "$set_dir/tester/"
cat > "$set_dir/ergon.toml" <<'EOF'
[set]
name = "dispatch"
[[agent]]
name = "tester"
bundle = "tester"
port = 9201
EOF
cat > "$set_dir/tester/dispatch.yaml" <<'EOF'
targets: [repo]
options:
  do: {type: choice, default: judge, choices: [judge, nothing, wait]}
prepare: {run: scripts/prepare, timeout: 120, env: [SMOKE_TOKEN]}
judge: {timeout: 60}
collect: {run: scripts/collect, timeout: 30}
EOF
cat > "$set_dir/tester/scripts/prepare" <<'EOF'
#!/bin/sh
[ "$SMOKE_TOKEN" = for-prepare ] || exit 9
case $(cat "$1") in
  *'"nothing"'*) exit 3 ;;
  *'"wait"'*) echo $$ > "$SMOKE_PID"; exec sleep 271 ;;
esac
echo "judge this" > brief.md
EOF
sed -i "s|\"\$SMOKE_PID\"|'$work/prepare.pid'|" "$set_dir/tester/scripts/prepare"
cat > "$set_dir/tester/scripts/collect" <<'EOF'
#!/bin/sh
exec "$ERGON_PYTHON" -c 'import json, sys
json.dump({"not_checked": []}, open(json.load(open(sys.argv[1]))["out"], "w"))' "$1"
EOF
chmod +x "$set_dir"/tester/scripts/*
SMOKE_TOKEN=for-prepare "$ergon" up "$set_dir/ergon.toml" > "$work/up3.out" 2>&1 &
up_pid=$!
fail() {
  echo "FAIL: $1"
  cat "$work/up3.out"
  for f in "$ERGON_HOME"/dispatch/logs/*.log; do echo "== $f"; tail -n 25 "$f"; done
  "$ergon" down --set dispatch || true
  exit 1
}
for _ in $(seq 1 120); do
  grep -q "is up" "$work/up3.out" && break
  kill -0 "$up_pid" 2>/dev/null || break
  sleep 1
done
grep -q "is up" "$work/up3.out" || fail "the dispatch set didn't come up"
model_pid=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["pid"])' "$ERGON_HOME/dispatch/run/tester.json")
tr '\0' '\n' < "/proc/$model_pid/environ" > "$work/model.env"
grep -q '^ERGON_AGENT=tester' "$work/model.env" || fail "couldn't read the model part's environment"
if grep -qE '^(SMOKE_TOKEN|ERGON_JUDGE_TOKEN)=' "$work/model.env"; then fail "the model part holds a login"; fi

"$ergon" cbl --set dispatch dispatch tester "hello" > "$work/plain.out" 2>&1 || true
grep -q "takes a dispatch, not a message" "$work/plain.out" || { cat "$work/plain.out"; fail "a plain message wasn't refused"; }
send() { "$ergon" dispatch tester --set dispatch --target "repo:acme/$1" --option "do=$1" | cut -d' ' -f1; }
settled() { "$ergon" cbl --set dispatch task "$1" --wait --interval 0.5 --timeout 90 2>&1 || true; }
settled "$(send nothing)" > "$work/nothing.out"
cat "$work/nothing.out"
grep -q "nothing to judge" "$work/nothing.out" || fail "nothing to judge wasn't reported"
settled "$(send judge)" > "$work/judge.out"
cat "$work/judge.out"
grep -q "judge failed" "$work/judge.out" || fail "a judge with no model didn't fail as one"
grep -q "ergon-no-model" "$ERGON_HOME/dispatch/logs/tester-runner.log" || fail "the brief didn't reach the model part"
task=$(send wait)
for _ in $(seq 1 60); do [ -s "$work/prepare.pid" ] && break; sleep 0.5; done
[ -s "$work/prepare.pid" ] || fail "prepare didn't start"
"$ergon" cbl --set dispatch task "$task" --cancel || true
settled "$task" > "$work/wait.out"
cat "$work/wait.out"
grep -q "canceled" "$work/wait.out" || fail "the canceled task didn't end canceled"
if kill -0 "$(cat "$work/prepare.pid")" 2>/dev/null; then fail "canceling left prepare running"; fi
"$ergon" down --set dispatch
wait "$up_pid" || true
left=$(leftovers)
if [ -n "$left" ]; then echo "FAIL: processes left after down: $left"; exit 1; fi
echo "PASS: a dispatch was refused, had nothing to judge, reached the model part and was canceled as it should"
