"""The `ergon` command."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import getpass
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from . import EX_CONFIG, fates, githooks, plans, work, worktrees
from .childenv import child_env
from .config import LOOPBACK, ConfigError, Set, bundle_spec, load, load_brief, runner_name
from .schedule import Scheduler
from .state import Holder, StateDir
from .suite import DISPATCH_TIMEOUT_FILE, Suite, copy_claude_config, tool, uses_ledger
from .supervisor import (
    ChildFailed,
    Supervisor,
    _group_alive,
    process_started_at,
    stop_group,
    tcp_probe,
)

log = logging.getLogger("ergon")


def port_holders(s: Set, state: StateDir) -> list[str]:
    """Ports in the set that something already holds, named by sidecar when ergon started it."""
    known = {h.port: h for h in state.holders() if h.port}
    busy = []
    for child, port in s.ports().items():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((LOOPBACK, port))
                continue
            except OSError:
                pass
        h = known.get(port)
        who = f"ergon's {h.child} (pid {h.pid}, see {state.run}/{h.child}.json)" if h else "another process"
        busy.append(f"{child}: port {port} is held by {who}")
    return busy


def cmd_init(args) -> int:
    from . import init
    try:
        return init.run(args)
    except init.InitError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    except (EOFError, KeyboardInterrupt):
        print("\nergon: init stopped; nothing was written", file=sys.stderr)
        return 130


def cmd_check(args) -> int:
    s = load(resolve_set_file(args.set_file))
    state = StateDir(s.name)
    # A set with [deploy] runs in a cluster, where its ports belong to pods: only `ergon up` and
    # `ergon run` bind them on this machine (preflight), so only a local set is checked for them
    # (issue 53).
    problems = [] if s.deploy else port_holders(s, state)
    for src in s.models.values():
        if src.key_file and not src.key_file.is_file():
            problems.append(f"[models.{src.name}]: key_file {src.key_file} doesn't exist")
    for p in problems:
        print(f"ergon: {p}", file=sys.stderr)
    if problems:
        return EX_CONFIG
    if not s.deploy:
        for w in hooks_unpassed(s):
            print(f"ergon: warning: {w}", file=sys.stderr)
    where = f"namespace {s.deploy.namespace}" if s.deploy else f"ports {s.ports()}"
    print(f"{s.name}: {len(s.agents)} agents, {where}, state {state.root}")
    return 0


#: The engines that run commands, by the key their table has in agent.yaml.
SHELL_ENGINES = {"pi": "pi", "claude-code": "claude_code"}


def hooks_unpassed(s: Set) -> list[str]:
    """Local agents whose engine won't pass on the hooks path `ergon up` sets (ergon issue 61).
    daedalus hands an engine only the variables its engine table lists, so without the three
    GIT_CONFIG_* names the agent's commits skip the repo's commit checks."""
    out = []
    for a in s.agents:
        key = SHELL_ENGINES.get(a.engine)
        if a.fate or key is None:
            continue
        where = f"[[agent]] {a.name}"
        try:
            table = (bundle_spec(a.bundle, where).get("engine") or {}).get(key) or {}
        except (ConfigError, OSError):
            continue  # `ergon up` reports a bundle it can't read
        if not isinstance(table, dict):
            table = {}
        tools = table.get("builtin_tools")
        if isinstance(tools, list) and not any(str(t).lower() == "bash" for t in tools):
            continue  # no shell, so no git and no commits (the primus)
        names = set(table.get("env") or [])
        missing = [n for n in githooks.env(Path()) if n not in names]
        if missing:
            out.append(f"{where}: engine.{key}.env in {a.bundle / 'agent.yaml'} doesn't list "
                       f"{', '.join(missing)}, so its commits skip the repo's commit checks")
    return out


DEFAULT_SET = "lab-6b"


def packaged_set(name: str) -> Path:
    return Path(str(resources.files("ergon") / "sets" / name / "ergon.toml"))


def resolve_set_file(arg: str | None) -> Path:
    if arg is None:
        return packaged_set(DEFAULT_SET)
    p = Path(arg).expanduser()
    if p.exists():
        return p
    if packaged_set(arg).exists():
        return packaged_set(arg)
    raise ConfigError(f"{arg}: neither a set file nor a packaged set")


class Stopping(Exception):
    """Ctrl-C or `ergon down` arrived while the set was still starting."""


def cmd_up(args) -> int:
    s = load(resolve_set_file(args.set_file))
    state = StateDir(s.name)
    state.ensure()
    refused = preflight(s, state)
    if refused is not None:
        return refused
    return run_up(s, state, Supervisor(state), Suite)


def preflight(s: Set, state: StateDir) -> int | None:
    """What `up` and `run` check before starting: an exit code if the set can't start, else None."""
    me = next((h for h in state.holders() if h.child == "ergon"), None)
    if me and is_ergon_up(me):
        print(f"ergon: {s.name} is already up (ergon pid {me.pid}); run `ergon down --set {s.name}` first",
              file=sys.stderr)
        return EX_CONFIG
    busy = port_holders(s, state)
    if busy:
        for b in busy:
            print(f"ergon: {b}", file=sys.stderr)
        return EX_CONFIG
    if s.fates is not None and s.fate_seats():
        try:
            sha = fates.check(state, s.fates, s.fate_seats())
        except fates.FatesError as e:
            print(f"ergon: {e}", file=sys.stderr)
            return EX_CONFIG
        log.info("fates: agents %s (%s)", s.fates.tag, sha[:7])
    return None


def cmd_run(args) -> int:
    from . import run

    if not args.plan and not args.brief:
        print("ergon: run needs --brief <file> or --plan <plan id>", file=sys.stderr)
        return 2
    s = load(resolve_set_file(args.set_file))
    state = StateDir(s.name)
    state.ensure()
    path = Path(args.brief).expanduser() if args.brief else None
    job = None
    if args.plan:
        path, job = plans.run_brief(state, args.plan, path, s), {"mode": "run", "plan": args.plan}
        needs_primus(s, load_brief(path).agent, "work through a plan")
        if not cabal_has_plans():
            return EX_CONFIG
    refused = preflight(s, state)
    if refused is not None:
        return refused
    assert path is not None
    return run.execute(s, state, path, Supervisor(state), run_up, run.make_suite_class(Suite), fresh=args.fresh, job=job)


def needs_primus(s: Set, agent: str, what: str) -> None:
    found = next((a for a in s.agents if a.name == agent), None)
    if found is not None and not uses_ledger(found):  # an agent the set lacks is `execute`'s to refuse
        raise ConfigError(f"{agent} can't {what}: only a primus has the tools for it")


def cabal_has_plans() -> bool:
    """Whether the cabal installed beside ergon has plans; says so if not. Asked before any model runs."""
    if subprocess.run([tool("cbl"), "work", "--help"], capture_output=True, timeout=60).returncode == 0:
        return True
    print(f"ergon: {plans.NEEDS}", file=sys.stderr)
    return False


def cmd_plan_new(args) -> int:
    """Have the primus write a plan for a goal: an `ergon run` that plans and builds nothing (plans.py)."""
    from . import run

    s = load(resolve_set_file(args.set_file))
    state = StateDir(s.name)
    state.ensure()
    path = plans.planning_brief(state, Path(args.brief).expanduser(), s)
    needs_primus(s, load_brief(path).agent, "write a plan")
    if not cabal_has_plans():
        return EX_CONFIG
    refused = preflight(s, state)
    if refused is not None:
        return refused
    code = run.execute(s, state, path, Supervisor(state), run_up, run.make_suite_class(Suite), fresh=args.fresh,
                       job={"mode": "new"})
    if code == 0:
        print(f"ergon: read it with `ergon plan show {args.set_file} <plan id> --full`, then "
              f"`ergon plan approve {args.set_file} <plan id>`. `ergon run {args.set_file} --plan <plan id>` then starts the work")
    return code


class CabalOnly(Suite):
    """The set's cabal and no agent, for a command that only reads or decides."""

    def up(self) -> None:
        self.state.ensure()
        self.start_cabal()
        self.login()


#: What `ergon plan` hands to cabal's `cbl work`, by the same name.
PLAN_VERBS = {
    "list": "the set's plans, newest first",
    "show": "a plan and where each issue stands; --full for every word",
    "approve": "read a plan and let its work start; asks you at the terminal",
    "history": "everything that happened to a plan",
    "abandon": "give up on a plan",
    "resume": "let a paused plan start work again",
    "drop": "decide not to do an issue",
    "unblock": "let a blocked issue be tried again",
}


def cmd_plan(args) -> int:
    """`cbl work <verb>` against the set's cabal. If the set is down, its cabal is started for the command and
    stopped after it, with no agent and no review loop, so no work starts."""
    s = load(resolve_set_file(args.set_file))
    state = StateDir(s.name)
    if not cabal_has_plans():
        return EX_CONFIG

    def cbl(suite: Suite) -> int:
        env = dict(os.environ, **suite.cabal_env())
        # The terminal is the command's own: `approve` shows the plan and reads a typed answer.
        return subprocess.run([tool("cbl"), "work", args.verb, *args.rest], env=env).returncode

    me = next((h for h in state.holders() if h.child == "ergon"), None)
    if me and is_ergon_up(me):
        return cbl(Suite(s, state, Supervisor(state)))  # it starts nothing
    state.ensure()
    refused = preflight(s, state)
    if refused is not None:
        return refused
    print(f"ergon: {s.name} is down; starting its cabal for this command", file=sys.stderr, flush=True)
    with contextlib.redirect_stdout(sys.stderr):  # ergon's own lines; the command writes to the real stdout
        return run_up(dataclasses.replace(s, cabal_review=None), state, Supervisor(state), CabalOnly,
                      lambda suite, _should_stop: cbl(suite))


def cmd_answer(args) -> int:
    """Answer a question the primus asked (ergon issue 116): append it to the run's .answers. It finds the
    run under the set's runs/ directory, newest first; `ergon run` need not be running, and a run that
    resumes finds the answer then."""
    from .asks import append_line, iso, read_asks

    runs = StateDir(args.set).root / "runs"
    text = " ".join(args.text).strip()
    if not text:
        print("ergon: the answer is empty; nothing was recorded", file=sys.stderr)
        return 2
    now = time.time()
    seen = None
    for path in sorted(runs.glob("*.asks"), reverse=True) if runs.is_dir() else []:
        q = read_asks(path).get(args.question_id)
        if q is None:
            continue
        seen = seen or (path, q)
        if not q.is_open:
            continue
        if now >= q.deadline:
            seen = (path, q)  # its deadline passed; `ergon run` will report it as expired
            break
        append_line(path.with_suffix(".answers"),
                    {"id": q.id, "text": text, "at": now, "by": os.environ.get("USER") or "unknown"})
        log.debug("answer to %s appended to %s", q.id, path.with_suffix(".answers"))
        print(f"ergon: answered question {q.id} of run {path.stem}")
        return 0
    if seen is None:
        print(f"ergon: no run of set {args.set} has a question {args.question_id}", file=sys.stderr)
    else:
        path, q = seen
        why = f"is {q.closed}" if q.closed else f"expired at {iso(q.deadline)}"
        print(f"ergon: question {q.id} of run {path.stem} {why}; it takes no answer", file=sys.stderr)
    return 1


def cmd_fates(args) -> int:
    """Fetch the set's pinned agents release and render its Fate agents' bundles."""
    s = load(resolve_set_file(args.set_file), bind_all=args.bind_all)
    if s.fates is None or not s.fate_seats():
        print(f"ergon: {s.name} has no agent with `fate =` or a Fate `archetype =`", file=sys.stderr)
        return EX_CONFIG
    state = StateDir(s.name)
    state.ensure()
    try:
        rec = fates.sync(state, s.fates, s.fate_seats(), bind_all=args.bind_all)
    except fates.FatesError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    print(f"ergon: {s.name}'s Fates ({', '.join(rec['seats'])}) rendered from agents {rec['tag']} ({rec['sha'][:7]})")
    if args.bind_all:
        print("ergon: their a2a listeners bind 0.0.0.0, for seats in their own pods; `ergon up` refuses them")
    else:
        print("ergon: they take effect at the next `ergon up`, `ergon run` or `ergon restart`")
    return 0


def cmd_render(args) -> int:
    """Write the set as Kubernetes manifests (ergon render design, step 3; wright seats, step 4)."""
    from . import k8s, k8s_apply
    s = load(resolve_set_file(args.set_file))
    profile = args.profile or os.environ.get("ERGON_PROFILE") or "all"
    try:
        # Unset api_server with a Fate's runner pod or [serve]: read it from the cluster, as apply will,
        # so the two render the same files (ergon issue 186).
        s = k8s_apply.with_api_server(s, profile, k8s_apply.Kubectl())
    except k8s_apply.ApplyError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return e.code
    if args.cluster_scoped:
        # Only what an administrator makes once for a helper with namespaced rights; to stdout.
        docs = [d for docs in k8s.split(k8s.Render(s, profile).files(), namespaced=False).values() for d in docs]
        sys.stdout.write(k8s.dump(s.path, docs, profile))
        return 0
    if not args.out:
        print("ergon: render needs -o DIR (or --cluster-scoped)", file=sys.stderr)
        return EX_CONFIG
    out = Path(args.out)
    needed = k8s.write(s, profile, out)
    print(f"ergon: rendered {s.name} (profile {profile}) into {out}")
    print("ergon: these Secrets must exist in namespace "
          f"{s.deploy.namespace if s.deploy else s.name} before the pods can start:")
    for name, what in needed.items():
        print(f"  {name}  ({what})")
    return 0


def cmd_serve(args) -> int:
    """`GET /work` and `/mcp` for the sets named (issues 48, 49), until stopped."""
    from . import serve

    sets = [load(resolve_set_file(f), bind_all=args.bind_all) for f in args.set_files]
    from .signin import signin_from

    token = os.environ.get(serve.TOKEN_ENV) or None
    try:
        signin = signin_from()
        host, port = serve.parse_listen(args.listen)
        server = serve.make_server(serve.housed_from(sets), serve.github_from(), host, port, token, signin)
    except (ValueError, OSError) as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    doors = [d for d, on in (("bearer token", token), (f"sign-in through {signin.issuer if signin else ''}", signin)) if on]
    print(f"ergon: serving {', '.join(s.name for s in sets)} on http://{args.listen} "
          f"(GET /work, POST /mcp; {' or '.join(doors) + ' required' if doors else 'no token, loopback only'})",
          flush=True)
    _stop_on_term()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _stop_on_term() -> None:
    """SIGTERM stops the server as Ctrl-C does. The kernel drops a signal sent to PID 1 that has no
    handler set, and Python sets none for SIGTERM, so as a pod's PID 1 each restart waited out the
    grace period, the page down meanwhile."""
    def stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)


def cmd_setup_serve(args) -> int:
    """bento's setup helper (setup.py, setup_serve.py), until stopped."""
    from . import setup, setup_serve

    try:
        settings = setup.settings_from()
        signin = setup_serve.signin_from()
        token = os.environ.get(setup_serve.TOKEN_ENV) or None
        host, port = setup_serve.parse_listen(args.listen)
        server = setup_serve.make_server(setup.Helper(settings), host, port, token, signin)
    except (ValueError, OSError) as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    print(f"ergon: setup helper for set {settings.set_name} on http://{args.listen}{setup_serve.PREFIX} "
          f"({'sign-in through ' + signin.issuer if signin else 'one-time code from this log to approve'})",
          flush=True)
    _stop_on_term()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_apply(args) -> int:
    """Put a set's rendered manifests into a cluster (k8s_apply.py)."""
    from . import k8s_apply
    s = load(resolve_set_file(args.set_file))
    profile = args.profile or os.environ.get("ERGON_PROFILE") or "all"
    try:
        return k8s_apply.apply(s, profile, Path(args.dir), drain=args.drain, force=args.force,
                               timeout=args.timeout, wait=not args.no_wait,
                               namespaced_only=args.namespaced_only)
    except k8s_apply.ApplyError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        # Any drain was ended on the way out (apply's finally); the files applied so far stay.
        print("ergon: interrupted; files applied before this stay applied", file=sys.stderr)
        return 130


def run_up(s: Set, state: StateDir, sup: Supervisor, suite_factory, after_up=None, on_left=None,
           on_stopped=None, on_stop=None) -> int:
    """Bring the set up and supervise it. `after_up(suite, should_stop)` (`ergon run`) replaces
    the long-running watch: it returns the exit code, and the children are stopped after it.
    `on_left(names)` is told which children could not be stopped (`ergon run` puts that in its
    record); the exit is then `EX_STOP_FAILED` unless it was already nonzero. `on_stopped()` is
    called when a stop signal unwound startup, so a caller can tell that from a child that died
    (both leave a nonzero code when the final stop leaves a child). `on_stop()` is called when a
    stop signal arrives, at any point while run_up's handler is installed, so the caller sees a
    stop that landed during drain or child shutdown."""
    state.record(Holder("ergon", os.getpid(), os.getpgid(0), None, sys.argv, time.time()))
    phase = {"starting": True, "stop": False}

    def on_signal(signum, _frame):
        log.info("got %s; stopping %s", signal.Signals(signum).name, s.name)
        phase["stop"] = True
        if on_stop is not None:
            on_stop()
        if phase["starting"]:
            # Startup can take minutes (each readiness wait); unwind it now rather than at watch().
            raise Stopping()

    old = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    code = 0
    try:
        suite = suite_factory(s, state, sup)
        suite.up()
        phase["starting"] = False
        if phase["stop"]:
            raise Stopping()
        print(f"ergon: {s.name} is up. Children: " +
              ", ".join(f"{r.spec.name}:{r.spec.port}" for r in sup.children if r.spec.port), flush=True)
        if after_up is not None:
            # Assigned, not returned: the children are stopped in `finally`, and a stop that fails
            # must still change the exit code.
            code = after_up(suite, lambda: phase["stop"])
        else:
            # cabal can't stream to a registered (federated) agent, so chat needs --no-stream.
            print(f"ergon: talk to an agent with `ergon cbl --set {s.name} chat --no-stream {s.agents[0].name}`; "
                  f"stop with Ctrl-C or `ergon down --set {s.name}`", flush=True)
            if s.schedules:
                sched = Scheduler(s.schedules, suite.cbl, lambda: work.scheduled(state))
                print(f"ergon: keeping {len(s.schedules)} schedule(s) booked in cabal; "
                      f"`ergon cbl --set {s.name} tasks --scheduled` lists them", flush=True)
                sup.watch(lambda: phase["stop"], tick=lambda: sched.tick(datetime.now(UTC)))
            else:
                sup.watch(lambda: phase["stop"])
    except Stopping:
        print(f"ergon: stopping {s.name} during startup", file=sys.stderr, flush=True)
        if on_stopped is not None:
            on_stopped()
    except ChildFailed as e:
        print(e.report(), file=sys.stderr)
        code = EX_CONFIG if e.code == EX_CONFIG else 1
    finally:
        phase["starting"] = False  # a second signal during shutdown must not interrupt stop_all
        left = sup.stop_all()
        state.forget("ergon")
        if left:
            if on_left is not None:
                on_left(left)
            print(f"ergon: still running, couldn't be stopped: {', '.join(left)}; try `ergon down --set {s.name}`",
                  file=sys.stderr)
            code = code or EX_STOP_FAILED
        for sig, handler in old.items():
            signal.signal(sig, handler)
    return code


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


#: How long `_cmdline` waits for a just-exec'd process's command line to appear (issue 132).
CMDLINE_WAIT_S = 0.5


def _cmdline(pid: int, proc_root: Path = Path("/proc")) -> str | None:
    proc = proc_root / str(pid) / "cmdline"
    if proc.exists():
        # Linux fills in a new program's arguments a moment after the exec that Popen waits for, so a
        # process seen at once can read empty (issue 132). A zombie reads empty for good: hence the cap.
        deadline = time.monotonic() + CMDLINE_WAIT_S
        while True:
            try:
                raw = proc.read_bytes()
            except OSError:
                return None
            if raw or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if not raw:
            log.debug("pid %d: empty command line after %.1fs", pid, CMDLINE_WAIT_S)
            return None
        return raw.replace(b"\0", b" ").decode(errors="replace")
    try:
        r = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() or None


SUPERVISOR_VERBS = ("up", "run", "restart", "plan")  # `restart` ends in `up`, in the same process


def is_ergon_up(h: Holder) -> bool:
    """Is the sidecar's pid still the `ergon up`, `ergon run` or `ergon restart` that wrote it? After a kill -9 or a
    reboot the pid can belong to anything, so a live pid alone proves nothing. Unknown counts as no."""
    if not _pid_alive(h.pid):
        return False
    cmd = _cmdline(h.pid)
    if not cmd or not h.argv or h.argv[0] not in cmd:
        return False
    # Each verb starts a supervisor that owns the set's children; the live command line must carry
    # the same verb the sidecar recorded.
    return any(v in h.argv[1:] and f" {v}" in cmd for v in SUPERVISOR_VERBS)


#: sysexits.h EX_TEMPFAIL: `ergon down` refused because work is running, or because cabal
#: couldn't say whether it is; try again later, or stop anyway with --force.
EX_TEMPFAIL = 75
#: Exit 1 when a stop left at least one child running: `ergon down` (and so `ergon restart`, which
#: then doesn't start) found one still running, either after the live `ergon up`/`ergon run`/`ergon restart` it
#: signalled exited, or when stopping the children itself (no live supervisor, or one that
#: didn't stop in 60s); or `ergon up`/`ergon run`/`ergon restart` exited with one
#: still running after the final stop (a nonzero code of its own is kept).
EX_STOP_FAILED = 1


def guard_running_work(state: StateDir, *, drain: bool, timeout: float | None, force: bool) -> int:
    """Before stopping a live set: 0 to go ahead, or the exit code of a refusal (issue 35).

    Running tasks refuse the stop; `--drain` asks cabal to finish them first, and `--force`
    skips the check. An older cabal can't list its tasks, so a plain stop goes ahead as it
    always did, with a warning; a drain can't, so it refuses."""
    if force:
        return 0
    name = state.root.name
    if drain:
        return _drain(state, name, timeout)
    try:
        body = work.running(state)
    except work.Unsupported as e:
        print(f"ergon: warning: {e}, so I can't tell whether {name} is busy; stopping anyway", file=sys.stderr)
        return 0
    except work.Unknown as e:
        print(f"ergon: can't tell whether {name} is busy: {e}. Stop it anyway with --force.", file=sys.stderr)
        return EX_TEMPFAIL
    if body.get("tasks"):
        print(f"ergon: {name} has {len(body['tasks'])} task(s) running; not stopping it:", file=sys.stderr)
        for line in work.describe(body["tasks"]):
            print(f"  {line}", file=sys.stderr)
        print("ergon: let them finish with --drain, or stop now with --force (they fail)", file=sys.stderr)
        return EX_TEMPFAIL
    return 0


def _undrain(state: StateDir, name: str) -> None:
    """End a drain ergon started and is giving up on, so the set takes work again. If that
    fails too, say so: cabal keeps refusing new work until someone ends the drain."""
    try:
        work.cancel_drain(state)
        print("ergon: cabal takes work again", file=sys.stderr)
    except work.Unknown as e:
        print(f"ergon: couldn't end the drain ({e}): cabal may still be refusing new work. End it with "
              f"`ergon cbl --set {name} drain --cancel`, or restart the set.", file=sys.stderr)


def _drain(state: StateDir, name: str, timeout: float | None) -> int:
    """`--drain`: start cabal's drain, wait for running tasks, then 0 to stop. Once the drain
    may have started, every way of giving up (timeout, Ctrl-C, losing cabal) ends it again."""
    print(f"ergon: draining {name}: cabal takes no new work while running tasks finish", flush=True)
    try:
        body = work.start_drain(state, timeout)
    except work.Unsupported as e:
        print(f"ergon: can't drain {name}: {e}. Stop it with --force.", file=sys.stderr)
        return EX_CONFIG
    except work.Unknown as e:
        # No answer doesn't mean no drain: cabal may have taken it and then timed out, reset
        # or failed. Cancelling is a no-op on a cabal that isn't draining, so always cancel.
        print(f"ergon: can't tell whether cabal started the drain ({e}); not stopping {name}", file=sys.stderr)
        _undrain(state, name)
        print("ergon: try --drain again, or stop anyway with --force", file=sys.stderr)
        return EX_TEMPFAIL
    except KeyboardInterrupt:
        print("ergon: interrupted; not stopping", file=sys.stderr)
        _undrain(state, name)
        return 130
    try:
        body = work.wait_idle(state, timeout, body)
    except KeyboardInterrupt:
        print("ergon: interrupted; not stopping", file=sys.stderr)
        _undrain(state, name)
        return 130
    except work.Unknown as e:
        print(f"ergon: lost track of cabal while draining ({e}); not stopping {name}", file=sys.stderr)
        _undrain(state, name)
        return EX_TEMPFAIL
    if body.get("tasks"):
        print(f"ergon: {len(body['tasks'])} task(s) still running after {timeout:.0f}s; not stopping {name}:",
              file=sys.stderr)
        for line in work.describe(body["tasks"]):
            print(f"  {line}", file=sys.stderr)
        _undrain(state, name)
        print("ergon: wait longer, or stop anyway with --force", file=sys.stderr)
        return EX_TEMPFAIL
    return 0


#: A child's start time is read in whole seconds and its record is written just after it started.
START_SLACK_S = 2.0


def child_is_ours(h: Holder) -> bool | None:
    """May `ergon down` signal this child record's group? After a kill -9 or a reboot the recorded pid
    can belong to a stranger that leads its own group (issue 120). True: ours. False: the pid is another
    process now, so the record is stale. None: can't tell, so signal nothing but keep the record for the
    next `down`. A live pid is ours only if it started no later than the record says ours did; the start
    time survives an exec, so a child that re-execs still matches. A dead leader is fine: a pid isn't
    reused while its group is alive, so whatever is left in that group is ours."""
    if not _pid_alive(h.pid):
        log.debug("%s: pid %d is gone; stop_group judges its group", h.child, h.pid)
        return True
    started = process_started_at(h.pid)
    if started is None:
        if not _pid_alive(h.pid):
            log.debug("%s: pid %d exited while its start time was read", h.child, h.pid)
            return True  # it exited between the two looks: the dead-leader case
        log.warning("%s: couldn't read the start time of pid %d; not signalling it, keeping its record", h.child, h.pid)
        return None
    if started > h.started_at + START_SLACK_S:
        log.warning("%s: pid %d started at %.0f, after the record (%.0f): another process now; not signalling it",
                    h.child, h.pid, started, h.started_at)
        return False
    log.debug("%s: pid %d started at %.0f, by the record (%.0f): ours", h.child, h.pid, started, h.started_at)
    return True


def _children_left(state: StateDir) -> list[str]:
    """After the supervisor has exited: the children whose process group is still running. Their
    records stay; the records of children that are gone are dropped."""
    left = []
    for h in state.holders():
        if h.child == "ergon":
            continue
        if _group_alive(h.pgid, h.pid) and child_is_ours(h) is not False:
            left.append(h.child)  # ours, or can't tell: either way not shown gone, so the record stays
        else:
            state.forget(h.child)
    return left


def cmd_down(args) -> int:
    state = StateDir(args.set)
    holders = state.holders()
    me = next((h for h in holders if h.child == "ergon"), None)
    if me and not is_ergon_up(me):
        me = None  # stale: never signal a pid we can't show is still our `ergon up`, `ergon run` or `ergon restart`
    # With no supervisor (a killed `up`, `run` or `restart`), the set's cabal and agents can still be working: ask
    # that cabal too (issue 14). One that is gone, or can't be shown to be ours, has nothing to ask.
    if me or any(h.child == "cabal" and _group_alive(h.pgid, h.pid) and child_is_ours(h) for h in holders):
        refused = guard_running_work(state, drain=getattr(args, "drain", False),
                                     timeout=getattr(args, "timeout", None), force=getattr(args, "force", False))
        if refused:
            return refused
    if me:
        os.kill(me.pid, signal.SIGTERM)
        deadline = time.monotonic() + 60
        while _pid_alive(me.pid) and time.monotonic() < deadline:
            time.sleep(0.2)
        if not _pid_alive(me.pid):
            # The supervisor stops its children as it exits and keeps the record of any it couldn't
            # stop (issue 60), so its exit proves nothing about them: look at what is left.
            left = _children_left(state)
            if left:
                print(f"ergon: {args.set}'s supervisor exited but still running, couldn't be stopped: "
                      f"{', '.join(left)}; try `ergon down --set {args.set}` again", file=sys.stderr)
                return EX_STOP_FAILED
            state.forget("ergon")  # normally gone already; a supervisor killed mid-exit leaves it
            print(f"ergon: {args.set} stopped")
            return 0
        print(f"ergon: ergon pid {me.pid} didn't stop in 60s; stopping its children directly", file=sys.stderr)
    # No live ergon, or one that didn't stop in 60s: stop the children directly (those a killed `up`, `run` or `restart` left behind).
    failed = 0
    for h in sorted((h for h in holders if h.child != "ergon"), key=lambda h: h.started_at, reverse=True):
        ours = child_is_ours(h)
        if ours is False:
            state.forget(h.child)
            print(f"ergon: the record of {h.child} is stale (pid {h.pid} is not the process ergon started); "
                  "forgot it without signalling", file=sys.stderr)
            continue
        if ours is None:
            print(f"ergon: couldn't tell whether pid {h.pid} is still {h.child}; not signalling it, record kept",
                  file=sys.stderr)
            failed += 1
            continue
        try:
            gone = stop_group(h.pid, h.pgid)
            err = "a signal was refused and it is still running"
        except Exception as e:  # noqa: BLE001 -- one child's failure mustn't leave the others running (issue 60)
            gone, err = False, str(e)
        if not gone:
            print(f"ergon: couldn't stop {h.child} (pid {h.pid}): {err}", file=sys.stderr)
            failed += 1
            continue  # its record stays, so the next `down` tries again
        state.forget(h.child)
        print(f"ergon: stopped {h.child} (pid {h.pid})")
    if failed:
        return EX_STOP_FAILED
    state.forget("ergon")
    return 0


def cmd_status(args) -> int:
    state = StateDir(args.set)
    holders = state.holders()
    if not holders:
        print(f"{args.set}: not running")
        return 3
    # What each agent is doing, from cabal (issue 35). Unknown doesn't change the exit code,
    # which says whether the processes are up.
    try:
        body: dict | None = work.running(state)
        busy, why = work.busy_by_agent(body), ""
    except work.Unknown as e:
        body, busy, why = None, {}, str(e)
    worst = 0
    for h in sorted(holders, key=lambda h: h.started_at):
        alive = _pid_alive(h.pid)
        port = "" if h.port is None else (f" port {h.port} " + ("answers" if tcp_probe(h.port)() else "SILENT"))
        doing = ""
        if body is not None and work.is_agent(h.child):
            ids = busy.get(h.child)
            doing = f"  busy: {', '.join(ids)}" if ids else "  idle"
        print(f"{h.child:<12} pid {h.pid:<7} {'running' if alive else 'GONE'}{port}{doing}")
        if not alive or (h.port and not tcp_probe(h.port)()):
            worst = 1
    rec = fates.read_record(state)
    if rec:
        print(f"fates: agents {rec.get('tag')} ({str(rec.get('sha'))[:7]}): {', '.join(rec.get('seats') or [])}")
    if body is None:
        print(f"work: unknown ({why})")
    else:
        n = len(body.get("tasks", []))
        print(f"work: {n} task{'s' if n != 1 else ''} running" + ("; cabal is draining" if body.get("draining") else ""))
    return worst


def cmd_restart(args) -> int:
    """`ergon down` then `ergon up`, so picking up a new version is one command (issue 35).
    Refuses, like down, while tasks run, unless --drain or --force."""
    s = load(resolve_set_file(args.set_file))
    try:
        code = cmd_down(argparse.Namespace(set=s.name, drain=args.drain, timeout=args.timeout, force=args.force))
    except Exception as e:  # noqa: BLE001 -- see below
        print(f"ergon: the down half of the restart failed: {e}", file=sys.stderr)
        code = EX_STOP_FAILED
    # Any non-zero code stops here: a refusal stopped nothing, and a failed stop left a child
    # running, so `up` would start over a live process (issue 60).
    if code:
        return code
    return cmd_up(args)


def cmd_login(args) -> int:
    """Log the set's Claude Code config dir in. Once per set; again when the login expires."""
    s = load(resolve_set_file(args.set_file))
    if not s.has_claude_code:
        print(f"ergon: {s.name} has no claude-code agent, so it has no login to make", file=sys.stderr)
        return EX_CONFIG
    state = StateDir(s.name)
    state.ensure()
    cfg = copy_claude_config(s, state)
    print(f"ergon: logging in {cfg}", flush=True)
    # Logged in with the environment the agent will have (childenv), not the operator's.
    os.execvpe(tool("claude"), ["claude", "auth", "login"], child_env((), {"CLAUDE_CONFIG_DIR": str(cfg)}))
    return 0


def cmd_logs(args) -> int:
    path = StateDir(args.set).log_path(args.child)
    if not path.exists():
        print(f"ergon: no log at {path}", file=sys.stderr)
        return 1
    if args.follow:
        os.execvp("tail", ["tail", "-n", "50", "-f", str(path)])
    print(path)
    return 0


def cmd_cbl(args) -> int:
    return exec_cbl(args.set, args.cbl_args)


def exec_cbl(set_name: str, cbl_args: list[str]) -> int:
    """Become cabal's CLI, talking to this set's cabal."""
    state = StateDir(set_name)
    s_file = state.cabal_home / "identity.toml"
    if not s_file.exists():
        print(f"ergon: {set_name} has never been up; no cabal to talk to", file=sys.stderr)
        return EX_CONFIG
    port = next((line.split("=")[1].strip() for line in s_file.read_text().splitlines()
                 if line.startswith("port")), "7400")
    env = dict(os.environ, CABAL_HOME=str(state.cabal_home), CABAL_URL=f"http://{LOOPBACK}:{port}")
    # The set's dispatch timeout, recorded at `ergon up` or `ergon run`; one the operator exported wins.
    timeout = state.cabal_home / DISPATCH_TIMEOUT_FILE
    if timeout.exists() and "CABAL_DISPATCH_TIMEOUT_S" not in os.environ:
        env["CABAL_DISPATCH_TIMEOUT_S"] = timeout.read_text().strip()
    os.execvpe(tool("cbl"), ["cbl", *cbl_args], env)
    return 0


def cmd_worktree_new(args) -> int:
    try:
        r = worktrees.new(StateDir(args.set), Path(args.repo).expanduser(), args.branch, args.key, args.base)
    except worktrees.WorktreeError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return 1
    print(r.path)
    return 0


def cmd_worktree_bind(args) -> int:
    try:
        r = worktrees.Receipts(StateDir(args.set)).bind(args.key, args.task_id)
    except worktrees.WorktreeError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return 1
    print(f"ergon: {r.key} ({r.path}) is task {r.task_id}'s worktree")
    return 0


def cmd_worktree_list(args) -> int:
    for r in worktrees.Receipts(StateDir(args.set)).all():
        print(r.line())
    return 0


def cmd_carry(args) -> int:
    """Is the work in receipted worktrees carried? 0 all carried, 1 something uncarried, 3 unknown only."""
    state = StateDir(args.set)
    store = worktrees.Receipts(state)
    if args.all:
        receipts, what = store.all(), f"set {args.set}"
    elif args.key:
        receipts, what = [r for r in [store.by_key(args.key)] if r], f"key {args.key}"
    else:
        receipts, what = store.by_task(args.task_id), f"task {args.task_id}"
    if not receipts:
        print(f"ergon: no receipted worktree for {what}", file=sys.stderr)
        # Nothing to check across a whole set is clean; a named task or key we can't find is not.
        return 0 if args.all else 3
    code, lines = worktrees.carry(state, receipts)
    for line in lines:
        print(line)
    return code


def cmd_reap(args) -> int:
    """Remove receipted worktrees whose PR merged. A dry run unless --apply. 0, or 3 if any was skipped."""
    state = StateDir(args.set)
    code, lines = worktrees.reap(state, apply=args.apply)
    for line in lines:
        print(line)
    if not lines:
        print(f"ergon: {args.set} has no receipted worktree to reap", file=sys.stderr)
    elif not args.apply:
        print("ergon: dry run, no worktree, branch or receipt was changed (an older worktrees.db only gains its "
              "new columns); --apply removes the ones marked remove or finish-remove", file=sys.stderr)
    return code


def cmd_nemesis(args: argparse.Namespace) -> int:
    """Nemesis's scans and findings (nemesis.py). `scan` exits 0 when everything was scanned and 3
    when something wasn't, whatever it found: a finding is not a failure of the scan."""
    from . import nemesis
    store = nemesis.Store(StateDir(args.set).nemesis)
    try:
        if args.nemesis_cmd == "scan":
            cfg = nemesis.load_config(store.home / "nemesis.toml")
            if missing := nemesis.missing_tools(cfg):
                raise nemesis.NemesisError(f"not installed: {', '.join(missing)}")
            new, problems = nemesis.scan(store, cfg, refresh=not args.no_fetch, full=args.full)
            for line in problems:
                print(f"ergon: {line}", file=sys.stderr)
            print(f"{len(store.repos())} repositories, {new} new findings, {len(problems)} problems")
            return 3 if problems else 0
        if args.nemesis_cmd == "decide":
            n = store.decide(args.group, args.verdict, args.reason, f"person:{getpass.getuser()}")
            print(f"{n} findings in {args.group}: {args.verdict}")
            return 0
        if args.nemesis_cmd == "summary":
            print(json.dumps(store.summary(), indent=2))
            return 0
        rows = store.groups(verdicts=args.verdict or ["real", "unsure", "new"], repo=args.repo or "")
        if not args.verdict:
            rows = [r for r in rows if r["verdict"] != "new" or nemesis.due_again(r)]
        if args.json:
            print(json.dumps(rows, indent=2))
        for r in rows if not args.json else ():
            print(f"{r['grp']}  {r['verdict']:<11} {r['severity']:<8} {r['route']:<7} {r['repo']} {r['path']}:{r['line']} "
                  f"{r['rule']} x{r['findings']}" + (" (not rechecked)" if r["unchecked"] else "")
                  + (f"\n    {r['reason']}" if r["reason"] else ""))
        return 0
    except nemesis.NemesisError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return 1


def dispatch_words(spec, args: argparse.Namespace) -> list[str]:
    """The `cbl` arguments that send a dispatch, checked as the runner will check it."""
    from . import dispatch
    record = dispatch.from_record(spec, dispatch.from_words(spec, args.target, args.option).record()).record()
    return ["dispatch", "--detach", "--metadata", json.dumps({dispatch.METADATA_KEY: record}),
            "--", args.agent, f"dispatch: {record['target']}"]


def send_rendered(args: argparse.Namespace) -> int:
    """Send a dispatch to a set in the cluster, from the machine that renders it (ERGON_KUBECTL)."""
    from . import dispatch, k8s_apply
    s = load(resolve_set_file(args.rendered))
    try:
        bundle = next((a.bundle for a in s.agents if a.name == args.agent), None)
        if s.deploy is None or bundle is None:
            raise dispatch.Refused(f"{s.path} has no [deploy] table" if s.deploy is None else
                                   f"{s.path} has no agent named {args.agent!r}")
        words = dispatch_words(dispatch.load(Path(bundle), args.agent), args)
    except dispatch.Refused as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    r = k8s_apply.cbl_of(k8s_apply.Kubectl(), s, *words)
    sys.stdout.write(r.stdout.decode(errors="replace"))
    sys.stderr.write(r.stderr.decode(errors="replace"))
    return r.returncode


def send_dispatch(args: argparse.Namespace) -> int:
    from . import dispatch
    set_name = args.set or os.environ.get("ERGON_SET", DEFAULT_SET)
    # The runner's own command line names the agent's folder, whatever the set file calls the agent.
    runner = next((h for h in StateDir(set_name).holders() if h.child == runner_name(args.agent)), None)
    try:
        if runner is None:
            raise dispatch.Refused(f"no agent {args.agent!r} that takes dispatches is running in {set_name}; "
                                   "start the set with `ergon up`, or give --prepare-only")
        words = dispatch_words(dispatch.load(Path(runner.argv[-1]), args.agent), args)
    except dispatch.Refused as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    return exec_cbl(set_name, words)


def cmd_dispatch(args: argparse.Namespace) -> int:
    """`ergon dispatch` (dispatch.py): send an agent of a running set a target and options, through
    cabal, which prints the task's id. With `--prepare-only`, only run the agent's prepare script here:
    one JSON line and exit 0 when prepared (the workspace is the caller's to remove) or 3 when there is
    nothing to judge; 1 when prepare failed. 78: refused, either way."""
    from . import dispatch
    if args.rendered and args.prepare_only:
        print("ergon: --prepare-only runs here, so it can't go with --rendered", file=sys.stderr)
        return EX_CONFIG
    if args.rendered:
        return send_rendered(args)
    if not args.prepare_only:
        return send_dispatch(args)
    if args.set:
        os.environ["ERGON_SET"] = args.set  # for a script that asks which set it works for
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so the script is stopped and the workspace removed
    try:
        # A name is an agent ergon ships; anything with a slash is a folder.
        folders = [Path(args.agent)] if "/" in args.agent else [
            root / args.agent for root in (fates.archetype_dir(""), fates.archetype_dir("fates"))
            if (root / args.agent / "agent.yaml").is_file()]
        if not folders:
            raise dispatch.Refused(f"ergon ships no agent named {args.agent!r}; give a folder as ./{args.agent}")
        spec = dispatch.load(folders[0])
        req = dispatch.from_words(spec, args.target, args.option)
    except dispatch.Refused as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG
    workspace, brief = dispatch.make_workspace(), None
    try:
        brief = dispatch.prepare(spec, req, workspace)
    except dispatch.StepFailed as e:
        print(f"ergon: {e}", file=sys.stderr)
        return 1
    finally:
        if brief is None:
            dispatch.remove_workspace(workspace)
    if brief is None:
        print(json.dumps({"nothing_to_judge": True, "record": req.record()}))
        return dispatch.NOTHING_TO_JUDGE
    print(json.dumps({"workspace": str(workspace), "brief": str(workspace / "brief.md"), "record": req.record()}))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ergon", description="Run the tenish suite as supervised processes.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    it = sub.add_parser("init", help="write a set file and a starter brief for a git repository")
    it.add_argument("repo", nargs="?", help="the repository's checkout (not with --bento)")
    it.add_argument("--bento", metavar="IMAGE",
                    help="instead, the three Fates in a bento's k3s, running this ergon image (a tagged release)")
    it.add_argument("--reviewer", metavar="LOGIN", help="with --bento: the GitHub login Prudence posts as")
    it.add_argument("--name", help="the set's name (default: from the repo's directory name)")
    it.add_argument("--dir", help="where to write ergon.toml and brief.md (default: ~/.config/ergon/<name>)")
    it.add_argument("--check", help="the build and test command (default: detected, or asked)")
    it.add_argument("--watch", action="append", metavar="OWNER/NAME",
                    help="a GitHub repo the Fates review; repeat for more (default: the repo's origin)")
    it.add_argument("--post", action=argparse.BooleanOptionalAction, default=None,
                    help="post Prudence's reviews on GitHub (default: no; with --bento, yes)")
    it.add_argument("--merge", action=argparse.BooleanOptionalAction, default=None,
                    help="merge when Prudence approves and every check passes (default: no)")
    it.add_argument("-y", "--yes", action="store_true", help="ask nothing; take the defaults")
    it.set_defaults(func=cmd_init)
    c = sub.add_parser("check", help="validate a set file, and check its ports are free unless it has [deploy]")
    c.add_argument("set_file")
    c.set_defaults(func=cmd_check)
    u = sub.add_parser("up", help=f"start a set and supervise it (default: the packaged {DEFAULT_SET})")
    u.add_argument("set_file", nargs="?", help="a set file, or the name of a packaged set")
    u.set_defaults(func=cmd_up)
    ru = sub.add_parser("run", help="start a set from a brief, and stop it when the work is done")
    ru.add_argument("set_file", help="a set file, or the name of a packaged set")
    ru.add_argument("--brief", help="the brief: a TOML header (agent, budget, [done]) and the task")
    ru.add_argument("--plan", metavar="ID", help="work through this approved plan instead; the header comes from the brief the "
                    "plan was made from, or from --brief")
    ru.add_argument("--fresh", action="store_true",
                    help="dispatch anew even though an earlier run of this brief has no outcome "
                         "(the run record notes the operator override)")
    ru.set_defaults(func=cmd_run)
    pl = sub.add_parser("plan", help="plans that outlive one run: have one written, read it, approve it")
    plsub = pl.add_subparsers(dest="plan_cmd", required=True)
    pn = plsub.add_parser("new", help="have the primus write a plan for a goal; it starts no work")
    pn.add_argument("set_file", help="a set file, or the name of a packaged set")
    pn.add_argument("--brief", required=True, help="the goal, as a brief: a TOML header (agent, budget, [done]) and the text")
    pn.add_argument("--fresh", action="store_true", help="start over even though an earlier run for this goal has no outcome")
    pn.set_defaults(func=cmd_plan_new)
    for verb, what in PLAN_VERBS.items():
        pv = plsub.add_parser(verb, help=what)
        pv.add_argument("set_file", help="a set file, or the name of a packaged set")
        pv.add_argument("rest", nargs=argparse.REMAINDER, help=f"what `cbl work {verb}` takes")
        pv.set_defaults(func=cmd_plan, verb=verb)
    an = sub.add_parser("answer", help="answer a question the primus asked (it is woken by the answer)")
    an.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    an.add_argument("question_id", help="the question's id, such as q-1a2b3c4d")
    an.add_argument("text", nargs="+", help="the answer")
    an.set_defaults(func=cmd_answer)
    fa = sub.add_parser("fates", help="fetch the set's pinned agents release and render its Fates' bundles")
    fa.add_argument("set_file", help="a set file, or the name of a packaged set")
    fa.add_argument("--bind-all", action="store_true",
                    help="bind each Fate's a2a listener to 0.0.0.0, for seats in their own pods (ergon render)")
    fa.set_defaults(func=cmd_fates)
    rn = sub.add_parser("render", help="write the set as Kubernetes manifests for a standalone k3s")
    rn.add_argument("set_file", help="a set file, or the name of a packaged set")
    rn.add_argument("-o", "--out", help="the directory to write the manifests into")
    rn.add_argument("--cluster-scoped", action="store_true",
                    help="print only the Namespaces and admission policy, for an administrator to apply "
                         "once before `ergon apply --namespaced-only`")
    rn.add_argument("--profile", choices=("fates", "wrights", "all"),
                    help="which seats to render (default: $ERGON_PROFILE, else all)")
    rn.set_defaults(func=cmd_render)
    ap = sub.add_parser("apply", help="put a set's rendered manifests into a cluster (ERGON_KUBECTL, default kubectl)")
    ap.add_argument("set_file", help="the set file the manifests were rendered from")
    ap.add_argument("dir", help="the directory `ergon render` wrote")
    ap.add_argument("--profile", choices=("fates", "wrights", "all"),
                    help="the profile it was rendered with (default: $ERGON_PROFILE, else all)")
    busy = ap.add_mutually_exclusive_group()
    busy.add_argument("--drain", action="store_true",
                      help="if cabal has tasks running, stop it taking new work and wait for them first")
    busy.add_argument("--force", action="store_true", help="apply even while tasks run (they fail)")
    ap.add_argument("--timeout", type=float, default=1800, help="seconds --drain waits (default 1800)")
    ap.add_argument("--no-wait", action="store_true", help="don't wait for the register Job or the restarted pods")
    ap.add_argument("--namespaced-only", action="store_true",
                    help="leave out the Namespaces and admission policy (made from `ergon render "
                         "--cluster-scoped`), for an applier with rights in the set's namespaces only")
    ap.set_defaults(func=cmd_apply)
    sv = sub.add_parser("serve", help="serve GET /work and the MCP tools at /mcp (reads, request_review, cancel, start_work, answer, setup_status) for these sets")
    sv.add_argument("set_files", nargs="+", metavar="set_file", help="a set file, or the name of a packaged set")
    sv.add_argument("--listen", default="127.0.0.1:8090",
                    help="HOST:PORT (default 127.0.0.1:8090); off loopback it needs ERGON_SERVE_TOKEN or "
                         "a sign-in (ERGON_SERVE_OIDC_ISSUER)")
    sv.add_argument("--bind-all", action="store_true",
                    help="accept seats that bind 0.0.0.0, as a rendered set's do (ergon render passes it)")
    sv.set_defaults(func=cmd_serve)
    su = sub.add_parser("setup", help="bento's setup helper: install and change ergon by asking (setup serve)")
    susub = su.add_subparsers(dest="setup_cmd", required=True)
    ss = susub.add_parser("serve", help="serve the setup page and its MCP tools under /work/setup "
                                        "(settings from ERGON_SETUP_*; docs/setup-helper.md)")
    ss.add_argument("--listen", default="127.0.0.1:8090",
                    help="HOST:PORT (default 127.0.0.1:8090); off loopback it needs ERGON_SETUP_TOKEN or "
                         "a sign-in (ERGON_SETUP_OIDC_ISSUER)")
    ss.set_defaults(func=cmd_setup_serve)
    lo = sub.add_parser("login", help="log in the Claude Code config dir of a set with claude-code agents")
    lo.add_argument("set_file", help="a set file, or the name of a packaged set")
    lo.set_defaults(func=cmd_login)
    st = sub.add_parser("status", help="show each child, whether its port answers, and whether each agent is busy")
    st.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    st.set_defaults(func=cmd_status)

    def stop_options(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--drain", action="store_true",
                       help="have cabal take no new work and wait for running tasks to finish first")
        g.add_argument("--force", action="store_true", help="stop even if tasks are running (they fail)")
        sp.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                        help="with --drain: give up after this long and leave the set running (default: no limit)")

    d = sub.add_parser("down", help="stop a running set; refuses while tasks are running")
    d.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    stop_options(d)
    d.set_defaults(func=cmd_down)
    r = sub.add_parser("restart", help="down, then up again; refuses while tasks are running")
    r.add_argument("set_file", nargs="?", help="a set file, or the name of a packaged set")
    stop_options(r)
    r.set_defaults(func=cmd_restart)
    lg = sub.add_parser("logs", help="print a child's log path, or follow it")
    lg.add_argument("child")
    lg.add_argument("-f", "--follow", action="store_true")
    lg.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    lg.set_defaults(func=cmd_logs)
    cb = sub.add_parser("cbl", help="run cabal's cbl against a set, e.g. `ergon cbl chat --no-stream agent-a`")
    cb.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    cb.add_argument("cbl_args", nargs=argparse.REMAINDER)
    cb.set_defaults(func=cmd_cbl)
    wt = sub.add_parser("worktree", help="make, bind and list the worktrees ergon keeps receipts for")
    wsub = wt.add_subparsers(dest="worktree_cmd", required=True)
    wn = wsub.add_parser("new", help="fetch, make a worktree at <repo-parent>/<repo-name>-wt-<key>, and receipt it")
    wn.add_argument("--set", required=True)
    wn.add_argument("--repo", required=True, help="the repo's checkout")
    wn.add_argument("--branch", required=True, help="the new branch")
    wn.add_argument("--base", default="origin/main", help="what to branch from (default origin/main)")
    wn.add_argument("--key", required=True, help="names the worktree; unique in the set")
    wn.set_defaults(func=cmd_worktree_new)
    wb = wsub.add_parser("bind", help="record which task a receipted worktree is for")
    wb.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    wb.add_argument("key")
    wb.add_argument("task_id")
    wb.set_defaults(func=cmd_worktree_bind)
    wl = wsub.add_parser("list", help="the set's worktree receipts, one line each")
    wl.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    wl.set_defaults(func=cmd_worktree_list)
    ca = sub.add_parser("carry", help="is receipted worktrees' work on the server or in a PR? exit 0, 1 or 3")
    ca.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    cg = ca.add_mutually_exclusive_group(required=True)
    cg.add_argument("task_id", nargs="?", help="check the worktrees bound to this task")
    cg.add_argument("--key", help="check one receipted worktree")
    cg.add_argument("--all", action="store_true", help="check every receipted worktree in the set")
    ca.set_defaults(func=cmd_carry)
    rp = sub.add_parser("reap", help="remove receipted worktrees whose PR merged, saving any tip that "
                                     "differs from the PR head first (a dry run unless --apply)")
    rp.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    rp.add_argument("--apply", action="store_true", help="remove them; without it, only say what would happen")
    rp.set_defaults(func=cmd_reap)
    di = sub.add_parser("dispatch", help="start any agent the same way: an agent, a target and options")
    di.add_argument("agent", help="an agent of the running set; with --prepare-only, one ergon ships or a folder "
                                  "(with a slash in it) that has a dispatch.yaml")
    where = di.add_mutually_exclusive_group()
    where.add_argument("--set", help="the set (default: $ERGON_SET, else the packaged set)")
    where.add_argument("--rendered", metavar="SET_FILE",
                       help="send it to this set in the cluster, where `ergon apply` put it (ERGON_KUBECTL)")
    di.add_argument("--target", required=True, metavar="KIND:WHAT",
                    help="pr:owner/repo#1, commit:owner/repo@sha, repo:owner/repo, set:name or path:/dir")
    di.add_argument("--option", action="append", default=[], metavar="NAME=VALUE", help="repeat for more")
    di.add_argument("--prepare-only", action="store_true",
                    help="run the prepare script, start no agent, and print where the workspace and brief are")
    di.set_defaults(func=cmd_dispatch)
    ne = sub.add_parser("nemesis", help="scan whole repositories for security problems, and keep the verdicts")
    ne.add_argument("--set", default=os.environ.get("ERGON_SET", DEFAULT_SET))
    nsub = ne.add_subparsers(dest="nemesis_cmd", required=True)
    ns = nsub.add_parser("scan", help="refresh the repositories in <set>/nemesis/nemesis.toml and scan them; "
                                      "exit 3 if any part couldn't be scanned")
    ns.add_argument("--no-fetch", action="store_true", help="scan the copies already here")
    ns.add_argument("--full", action="store_true", help="read all history again, even where nothing changed")
    nl = nsub.add_parser("list", help="findings, one line per rule and file (default: real, unsure, problems "
                                      "Nemesis reported that are due another look, and fixed ones that came back)")
    nl.add_argument("--verdict", action="append", choices=("new", "real", "fixture", "false_alarm", "unsure", "accepted", "fixed"))
    nl.add_argument("--repo", metavar="OWNER/NAME")
    nl.add_argument("--json", action="store_true")
    nd = nsub.add_parser("decide", help="settle a group yourself; Nemesis can't change it afterwards")
    nd.add_argument("group")
    nd.add_argument("verdict", choices=("real", "fixture", "false_alarm", "unsure", "fixed", "accepted"))
    nd.add_argument("reason")
    nsub.add_parser("summary", help="how many findings by verdict, and for each scanner the oldest of its repositories' last runs")
    ne.set_defaults(func=cmd_nemesis)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"ergon: {e}", file=sys.stderr)
        return EX_CONFIG


if __name__ == "__main__":
    sys.exit(main())
