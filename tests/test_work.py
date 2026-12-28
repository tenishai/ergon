"""ergon status, down and restart read cabal's running-tasks list (issue 35)."""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_cli_signals import _sleeper

from ergon import EX_CONFIG, cli, work
from ergon.state import Holder, StateDir

TASK = {"task_id": "t-1", "target_agent": "agent-a", "caller_agent": "operator:ergon",
        "state": "working", "started_at": "2026-11-10T20:00:00+00:00", "detached": True}


class FakeCabal:
    """cabal's /admin/tasks/running and /admin/drain[/cancel], on a loopback port."""

    def __init__(self, bodies=None, status=200, fail=None):
        self.bodies = list(bodies or [{"tasks": [], "draining": False}])
        self.status = status
        # (status, calls): answer `status` to those calls (1-based), e.g. a 500 mid-drain.
        self.fail = fail
        self.calls: list[tuple[str, str, dict | None, str]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _answer(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                fake.calls.append((method, self.path, body, self.headers.get("Authorization", "")))
                status = fake.status
                if fake.fail is not None and len(fake.calls) in fake.fail[1]:
                    status = fake.fail[0]
                if status != 200:
                    self.send_response(status)
                    self.end_headers()
                    return
                out = fake.bodies.pop(0) if len(fake.bodies) > 1 else fake.bodies[0]
                if self.path == "/admin/drain/cancel":
                    out = {**out, "draining": False}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._answer("GET")

            def do_POST(self):
                self._answer("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self):
        return [(m, p) for m, p, _, _ in self.calls]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _state(tmp_path, port, token="op-token"):
    st = StateDir("t", root=tmp_path / "home")
    st.ensure()
    (st.cabal_home / "identity.toml").write_text(f'[cabal]\nhost = "127.0.0.1"\nport = {port}\n')
    (st.cabal_home / "token").write_text(token + "\n")
    return st


@pytest.fixture
def cabal():
    made = []

    def make(*a, **kw):
        f = FakeCabal(*a, **kw)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))


def test_the_client_sends_the_operator_token_and_names_an_old_cabal(tmp_path, cabal):
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    assert work.busy_by_agent(work.running(st)) == {"agent-a": ["t-1"]}
    assert c.calls[0][3] == "Bearer op-token"
    old = cabal(status=404)
    with pytest.raises(work.Unsupported):
        work.running(_state(tmp_path, old.port))
    with pytest.raises(work.Unknown) as e:
        work.running(StateDir("never", root=tmp_path / "other"))
    assert not isinstance(e.value, work.Unsupported)


def test_status_shows_each_agent_busy_or_idle(tmp_path, cabal, home, capsys):
    c = cabal([{"tasks": [TASK], "draining": True}])
    st = _state(tmp_path, c.port)
    for i, child in enumerate(("cabal", "agent-a", "agent-b", "tunnel-grip")):
        st.record(Holder(child, 999990 + i, 999990 + i, None, ["x"], float(i)))
    cli.cmd_status(SimpleNamespace(set="t"))
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert lines["agent-a"].endswith("busy: t-1")
    assert lines["agent-b"].endswith("idle")
    assert not lines["cabal"].endswith(("idle", "t-1")) and not lines["tunnel-grip"].endswith("idle")
    assert lines["work:"] == "work: 1 task running; cabal is draining"


def test_status_says_when_it_cant_tell(tmp_path, cabal, home, capsys):
    c = cabal(status=404)
    st = _state(tmp_path, c.port)
    st.record(Holder("agent-a", 999990, 999990, None, ["x"], 1.0))
    cli.cmd_status(SimpleNamespace(set="t"))
    out = capsys.readouterr().out
    assert "idle" not in out and "work: unknown (this cabal has no running-tasks list" in out


def test_down_refuses_while_a_task_runs_and_names_it(tmp_path, cabal, capsys):
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=False, timeout=None, force=False) == cli.EX_TEMPFAIL
    err = capsys.readouterr().err
    assert "agent-a: task t-1" in err and "--drain" in err and "--force" in err
    assert c.paths() == [("GET", "/admin/tasks/running")]  # a refusal drains nothing


def test_down_goes_ahead_when_idle_or_forced(tmp_path, cabal):
    c = cabal([{"tasks": []}])
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=False, timeout=None, force=False) == 0
    busy = cabal([{"tasks": [TASK]}])
    assert cli.guard_running_work(_state(tmp_path, busy.port), drain=False, timeout=None, force=True) == 0
    assert busy.calls == []  # --force doesn't ask


def test_an_old_cabal_stops_as_before_but_cant_drain(tmp_path, cabal, capsys):
    st = _state(tmp_path, cabal(status=404).port)
    assert cli.guard_running_work(st, drain=False, timeout=None, force=False) == 0
    assert "stopping anyway" in capsys.readouterr().err
    assert cli.guard_running_work(st, drain=True, timeout=None, force=False) == EX_CONFIG


def test_an_unreachable_cabal_refuses_a_plain_down(tmp_path, cabal, capsys):
    c = cabal()
    st = _state(tmp_path, c.port)
    c.close()
    assert cli.guard_running_work(st, drain=False, timeout=None, force=False) == cli.EX_TEMPFAIL
    assert "--force" in capsys.readouterr().err


def test_drain_waits_for_the_tasks_then_goes_ahead(tmp_path, cabal, monkeypatch):
    monkeypatch.setattr(work, "_sleep", lambda _s: None)
    c = cabal([{"tasks": [TASK], "draining": True}, {"tasks": [TASK], "draining": True},
               {"tasks": [], "draining": True}])
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=True, timeout=600, force=False) == 0
    assert c.calls[0][:3] == ("POST", "/admin/drain", {"deadline_s": 600})
    assert c.paths()[1:] == [("GET", "/admin/tasks/running")] * 2
    assert ("POST", "/admin/drain/cancel") not in c.paths()  # stopping ends the drain


def test_a_drain_that_times_out_leaves_the_set_running_and_taking_work(tmp_path, cabal, capsys):
    c = cabal([{"tasks": [TASK], "draining": True}])
    st = _state(tmp_path, c.port)
    ticks = iter([0.0, 0.0, 5.0, 11.0])
    body = work.wait_idle(st, 10, work.start_drain(st, 10), poll_s=0, clock=lambda: next(ticks),
                          sleep=lambda _s: None)
    assert body["tasks"]
    c.calls.clear()
    assert cli.guard_running_work(st, drain=True, timeout=0, force=False) == cli.EX_TEMPFAIL
    assert ("POST", "/admin/drain/cancel") in c.paths()
    assert "cabal takes work again" in capsys.readouterr().err


def test_losing_cabal_mid_drain_ends_the_drain(tmp_path, cabal, monkeypatch, capsys):
    monkeypatch.setattr(work, "_sleep", lambda _s: None)
    c = cabal([{"tasks": [TASK], "draining": True}], fail=(500, {2}))  # the drain, then a 500 poll
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=True, timeout=None, force=False) == cli.EX_TEMPFAIL
    assert c.paths() == [("POST", "/admin/drain"), ("GET", "/admin/tasks/running"),
                         ("POST", "/admin/drain/cancel")]
    assert "lost track of cabal" in capsys.readouterr().err


def test_a_drain_request_without_an_answer_is_cancelled(tmp_path, cabal, capsys):
    # cabal may have started the drain before it failed or timed out, so ergon ends it anyway.
    c = cabal([{"tasks": [TASK], "draining": True}], fail=(500, {1}))
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=True, timeout=None, force=False) == cli.EX_TEMPFAIL
    assert c.paths() == [("POST", "/admin/drain"), ("POST", "/admin/drain/cancel")]
    err = capsys.readouterr().err
    assert "can't tell whether cabal started the drain" in err and "takes work again" in err


def test_a_cancel_that_fails_too_says_cabal_may_still_be_draining(tmp_path, cabal, monkeypatch, capsys):
    monkeypatch.setattr(work, "_sleep", lambda _s: None)
    c = cabal([{"tasks": [TASK], "draining": True}], fail=(500, {2, 3}))  # the poll and the cancel fail
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=True, timeout=None, force=False) == cli.EX_TEMPFAIL
    err = capsys.readouterr().err
    assert "may still be refusing new work" in err and "drain --cancel" in err


def test_ctrl_c_during_a_drain_ends_it(tmp_path, cabal, monkeypatch):
    def interrupt(_s):
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "_sleep", interrupt)
    c = cabal([{"tasks": [TASK], "draining": True}])
    st = _state(tmp_path, c.port)
    assert cli.guard_running_work(st, drain=True, timeout=None, force=False) == 130
    assert ("POST", "/admin/drain/cancel") in c.paths()


def test_what_cabal_says_never_changes_the_status_exit_code(tmp_path, cabal, home):
    for c in (cabal([{"tasks": [TASK]}]), cabal(status=404), cabal(status=500)):
        st = _state(tmp_path, c.port)
        for p in st.run.glob("*.json"):
            p.unlink()
        st.record(Holder("agent-a", os.getpid(), os.getpgid(0), None, ["x"], 1.0))  # alive, no port
        assert cli.cmd_status(SimpleNamespace(set="t")) == 0


def test_down_leaves_a_busy_set_running(tmp_path, cabal, home):
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    ergon = _sleeper(tmp_path, "ergon")
    try:
        st.record(Holder("ergon", ergon.pid, ergon.pid, None, [str(tmp_path / "ergon"), "up"], 1.0))
        assert cli.cmd_down(SimpleNamespace(set="t", drain=False, timeout=None, force=False)) == cli.EX_TEMPFAIL
        # Wait for it: a SIGTERM sent just before the refusal hasn't been reaped yet at once.
        with pytest.raises(subprocess.TimeoutExpired):
            ergon.wait(timeout=2)
    finally:
        ergon.kill()
        ergon.wait()


def test_down_drains_a_set_that_restart_started(tmp_path, cabal, home):
    """Issue 14: a set started by `ergon restart` was not recognised, so nothing was asked or drained."""
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    path = tmp_path / "ergon"
    path.write_text("import time\ntime.sleep(60)\n")
    ergon = subprocess.Popen([sys.executable, str(path), "restart", "--force", "ergon.toml"])
    try:
        st.record(Holder("ergon", ergon.pid, ergon.pid, None, [str(path), "restart", "--force", "ergon.toml"], 1.0))
        assert cli.cmd_down(SimpleNamespace(set="t", drain=False, timeout=None, force=False)) == cli.EX_TEMPFAIL
        assert cli.cmd_down(SimpleNamespace(set="t", drain=True, timeout=0.1, force=False)) == cli.EX_TEMPFAIL
        assert ("POST", "/admin/drain") in c.paths()
        with pytest.raises(subprocess.TimeoutExpired):
            ergon.wait(timeout=1)
    finally:
        ergon.kill()
        ergon.wait()


@pytest.mark.parametrize("alive", [True, False])
def test_down_with_no_supervisor_asks_a_cabal_that_is_still_running(tmp_path, cabal, home, alive):
    """Issue 14: a killed supervisor leaves cabal and the agents working. A cabal that is gone has no say."""
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        if not alive:
            child.kill()
            child.wait()
        st.record(Holder("cabal", child.pid, child.pid, c.port, ["cabal"], time.time()))
        args = SimpleNamespace(set="t", drain=False, timeout=None, force=False)
        assert cli.cmd_down(args) == (cli.EX_TEMPFAIL if alive else 0)
        assert bool(c.paths()) is alive
        assert (child.poll() is None) is alive
        if alive:
            threading.Thread(target=child.wait, daemon=True).start()  # reap it, as init would an orphan
            assert cli.cmd_down(SimpleNamespace(set="t", drain=False, timeout=None, force=True)) == 0
            assert child.wait(timeout=5) is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_down_asks_nothing_for_a_cabal_record_whose_pid_is_a_stranger(tmp_path, cabal, home):
    """After a reboot the recorded pid can be another process (issue 120), so there is no cabal of ours to ask."""
    c = cabal([{"tasks": [TASK]}])
    st = _state(tmp_path, c.port)
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        st.record(Holder("cabal", stranger.pid, stranger.pid, c.port, ["cabal"], 1.0))  # recorded long before it started
        assert cli.cmd_down(SimpleNamespace(set="t", drain=False, timeout=None, force=False)) == 0
        assert c.paths() == [] and stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_restart_is_down_then_up_and_stops_at_a_refusal(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_down", lambda a: seen.append(("down", a.set, a.drain)) or 75)
    monkeypatch.setattr(cli, "cmd_up", lambda a: seen.append(("up",)) or 0)
    args = SimpleNamespace(set_file=None, drain=True, timeout=None, force=False)
    assert cli.cmd_restart(args) == 75
    assert seen == [("down", cli.DEFAULT_SET, True)]
    monkeypatch.setattr(cli, "cmd_down", lambda a: seen.append(("down", a.set, a.drain)) or 0)
    seen.clear()
    assert cli.cmd_restart(args) == 0 and seen == [("down", cli.DEFAULT_SET, True), ("up",)]


def test_drain_and_force_dont_mix():
    with pytest.raises(SystemExit):
        cli.main(["down", "--drain", "--force"])


def test_reviews_reads_cabals_runs_and_names_a_cabal_without_them(tmp_path, cabal):
    c = cabal([{"runs": [{"id": "r2"}, "junk", {"id": "r1"}]}])
    assert work.reviews(_state(tmp_path, c.port)) == [{"id": "r2"}, {"id": "r1"}]
    assert c.paths() == [("GET", "/reviews?limit=200")]
    with pytest.raises(work.Unsupported, match="no review runs"):
        work.reviews(_state(tmp_path, cabal(status=404).port))
