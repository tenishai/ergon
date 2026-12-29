import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from ergon.cli import cmd_down, is_ergon_up, run_up
from ergon.state import Holder, StateDir
from ergon.supervisor import ChildSpec, Supervisor


def test_a_stop_signal_during_startup_unwinds_at_once_and_stops_children(tmp_path):
    st = StateDir("t", root=tmp_path)
    st.ensure()
    sup = Supervisor(st)
    started = {}

    class SlowSuite:
        """Starts one child, then waits as a long readiness poll would."""

        def __init__(self, *_):
            pass

        def up(self):
            run = sup.start(ChildSpec("cabal", [sys.executable, "-c", "import time; time.sleep(60)"],
                                      dict(os.environ)))
            started["pid"] = run.proc.pid
            for _ in range(600):
                time.sleep(0.1)

    s = SimpleNamespace(name="t", agents=[SimpleNamespace(name="agent-a")])
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    assert run_up(s, st, sup, SlowSuite) == 0
    assert time.monotonic() - t < 5, "startup ran on after the stop signal"
    try:
        os.kill(started["pid"], 0)
        alive = os.waitpid(started["pid"], os.WNOHANG) == (0, 0)
    except (ProcessLookupError, ChildProcessError):
        alive = False
    assert not alive
    assert st.holders() == []
    # run_up puts back the handlers it found, so a caller isn't left with run_up's handler.
    assert {sig: signal.getsignal(sig) for sig in before} == before


def _sleeper(script_dir, name):
    path = script_dir / name
    path.write_text("import time\ntime.sleep(60)\n")
    return subprocess.Popen([sys.executable, str(path), "up"])


def test_down_never_signals_a_pid_that_is_no_longer_ergon(tmp_path):
    st = StateDir("t", root=tmp_path / "home")
    st.ensure()
    stranger = _sleeper(tmp_path, "unrelated.py")
    try:
        # A sidecar left by a killed `ergon up`, `ergon run` or `ergon restart` whose pid now belongs to something else.
        st.record(Holder("ergon", stranger.pid, stranger.pid, None, ["/gone/bin/ergon", "up"], 1.0))
        assert not is_ergon_up(st.holders()[0])
        os.environ["ERGON_HOME"] = str(tmp_path / "home")
        assert cmd_down(SimpleNamespace(set="t")) == 0
        time.sleep(0.3)
        assert stranger.poll() is None, "ergon down killed an unrelated process"
    finally:
        os.environ.pop("ERGON_HOME", None)
        stranger.kill()
        stranger.wait()


def test_a_live_ergon_up_is_recognised(tmp_path):
    ergon = _sleeper(tmp_path, "ergon")
    try:
        h = Holder("ergon", ergon.pid, ergon.pid, None, [str(tmp_path / "ergon"), "up"], 1.0)
        assert is_ergon_up(h)
    finally:
        ergon.kill()
        ergon.wait()


def _sleeper_with(script_dir, name, verb):
    path = script_dir / name
    path.write_text("import time\ntime.sleep(60)\n")
    return subprocess.Popen([sys.executable, str(path), verb, "--brief", "f"])


def _live(tmp_path, verb):
    st = StateDir("t", root=tmp_path / "home")
    st.ensure()
    ergon = _sleeper_with(tmp_path, "ergon", verb)
    st.record(Holder("ergon", ergon.pid, ergon.pid, None, [str(tmp_path / "ergon"), verb, "--brief", "f"], 1.0))
    return st, ergon


def test_a_live_ergon_run_is_recognised(tmp_path):
    st, ergon = _live(tmp_path, "run")
    try:
        assert is_ergon_up(st.holders()[0])
        # a recorded `up` doesn't match a process that is running `run`
        h = st.holders()[0]
        assert not is_ergon_up(Holder(h.child, h.pid, h.pgid, None, [str(tmp_path / "ergon"), "up"], 1.0))
    finally:
        ergon.kill()
        ergon.wait()


def test_a_live_ergon_restart_is_recognised(tmp_path):
    st, ergon = _live(tmp_path, "restart")
    try:
        assert is_ergon_up(st.holders()[0])
    finally:
        ergon.kill()
        ergon.wait()


def test_a_recorded_run_does_not_match_a_live_up(tmp_path):
    st, ergon = _live(tmp_path, "up")
    try:
        assert is_ergon_up(st.holders()[0])
        h = st.holders()[0]
        assert not is_ergon_up(Holder(h.child, h.pid, h.pgid, None, [str(tmp_path / "ergon"), "run", "--brief", "f"], 1.0))
    finally:
        ergon.kill()
        ergon.wait()


def test_up_and_run_are_refused_while_a_run_is_live(tmp_path, monkeypatch, capsys):
    from ergon import cli

    st, ergon = _live(tmp_path, "run")
    try:
        s = SimpleNamespace(name="t", fates=None)
        monkeypatch.setattr(cli, "load", lambda _p: s)
        monkeypatch.setattr(cli, "resolve_set_file", lambda _p: None)
        monkeypatch.setattr(cli, "StateDir", lambda _n: st)
        assert cli.cmd_up(SimpleNamespace(set_file=None)) == cli.EX_CONFIG
        assert cli.cmd_run(SimpleNamespace(set_file=None, brief="f", plan=None)) == cli.EX_CONFIG
        err = capsys.readouterr().err
        assert err.count(f"t is already up (ergon pid {ergon.pid})") == 2
    finally:
        ergon.kill()
        ergon.wait()


def test_down_on_a_live_run_honours_the_guard_then_signals_it(tmp_path, monkeypatch):
    from ergon import cli

    st, ergon = _live(tmp_path, "run")
    try:
        monkeypatch.setattr(cli, "StateDir", lambda _n: st)
        monkeypatch.setattr(cli, "guard_running_work", lambda *_a, **_k: cli.EX_TEMPFAIL)
        assert cmd_down(SimpleNamespace(set="t")) == cli.EX_TEMPFAIL
        time.sleep(0.3)
        assert ergon.poll() is None, "down signalled a run that has tasks running"
        monkeypatch.setattr(cli, "guard_running_work", lambda *_a, **_k: 0)
        assert cmd_down(SimpleNamespace(set="t")) == 0
        assert ergon.wait(timeout=5) == -signal.SIGTERM
    finally:
        if ergon.poll() is None:
            ergon.kill()
            ergon.wait()


def _reap_in_background(proc):
    """The real supervisor isn't the test's child; here it is, and an unreaped zombie still answers kill 0."""
    t = threading.Thread(target=proc.wait, daemon=True)
    t.start()


def _survivor(st):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    st.record(Holder("agent-a", child.pid, child.pid, None, ["x"], time.time()))
    return child


def test_down_on_a_live_supervisor_fails_when_its_stop_left_a_child_running(tmp_path, monkeypatch, capsys):
    from ergon import cli

    st, ergon = _live(tmp_path, "up")
    _reap_in_background(ergon)
    child = _survivor(st)  # the record the supervisor keeps for a child it couldn't stop
    try:
        monkeypatch.setattr(cli, "StateDir", lambda _n: st)
        monkeypatch.setattr(cli, "guard_running_work", lambda *_a, **_k: 0)
        assert cmd_down(SimpleNamespace(set="t")) == cli.EX_STOP_FAILED
        assert ergon.wait(timeout=5) == -signal.SIGTERM
        assert "agent-a" in [h.child for h in st.holders()] and child.poll() is None
        out = capsys.readouterr()
        assert "agent-a" in out.err and "t stopped" not in out.out
        # A second down finds the child through its record and stops it.
        assert cmd_down(SimpleNamespace(set="t")) == 0
        child.wait(timeout=5)  # already reaped by stop_group
        assert st.holders() == [] and not cli._pid_alive(child.pid)
    finally:
        for p in (ergon, child):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_down_on_a_live_supervisor_drops_the_record_of_a_child_that_is_gone(tmp_path, monkeypatch, capsys):
    from ergon import cli

    st, ergon = _live(tmp_path, "up")
    _reap_in_background(ergon)
    child = _survivor(st)
    os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    try:
        monkeypatch.setattr(cli, "StateDir", lambda _n: st)
        monkeypatch.setattr(cli, "guard_running_work", lambda *_a, **_k: 0)
        assert cmd_down(SimpleNamespace(set="t")) == 0
        assert st.holders() == [] and "stopped" in capsys.readouterr().out
    finally:
        if ergon.poll() is None:
            ergon.kill()
            ergon.wait()


# --- issue 60: down and restart when a child can't be stopped -----------------------------

def test_down_keeps_going_after_one_child_raises(tmp_path, monkeypatch, capsys):
    from ergon import cli
    from ergon.state import Holder, StateDir
    monkeypatch.setenv("HOME", str(tmp_path))
    state = StateDir("t")
    state.ensure()
    for i, name in enumerate(["a", "b", "c"]):
        state.record(Holder(name, 1000 + i, 1000 + i, None, [name], 100.0 + i))
    stopped = []

    def fake(pid, pgid):
        if pid == 1001:
            raise PermissionError(1, "Operation not permitted")
        stopped.append(pid)
        return True

    monkeypatch.setattr(cli, "stop_group", fake)
    monkeypatch.setattr(cli, "child_is_ours", lambda h: True)  # made-up pids: identity is tested on its own
    assert cli.cmd_down(SimpleNamespace(set="t")) == cli.EX_STOP_FAILED
    assert stopped == [1002, 1000]  # newest first, and the failure didn't end the loop
    assert [h.child for h in state.holders()] == ["b"]  # the failed one stays recorded
    assert "couldn't stop b" in capsys.readouterr().err


def test_restart_does_not_bring_up_over_a_child_that_would_not_stop(monkeypatch):
    from ergon import cli
    seen = []
    monkeypatch.setattr(cli, "load", lambda p: SimpleNamespace(name="t"))
    monkeypatch.setattr(cli, "resolve_set_file", lambda p: p)
    monkeypatch.setattr(cli, "cmd_up", lambda a: seen.append("up") or 0)
    args = SimpleNamespace(set_file=None, drain=False, timeout=None, force=True)

    def boom(a):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(cli, "cmd_down", boom)
    assert cli.cmd_restart(args) == cli.EX_STOP_FAILED and seen == []
    monkeypatch.setattr(cli, "cmd_down", lambda a: cli.EX_STOP_FAILED)
    assert cli.cmd_restart(args) == cli.EX_STOP_FAILED and seen == []
    monkeypatch.setattr(cli, "cmd_down", lambda a: cli.EX_TEMPFAIL)  # a refusal: nothing stopped
    assert cli.cmd_restart(args) == cli.EX_TEMPFAIL and seen == []
    monkeypatch.setattr(cli, "cmd_down", lambda a: 0)
    assert cli.cmd_restart(args) == 0 and seen == ["up"]


def _refuse_signals(monkeypatch, pgid, only=None):
    """killpg answers EPERM to real signals for `pgid` (signal 0 and other groups are real)."""
    real = os.killpg

    def eperm(g, sig):
        if g == pgid and sig != 0 and (only is None or sig == only):
            raise PermissionError(1, "Operation not permitted")
        return real(g, sig)

    monkeypatch.setattr(os, "killpg", eperm)


def _live_child(tmp_path, monkeypatch):
    import subprocess
    import sys
    from ergon.state import Holder, StateDir
    monkeypatch.setenv("HOME", str(tmp_path))
    state = StateDir("t")
    state.ensure()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    state.record(Holder("agent-a", proc.pid, proc.pid, None, ["x"], time.time()))
    return state, proc


def test_down_with_a_refused_sigterm_and_a_live_leader_fails_and_keeps_the_record(tmp_path, monkeypatch, capsys):
    from ergon import cli
    state, proc = _live_child(tmp_path, monkeypatch)
    try:
        _refuse_signals(monkeypatch, proc.pid)
        assert cli.cmd_down(SimpleNamespace(set="t")) == cli.EX_STOP_FAILED
        assert [h.child for h in state.holders()] == ["agent-a"] and proc.poll() is None
        assert "couldn't stop agent-a" in capsys.readouterr().err
    finally:
        monkeypatch.undo()
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def test_down_with_a_refused_sigkill_after_the_grace_fails_and_keeps_the_record(tmp_path, monkeypatch):
    from ergon import cli, supervisor
    state, proc = _live_child(tmp_path, monkeypatch)
    try:
        # A leader that survives SIGTERM: SIGTERM is delivered to nothing (mocked away), SIGKILL refused.
        real = os.killpg

        def killpg(g, sig):
            if g == proc.pid and sig == signal.SIGTERM:
                return None  # accepted, but the group keeps running
            if g == proc.pid and sig == signal.SIGKILL:
                raise PermissionError(1, "Operation not permitted")
            return real(g, sig)

        monkeypatch.setattr(os, "killpg", killpg)
        monkeypatch.setattr(supervisor, "STOP_GRACE_S", 0.3)
        assert cli.cmd_down(SimpleNamespace(set="t")) == cli.EX_STOP_FAILED
        assert [h.child for h in state.holders()] == ["agent-a"] and proc.poll() is None
    finally:
        monkeypatch.undo()
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def test_down_with_a_refused_signal_and_the_leader_reaped_counts_as_stopped(tmp_path, monkeypatch):
    from ergon import cli
    state, proc = _live_child(tmp_path, monkeypatch)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()  # reaped: the group is empty
    _refuse_signals(monkeypatch, proc.pid)
    assert cli.cmd_down(SimpleNamespace(set="t")) == 0
    assert state.holders() == []


def test_run_up_exits_nonzero_and_says_so_when_a_child_is_left_running(tmp_path, capsys):
    from ergon import cli
    from ergon.state import StateDir

    st = StateDir("t", root=tmp_path)
    st.ensure()

    class Sup:
        children: list = []

        def watch(self, should_stop, tick=None):
            pass

        def stop_all(self):
            return ["agent-a"]

    class Suite:
        def __init__(self, *_):
            pass

        def up(self):
            pass

    s = SimpleNamespace(name="t", agents=[SimpleNamespace(name="a")], schedules=())
    assert cli.run_up(s, st, Sup(), Suite) == cli.EX_STOP_FAILED
    assert "agent-a" in capsys.readouterr().err


def test_run_up_keeps_an_after_up_code_and_still_fails_a_stop_that_left_a_child(tmp_path):
    from ergon import cli
    from ergon.state import StateDir

    st = StateDir("t", root=tmp_path)
    st.ensure()

    class Sup:
        children: list = []

        def stop_all(self):
            return ["agent-a"]

    class Suite:
        def __init__(self, *_):
            pass

        def up(self):
            pass

    s = SimpleNamespace(name="t", agents=[SimpleNamespace(name="a")], schedules=())
    seen = []
    assert cli.run_up(s, st, Sup(), Suite, lambda suite, stop: 0, on_left=seen.extend) == cli.EX_STOP_FAILED
    assert seen == ["agent-a"]
    assert cli.run_up(s, st, Sup(), Suite, lambda suite, stop: 12) == 12


# --- issue 120: a stale child record must not let down signal a stranger -----------------------

def test_down_forgets_a_child_record_whose_pid_now_runs_another_process(tmp_path, monkeypatch, capsys):
    from ergon import cli
    monkeypatch.setenv("HOME", str(tmp_path))
    state = StateDir("t")
    state.ensure()
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        # The record says our child started long before this process did: the pid was reused.
        state.record(Holder("agent-a", stranger.pid, stranger.pid, None, [sys.executable, "-c", "x"], time.time() - 3600))
        signalled = []
        monkeypatch.setattr(cli, "stop_group", lambda pid, pgid: signalled.append(pid) or True)
        assert cli.cmd_down(SimpleNamespace(set="t")) == 0
        assert signalled == [] and stranger.poll() is None, "down signalled a process it did not start"
        assert state.holders() == [] and "stale" in capsys.readouterr().err
    finally:
        stranger.kill()
        stranger.wait()


def test_a_child_is_ours_when_it_started_by_its_record_and_when_its_leader_is_gone(tmp_path, monkeypatch):
    from ergon import cli
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        assert cli.child_is_ours(Holder("a", proc.pid, proc.pid, None, ["x"], time.time()))
        assert not cli.child_is_ours(Holder("a", proc.pid, proc.pid, None, ["x"], time.time() - 600))
        monkeypatch.setattr(cli, "process_started_at", lambda pid: None)
        assert cli.child_is_ours(Holder("a", proc.pid, proc.pid, None, ["x"], time.time())) is None, "can't tell"
    finally:
        proc.kill()
        proc.wait()
    assert cli.child_is_ours(Holder("a", proc.pid, proc.pid, None, ["x"], 1.0)), "a dead leader leaves stop_group to judge the group"


def test_children_left_does_not_count_a_stranger_on_a_reused_pid(tmp_path):
    from ergon import cli
    st = StateDir("t", root=tmp_path)
    st.ensure()
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        st.record(Holder("agent-a", stranger.pid, stranger.pid, None, ["x"], time.time() - 3600))
        assert cli._children_left(st) == [] and st.holders() == []
    finally:
        stranger.kill()
        stranger.wait()


def test_down_keeps_the_record_and_fails_when_it_cannot_tell_whose_pid_it_is(tmp_path, monkeypatch, capsys):
    # Prudence round 1 on PR 131: can't tell must not forget the record, nor report the set stopped.
    from ergon import cli
    monkeypatch.setenv("HOME", str(tmp_path))
    state = StateDir("t")
    state.ensure()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        state.record(Holder("agent-a", proc.pid, proc.pid, None, ["x"], time.time()))
        monkeypatch.setattr(cli, "process_started_at", lambda pid: None)
        signalled = []
        monkeypatch.setattr(cli, "stop_group", lambda pid, pgid: signalled.append(pid) or True)
        assert cli.cmd_down(SimpleNamespace(set="t")) == cli.EX_STOP_FAILED
        assert signalled == [] and [h.child for h in state.holders()] == ["agent-a"]
        assert "couldn't tell" in capsys.readouterr().err
        assert cli._children_left(state) == ["agent-a"] and state.holders(), "left running, record kept"
    finally:
        proc.kill()
        proc.wait()


def test_a_leader_that_exits_while_its_start_time_is_read_goes_to_stop_group(monkeypatch):
    from ergon import cli
    looks = iter([True, False])
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: next(looks))
    monkeypatch.setattr(cli, "process_started_at", lambda pid: None)
    assert cli.child_is_ours(Holder("a", 4242, 4242, None, ["x"], 1.0)) is True


def test_cmdline_waits_for_a_just_execd_process_to_show_its_arguments(tmp_path):
    # Linux fills in a new program's arguments a moment after the exec Popen waits for (issue 132):
    # the first read is empty, the next one has them.
    from ergon import cli
    (tmp_path / "7").mkdir()
    f = tmp_path / "7" / "cmdline"
    f.write_bytes(b"")
    threading.Timer(0.05, lambda: f.write_bytes(b"python\0/x/ergon\0up\0")).start()
    assert cli._cmdline(7, tmp_path) == "python /x/ergon up "


def test_cmdline_gives_up_on_one_that_stays_empty(tmp_path, monkeypatch):
    from ergon import cli
    monkeypatch.setattr(cli, "CMDLINE_WAIT_S", 0.05)
    (tmp_path / "8").mkdir()
    (tmp_path / "8" / "cmdline").write_bytes(b"")
    assert cli._cmdline(8, tmp_path) is None
