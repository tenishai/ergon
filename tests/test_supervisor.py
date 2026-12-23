import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ergon import EX_CONFIG, supervisor
from ergon.state import StateDir
from ergon.supervisor import ChildFailed, ChildSpec, Supervisor, http_probe, salvage

FAKE = str(Path(__file__).with_name("fakechild.py"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); on Linux, read its state.
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split(") ")[1].startswith("Z"))


@pytest.fixture
def sup(tmp_path):
    st = StateDir("t", root=tmp_path)
    st.ensure()
    s = Supervisor(st)
    yield s
    s.stop_all()


def spec(name, *args, port=None, ready=None, timeout=10.0):
    return ChildSpec(name, [sys.executable, FAKE, *args], dict(os.environ), port=port, ready=ready,
                     ready_timeout=timeout)


def test_ready_child_is_recorded_then_stopped(sup):
    port = free_port()
    run = sup.start_ready(spec("cabal", "serve", str(port), port=port,
                               ready=http_probe(f"http://127.0.0.1:{port}/healthz")))
    assert [h.child for h in sup.state.holders()] == ["cabal"]
    assert sup.state.holders()[0].port == port
    t = time.monotonic()
    sup.stop_all()
    # SIGTERM, not the SIGKILL fallback: a child that inherited a blocked mask would take the full grace.
    assert time.monotonic() - t < 3
    assert run.proc.poll() is not None
    assert sup.state.holders() == []


def test_auth_refusal_counts_as_up(sup):
    port = free_port()
    sup.start_ready(spec("agent", "serve", str(port), port=port,
                         ready=http_probe(f"http://127.0.0.1:{port}/card", ok=(200, 401))))


def test_exit_before_ready_reports_code_and_error_lines(sup):
    with pytest.raises(ChildFailed) as e:
        sup.start_ready(spec("cabal", "exit78", ready=lambda: False))
    assert e.value.code == EX_CONFIG
    assert any("CABAL_MASTER_KEY is unset" in ln for ln in e.value.tail)
    assert "exited with code 78 before it was ready" in e.value.report()


def test_never_ready_times_out(sup):
    with pytest.raises(ChildFailed, match="wasn't ready after 1s"):
        sup.start_ready(spec("liminal", "hang", ready=lambda: False, timeout=1.0))


def test_watch_stops_on_a_dead_child(sup):
    sup.start(spec("agent-a", "die-soon"))
    with pytest.raises(ChildFailed) as e:
        sup.watch(lambda: False)
    assert e.value.code == 3
    assert any("lost the database" in ln for ln in e.value.tail)


def test_watch_returns_when_asked_to_stop(sup):
    sup.start(spec("agent-a", "hang"))
    t = time.monotonic()
    sup.watch(lambda: time.monotonic() - t > 0.5)


def test_stop_kills_a_grandchild_that_ignores_sigterm(sup, tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "STOP_GRACE_S", 1.0)
    pidfile = tmp_path / "g.pid"
    sup.start_ready(spec("agent-a", "grandchild", "0", str(pidfile), ready=pidfile.exists))
    grandchild = int(pidfile.read_text())
    assert alive(grandchild)
    sup.stop_all()
    deadline = time.monotonic() + 3
    while alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not alive(grandchild)


def test_a_missing_binary_is_a_config_error(sup):
    with pytest.raises(ChildFailed) as e:
        sup.start(ChildSpec("cabal", ["/nonexistent/cbl"], {}))
    assert e.value.code == EX_CONFIG


def test_salvage_keeps_error_lines_and_the_tail(tmp_path):
    p = tmp_path / "x.log"
    p.write_text("\n".join(["noise"] * 50 + ["Traceback: boom"] + ["noise"] * 50 + [f"last{i}" for i in range(5)]))
    out = salvage(p)
    assert out[0] == "Traceback: boom"
    assert out[-5:] == [f"last{i}" for i in range(5)]


class _Stop(Exception):
    pass


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_at_popen_still_records_the_child(sup, monkeypatch, sig):
    """The worst moment for a stop signal is just after Popen returns: if it raised there, the
    child would never reach sup.children or a sidecar, and stop_all couldn't stop it."""
    real_popen = subprocess.Popen
    child = {}

    def popen_then_signal(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        child["proc"] = proc
        os.kill(os.getpid(), sig)  # lands while start() still holds it blocked
        return proc

    def raise_stop(signum, frame):
        raise _Stop()

    monkeypatch.setattr(supervisor.subprocess, "Popen", popen_then_signal)
    old = signal.signal(sig, raise_stop)
    try:
        with pytest.raises(_Stop):
            sup.start(spec("cabal", "hang"))
        proc = child["proc"]
        assert [r.proc.pid for r in sup.children] == [proc.pid]
        assert [h.pid for h in sup.state.holders()] == [proc.pid]
        sup.stop_all()
        assert proc.wait(timeout=5) is not None
    finally:
        signal.signal(sig, old)
        # If the child was never recorded, stop_all can't reach it; don't leave it running.
        if "proc" in child and child["proc"].poll() is None:
            child["proc"].kill()
            child["proc"].wait()


# --- issue 60: a refused signal, and one child's failure ----------------------------------

def test_eperm_on_a_zombie_group_counts_as_stopped(sup, monkeypatch):
    """macOS answers EPERM to killpg for a group of zombies. Only killpg is mocked."""
    run = sup.start(spec("agent-a", "hang"))
    os.killpg(run.pgid, signal.SIGKILL)
    run.proc.wait()  # the leader is reaped; the group is empty
    real = os.killpg

    def eperm(pgid, sig):
        if pgid == run.pgid:
            raise PermissionError(1, "Operation not permitted")
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", eperm)
    assert supervisor.stop_group(run.proc.pid, run.pgid, grace=1.0) is True  # must not raise
    sup.stop_all()


def test_eperm_with_a_live_leader_is_logged_and_left(sup, monkeypatch, caplog):
    run = sup.start(spec("agent-a", "hang"))
    real = os.killpg

    def eperm(pgid, sig):
        if pgid == run.pgid and sig != 0:
            raise PermissionError(1, "Operation not permitted")
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", eperm)
    assert supervisor.stop_group(run.proc.pid, run.pgid, grace=1.0) is False  # no raise; reported as left
    assert "refused" in caplog.text and alive(run.proc.pid)
    monkeypatch.undo()
    sup.stop_all()
    assert not alive(run.proc.pid)


def test_stop_all_stops_the_rest_when_one_child_raises(sup, monkeypatch):
    a = sup.start(spec("agent-a", "hang"))
    b = sup.start(spec("agent-b", "hang"))
    real = supervisor.stop_group

    def flaky(pid, pgid, grace=None):
        if pid == b.proc.pid:  # stopped first: last started
            raise OSError("boom")
        return real(pid, pgid, grace)

    monkeypatch.setattr(supervisor, "stop_group", flaky)
    sup.stop_all()
    assert not alive(a.proc.pid) and sup.children == []
    os.killpg(b.pgid, signal.SIGKILL)
    b.proc.wait()


def test_eperm_on_a_group_whose_leader_is_an_unreaped_zombie_is_stopped(sup, monkeypatch):
    run = sup.start(spec("agent-a", "hang"))
    os.kill(run.proc.pid, signal.SIGKILL)
    time.sleep(0.3)  # a zombie now: still in the table, so getpgid works and killpg says EPERM
    real = os.killpg

    def eperm(pgid, sig):
        if pgid == run.pgid:
            raise PermissionError(1, "Operation not permitted")
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", eperm)
    assert supervisor.stop_group(run.proc.pid, run.pgid, grace=1.0) is True  # reaps the leader, then counts it stopped
    assert not alive(run.proc.pid)


def test_stop_all_reports_and_keeps_the_record_of_a_child_it_could_not_stop(sup, monkeypatch):
    run = sup.start(spec("agent-a", "hang"))
    real = os.killpg

    def eperm(pgid, sig):
        if pgid == run.pgid and sig != 0:
            raise PermissionError(1, "Operation not permitted")
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", eperm)
    assert sup.stop_all() == ["agent-a"]
    assert [h.child for h in sup.state.holders()] == ["agent-a"]
    monkeypatch.undo()
    os.killpg(run.pgid, signal.SIGKILL)
    run.proc.wait()


# --- issue 129 -------------------------------------------------------------------------------

def test_a_child_killed_by_a_signal_is_named_by_the_signal():
    assert supervisor.describe_exit(3) == "exited with code 3"
    assert supervisor.describe_exit(-9) == "killed by SIGKILL (possibly out of memory)"
    assert supervisor.describe_exit(-15) == "killed by SIGTERM"
    assert supervisor.describe_exit(-200) == "killed by signal 200"


def test_watch_reports_a_signal_kill_by_name(sup):
    run = sup.start(spec("sleepy", "hang"))
    os.kill(run.proc.pid, signal.SIGKILL)
    with pytest.raises(ChildFailed, match="killed by SIGKILL"):
        sup.watch(lambda: False)


def test_stop_group_fails_when_the_group_outlives_sigkill(sup, monkeypatch):
    monkeypatch.setattr(supervisor, "KILL_WAIT_S", 0.5)
    run = sup.start(spec("stubborn", "hang"))
    time.sleep(0.5)
    monkeypatch.setattr(supervisor, "_signal_group", lambda pid, pgid, sig: True)  # signals that do nothing
    assert supervisor.stop_group(run.proc.pid, run.pgid, grace=0.3) is False
    monkeypatch.undo()


def test_process_started_at_reads_this_process_and_not_a_missing_one():
    import time as _t
    started = supervisor.process_started_at(os.getpid())
    assert started is not None and started <= _t.time() + 1
    assert supervisor.process_started_at(2**22 + 12345) is None


def test_ps_elapsed_time_is_parsed_in_all_its_forms():
    assert supervisor.parse_etime("00:07") == 7
    assert supervisor.parse_etime(" 01:02:03\n") == 3723
    assert supervisor.parse_etime("2-01:00:00") == 2 * 86400 + 3600
    for bad in ("", "7", "a:b", "1-2", "x-01:00"):
        assert supervisor.parse_etime(bad) is None


def _fake_proc(root, pid, ticks, btime=1_700_000_000):
    (root / str(pid)).mkdir(parents=True)
    # A command name with spaces and parentheses: fields are counted after the last ")".
    fields = ["S"] + ["0"] * 18 + [str(ticks)] + ["0"] * 10
    (root / str(pid) / "stat").write_text(f"{pid} (odd ) (name) " + " ".join(fields) + "\n")
    (root / "stat").write_text(f"cpu  1 2 3\nbtime {btime}\nprocesses 9\n")


def test_proc_start_time_is_boot_time_plus_ticks(tmp_path):
    hz = os.sysconf("SC_CLK_TCK")
    _fake_proc(tmp_path, 42, ticks=5 * hz)
    assert supervisor._proc_started_at(42, tmp_path) == 1_700_000_005
    assert supervisor._proc_started_at(43, tmp_path) is None


def test_a_wrapped_elapsed_time_from_ps_is_unknown(tmp_path, monkeypatch):
    # procps-ng 4.0.4 prints this for a process that starts while it reads (issue 135); taken at face
    # value it dates a stranger's process before the record of ours, and child_is_ours calls it ours.
    monkeypatch.setattr(supervisor, "PROC", tmp_path / "no-proc")
    out = {"text": "441077234-00:18:40\n"}
    monkeypatch.setattr(supervisor.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, out["text"], ""))
    assert supervisor.process_started_at(1) is None
    out["text"] = "01:00\n"
    assert abs(supervisor.process_started_at(1) - (time.time() - 60)) < 2
