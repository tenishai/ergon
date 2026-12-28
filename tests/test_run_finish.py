"""`ergon run` ends on the primus's `finish`, not on the root settling (issues 92 and 48).

The set's child is a real process (tests/fakechild.py); cabal is a scripted `cbl`, and what the
finish rule reads from cabal (is the primus running, what of the run is open, has ergon's last wake stopped) is
the `FinishWatch` seam: the root's task tree (cabal 0.7.0, issue 109) is `tree`. The finish file is written by a timer, as `ledger.finish` writes it from a wake."""
import inspect
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergon import run, work
from ergon.cli import run_up
from ergon.state import StateDir
from ergon.supervisor import ChildSpec, Supervisor

FAKECHILD = str(Path(__file__).with_name("fakechild.py"))
BRIEF = """+++
agent = "agent-a"
budget = 1000
[done]
repo = "/nowhere"
check = "true"
+++
Do the thing.
"""


class Rig:
    """execute() with a scripted cabal whose root completes at once (the first turn of a primus)."""

    def __init__(self, tmp_path, monkeypatch, *, ledger=True, root="COMPLETED", **watch):
        monkeypatch.setattr(run, "uses_ledger", lambda agent: ledger)
        self.tmp = tmp_path
        self.state = StateDir("t", root=tmp_path / "home")
        self.sup = Supervisor(self.state)
        self.calls: list[tuple] = []
        self.drains = 0
        self.root = root
        self.busy_fn = lambda: False
        self.ready = None  # the child's readiness probe
        self.root_read_fn = lambda: None  # raise here to fail `cbl task` for the root
        self.open_fn = lambda: []  # ids of the root's open descendants (working), or rows as the tree gives them
        self.tree_budget: int | None = None  # the root's `root_budget`
        self.spend_fn = lambda: {}  # the metered spend charged to the root
        self.tree_reads: list[str] = []
        self.settled_rows: list[dict] = []  # settled descendants (`?all=true`)
        self.wake_open_fn = lambda: False
        self.questions_rows: list[dict] = []
        self.task_meta: dict[str, dict] = {}  # what GetTask shows as a task's metadata
        self.t0 = time.monotonic()
        self.set = SimpleNamespace(name="t", agents=[SimpleNamespace(name="agent-a")])
        rig = self

        class FakeSuite(run.RunSuiteMixin):
            def __init__(self, s, state, sup, notice_file):
                self.sup, self.notice_file = sup, notice_file

            def up(self):
                self.sup.start(ChildSpec("agent-a", [sys.executable, FAKECHILD, "hang"], dict(os.environ), ready=rig.ready))

            def cbl(self, *args, timeout=30):
                rig.calls.append(args)
                if args[0] == "dispatch":
                    if "--notify" in args:  # the root: cabal tells ergon when it settles (here, after 0.2 s)
                        import subprocess
                        subprocess.Popen([sys.executable, "-c",
                                          "import time,sys; time.sleep(0.2); sys.argv=['x','notice',"
                                          f"{str(self.notice_file)!r},'root-1','TASK_STATE_{rig.root}']; "
                                          "from ergon.run import main; main(sys.argv)"])
                        return json.dumps({"id": "root-1", "status": {"state": "TASK_STATE_WORKING"}})
                    return json.dumps({"id": "nudge-1", "status": {"state": "TASK_STATE_SUBMITTED"}})
                if args[0] == "task":
                    rig.root_read_fn()
                    return json.dumps({"id": args[1], "status": {"state": f"TASK_STATE_{rig.root}"},
                                       "metadata": rig.task_meta.get(args[1], {})})
                if args[:2] == ("review", "list"):
                    return json.dumps({"runs": []})
                if args[0] == "tasks":
                    return json.dumps({"tasks": []})
                raise AssertionError(args)

        self.suite_class = FakeSuite
        # `FinishWatch` is absent from the code before issue 92; the same file then runs against it
        # (to show a test fails there), with no watch to pass.
        self.watch = getattr(run, "FinishWatch", dict)(
            quiet_s=watch.pop("quiet_s", 60.0), idle_gap_s=watch.pop("idle_gap_s", 0.3),
            wake_wait_s=watch.pop("wake_wait_s", 1.5), quiet_look_s=watch.pop("quiet_look_s", 0.1),
            **{k: watch.pop(k) for k in ("unanswered_s", "answer_look_s") if k in watch},
            busy=lambda st, agent: self.busy_fn(),
            tree=self.tree,
            wake_open=lambda cbl, primus, wake_id: self.wake_open_fn(),
            **watch.pop("waker", {}),
        )
        assert not watch, watch

    def tree(self, state, root_id):
        """What GET /admin/tasks/<root>/tree answers."""
        self.tree_reads.append(root_id)
        rows = [r if isinstance(r, dict) else {"task_id": r, "agent": "w", "state": "working"} for r in self.open_fn()]
        return {"task_id": root_id, "root_id": root_id, "root_state": self.root, "root_budget": self.tree_budget,
                "spend": self.spend_fn(), "open": rows, "descendants": rows + list(self.settled_rows)}

    def drain(self, state):
        self.drains += 1

    def finish_at(self, delay, text="all shipped"):
        """What `ledger.finish` does from a wake: write runs/<id>.finish, with no notice."""
        def write():
            until = time.monotonic() + 10
            while not list((self.state.root / "runs").glob("*.json")) and time.monotonic() < until:
                time.sleep(0.02)
            (p,) = list((self.state.root / "runs").glob("*.json"))
            p.with_suffix(".finish").write_text(text)
        threading.Timer(delay, write).start()

    def go(self, brief_path, safety_s=300.0, **extra):
        kw = {"watch": self.watch} if "watch" in inspect.signature(run.execute).parameters else {}
        self.t0 = time.monotonic()
        rc = run.execute(self.set, self.state, brief_path, self.sup, run_up, self.suite_class, drain=self.drain,
                         check=lambda repo, text, env=(): run.CheckResult(True, ""), safety_s=safety_s,
                         questions=lambda st: list(self.questions_rows) if any(c[0] == "dispatch" for c in self.calls) else [], **kw, **extra)
        self.took = time.monotonic() - self.t0
        return rc

    def record(self):
        (p,) = list((self.state.root / "runs").glob("*.json"))
        return json.loads(p.read_text())


@pytest.fixture
def brief(tmp_path):
    p = tmp_path / "b.md"
    p.write_text(BRIEF)
    return p


def test_a_root_that_settles_on_its_first_turn_does_not_end_the_run_while_children_run(tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch)
    busy_until = time.monotonic() + 1.0
    rig.open_fn = lambda: ["w1"] if time.monotonic() < busy_until else []
    rig.finish_at(1.2)
    assert rig.go(brief) == 0
    assert rig.took >= 1.2, "the run ended before the primus finished"
    rec = rig.record()
    assert rec["outcome"] == "done" and "the primus finished" in rec["reason"]
    assert "ergon: the primus finished: all shipped" in capsys.readouterr().out
    assert Path(rig.state.root / "runs" / f"{rec['run_id']}.finish").read_text() == "all shipped"


def test_a_finish_written_from_a_later_wake_ends_the_run_within_seconds_not_at_the_safety_look(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch)
    wake = {"until": time.monotonic() + 0.8}
    rig.busy_fn = lambda: time.monotonic() < wake["until"]  # the notice wake is still running when it writes
    rig.finish_at(0.6)
    assert rig.go(brief, safety_s=300.0) == 0
    assert 0.8 <= rig.took < 6.0, rig.took
    assert rig.drains == 1


def test_the_finish_needs_the_primus_idle_on_two_looks_apart(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, idle_gap_s=0.4)
    looks: list[float] = []
    script = iter([False, True, False, False, False, False, False, False, False, False])

    def busy():
        looks.append(time.monotonic())
        return next(script, False)

    rig.busy_fn = busy
    rig.finish_at(0.5)
    assert rig.go(brief) == 0
    idle_looks = [t for t in looks][2:]  # after the busy one, the first idle look starts the gap
    assert len(idle_looks) >= 2 and idle_looks[-1] - idle_looks[0] >= 0.4


def test_an_open_wake_of_ergons_holds_the_finish_but_only_for_a_bound(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, wake_wait_s=5.0)
    release = time.monotonic() + 1.5
    rig.wake_open_fn = lambda: time.monotonic() < release
    rig.finish_at(0.4)
    assert rig.go(brief) == 0
    assert rig.took >= 1.5, "the finish did not wait for the open wake"

    (tmp_path / "two").mkdir()
    rig2 = Rig(tmp_path / "two", monkeypatch, wake_wait_s=1.0)
    rig2.wake_open_fn = lambda: True  # never stops: a wake cabal lost
    rig2.finish_at(0.4)
    brief2 = tmp_path / "two" / "b.md"
    brief2.write_text(BRIEF)
    assert rig2.go(brief2) == 0
    assert 1.0 <= rig2.took < 6.0


def test_an_unreadable_wake_state_waits_for_the_bound_and_then_ends(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, wake_wait_s=1.0)

    def boom():
        raise work.Unknown("cabal down")

    rig.wake_open_fn = boom
    rig.finish_at(0.2)
    assert rig.go(brief) == 0 and 1.0 <= rig.took < 6.0


def test_a_scheduled_timer_of_the_primus_does_not_hold_the_finish(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch)
    rig.open_fn = lambda: ["timer-tomorrow"]  # scheduled and open, but not running
    rig.finish_at(0.3)
    assert rig.go(brief) == 0 and rig.took < 6.0


def test_a_failed_root_still_ends_the_run_with_its_code_even_with_no_finish(tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch, root="FAILED")
    assert rig.go(brief) == run.EX_FAILED
    assert rig.record()["outcome"] == "failed"


def test_a_failed_root_keeps_its_code_and_shows_the_finish_summary(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, root="FAILED")
    rig.finish_at(0.0, "gave up: no budget")
    assert rig.go(brief) == run.EX_FAILED
    assert "gave up: no budget" in rig.record()["reason"]


def test_an_input_required_root_still_exits_75(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, root="INPUT_REQUIRED")
    assert rig.go(brief) == run.EX_TEMPFAIL


def test_the_operator_stopping_the_run_still_ends_it_while_the_primus_works(tmp_path, monkeypatch, brief):
    import signal
    rig = Rig(tmp_path, monkeypatch)
    rig.open_fn = lambda: ["w1"]
    threading.Timer(0.8, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    assert rig.go(brief) == run.EX_STOPPED


def test_a_brief_for_an_agent_without_the_ledger_ends_on_the_root_settling_as_before(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, ledger=False)
    rig.open_fn = lambda: ["w1"]  # would hold a ledger primus
    assert rig.go(brief) == 0
    assert rig.took < 6.0 and rig.record()["outcome"] == "done"
    assert "the root completed and the done-check passed" in rig.record()["reason"]


# --- the quiet exit --------------------------------------------------------------------

def test_a_quiet_primus_exits_75_leaves_its_tasks_alone_and_the_record_resumable(tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch, quiet_s=0.8)
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert rig.took >= 0.8
    assert rig.drains == 0, "a quiet exit must not drain"
    assert not [c for c in rig.calls if c[0] in ("cancel", "stop")], rig.calls
    err = capsys.readouterr().err
    assert "the primus went quiet" in err and "quiet" in err
    rec = rig.record()
    assert rec["outcome"] is None, "the quiet record must stay resumable"
    (p, _), = run.open_records(rig.state, rec["brief_sha256"])
    assert p.name == f"{rec['run_id']}.json"


def test_the_quiet_clock_restarts_while_a_task_in_the_tree_is_open_or_the_primus_works(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, quiet_s=0.6)
    t_open = time.monotonic() + 1.2
    rig.open_fn = lambda: ["w1"] if time.monotonic() < t_open else []
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert rig.took >= 1.2 + 0.6 - 0.1, rig.took

    (tmp_path / "b").mkdir()
    rig = Rig(tmp_path / "b", monkeypatch, quiet_s=0.6)
    b2 = tmp_path / "b" / "b.md"
    b2.write_text(BRIEF)
    t_busy = time.monotonic() + 1.2
    rig.busy_fn = lambda: time.monotonic() < t_busy
    assert rig.go(b2, safety_s=0.2) == run.EX_TEMPFAIL
    assert rig.took >= 1.2 + 0.6 - 0.1, rig.took


def test_a_finish_that_appears_stops_the_quiet_clock(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, quiet_s=1.5)
    rig.finish_at(0.7)
    assert rig.go(brief, safety_s=0.2) == 0
    assert rig.record()["outcome"] == "done"


def test_an_unreadable_cabal_never_counts_as_quiet(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, quiet_s=0.4)
    t_end = time.monotonic() + 1.5

    def flaky():
        if time.monotonic() < t_end:
            raise work.Unknown("cabal down")
        return []

    rig.open_fn = flaky
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert rig.took >= 1.5 + 0.4 - 0.1, rig.took


def test_the_quiet_exit_prints_open_questions_including_the_primus_own_untagged_ones_and_the_report(
        tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch, quiet_s=0.4)
    rig.questions_rows = [
        {"task_id": "wake-9", "target_agent": "agent-a", "caller_agent": "operator", "result_snippet": "which db?"},
        {"task_id": "other", "target_agent": "wright-x", "caller_agent": "operator"},  # not the run's: not in the tree
        {"task_id": "deep", "target_agent": "wright-y", "caller_agent": "agent:wright-x"},  # in the tree
    ]
    rig.open_fn = lambda: [{"task_id": "deep", "agent": "wright-y", "state": "input-required"}]  # asks: holds nothing open
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    out = capsys.readouterr().out
    assert "wake-9: asked by agent-a" in out and "other:" not in out and "deep: asked by wright-y" in out
    assert "ergon: report, from cabal's state" in out and "cabal-wide" in out


# --- a cabal or a child that is alive and doesn't answer (issue 33) ---------------------------

SILENT = {"unanswered_s": 0.8, "answer_look_s": 0.1}


def silent_rig(tmp_path, monkeypatch, who, **kw):
    rig = Rig(tmp_path, monkeypatch, **{**SILENT, **kw})
    rig.on = {"silent": True}

    def cabal():
        if who == "cabal" and rig.on["silent"]:
            raise work.Unknown("timed out")
        return ["w1"]

    def root():
        if who == "root" and rig.on["silent"]:
            raise run.ChildFailed("cbl task", "hangs", [])

    rig.open_fn, rig.root_read_fn = cabal, root
    rig.ready = lambda: not (who == "agent-a" and rig.on["silent"])
    return rig


@pytest.mark.parametrize("ledger", [True, False])
@pytest.mark.parametrize("who", ["cabal", "root", "agent-a"])
def test_a_run_ends_75_and_stays_resumable_when_someone_stops_answering(tmp_path, monkeypatch, brief, capsys, who, ledger):
    rig = silent_rig(tmp_path, monkeypatch, who, ledger=ledger, root="COMPLETED" if ledger or who == "root" else "WORKING")
    sent = []
    rig.watch.ask_run = lambda argv, timeout: sent.append(argv) or 0
    rig.set.run = run.RunConfig(ask_command=("notify", "{id}", "{question}"))
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert 0.8 <= rig.took < 8.0, rig.took
    assert rig.drains == 0, "a drain asks the cabal that doesn't answer"
    assert rig.record()["outcome"] is None, "the record must stay resumable"
    name = "cabal" if who == "root" else who
    err = capsys.readouterr().err
    assert f"{name}" in err and "gave no usable answer for" in err and "resume" in err
    ((cmd, qid, text),) = sent
    assert (cmd, qid) == ("notify", "escalation") and text.startswith(name)
    assert text in json.loads(run_file(rig, ".escalation").read_text())["reason"]
    assert rig.state.holders() == [], "the children were not stopped"


@pytest.mark.parametrize("who", ["cabal", "root", "agent-a"])
def test_one_answer_starts_the_silence_over(tmp_path, monkeypatch, brief, who):
    monkeypatch.setattr(run, "ROOT_RETRY_S", 0.1)  # so the root has more than three misses in each silence
    rig = silent_rig(tmp_path, monkeypatch, who, unanswered_s=1.2)
    for at, silent in ((0.8, False), (1.2, True), (2.0, False)):  # two silences, each shorter than the limit
        threading.Timer(at, lambda s=silent: rig.on.update(silent=s)).start()
    rig.finish_at(2.6)
    assert rig.go(brief, safety_s=0.2) == 0


def test_a_cabal_that_has_no_such_route_has_answered(tmp_path, monkeypatch, brief):
    rig = Rig(tmp_path, monkeypatch, **SILENT)

    def old():
        raise work.Unsupported("this cabal has no task tree")

    rig.open_fn = old
    rig.finish_at(1.5)
    assert rig.go(brief) == 0


def test_one_long_pause_is_not_a_silence(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(run.time, "monotonic", lambda: now[0])
    s = run.Silence(600.0)
    s.miss("cabal", "x")
    now[0] = 5000.0
    s.miss("cabal", "x")
    assert s.over() is None, "two looks far apart"
    s.miss("cabal", "why it failed")
    assert "cabal is running but gave no usable answer for 5000s (why it failed)" in s.over()
    s.heard("cabal")
    assert s.over() is None


# --- waits and wakes in the run loop (issue 116) ----------------------------------------------

def run_file(rig, suffix):
    until = time.monotonic() + 10
    while not list((rig.state.root / "runs").glob("*.json")) and time.monotonic() < until:
        time.sleep(0.02)
    (p,) = list((rig.state.root / "runs").glob("*.json"))
    return p.with_suffix(suffix)


def wakes(rig):
    return [c for c in rig.calls if c[0] == "dispatch" and "--notify" not in c]


def test_a_ledger_settle_reaches_the_loop_and_the_wait_wakes_the_primus_once(tmp_path, monkeypatch, brief, capsys):
    """The settle of a task the ledger sent lands in the notice file (cabal's command target), is not
    taken for the root's, and fires the declared wait: one wake task on the primus, under the root."""
    rig = Rig(tmp_path, monkeypatch, quiet_s=60.0, waker={"watch_s": 0.05, "batch_s": 600.0})
    rig.settled_rows = [{"task_id": "w1", "agent": "wright-a", "state": "completed"}]

    def script():
        waits_file = run_file(rig, ".waits")
        waits_file.write_text(json.dumps({"id": "wait-1", "tasks": ["w1"], "mode": "any", "settled": [], "prs": [],
                                          "until": "x", "until_ts": time.time() + 3600, "note": "w1 builds the thing"}) + "\n")
        time.sleep(0.5)
        run.append_notice(run_file(rig, ".notices"), "w1", "completed")  # what cabal's command runs
        until = time.monotonic() + 5
        while not wakes(rig) and time.monotonic() < until:
            time.sleep(0.05)
        time.sleep(0.5)  # room for a second (wrong) wake
        run_file(rig, ".finish").write_text("done")

    threading.Thread(target=script, daemon=True).start()
    assert rig.go(brief, safety_s=300.0) == 0
    (d,) = wakes(rig)
    meta = json.loads(d[d.index("--metadata") + 1])
    assert meta == {"ergon_run": rig.record()["run_id"], "ergon_kind": "wake", "cabal_parent_task": "root-1"}
    text = d[-1]
    assert d[-2] == "agent-a" and "task w1 settled" in text and "w1 builds the thing" in text
    assert "- w1 on wright-a: completed" in text
    assert not run_file(rig, ".waits").exists(), "the fired wait was not cleared"
    (logged,) = [json.loads(x) for x in run_file(rig, ".wakes").read_text().splitlines()]
    assert logged["task_id"] == "nudge-1" and logged["settles"] == ["w1"]
    assert "ergon: woke the primus with task nudge-1" in capsys.readouterr().out
    assert rig.record()["outcome"] == "done"  # the ledger's settle was not taken for the root's


def test_a_declared_wait_keeps_the_run_from_going_quiet(tmp_path, monkeypatch, brief):
    """Since issue 116 the primus waits in ergon's loop, not in a scheduled task cabal lists as open, so a
    declared wait must hold the quiet exit off until it is gone."""
    rig = Rig(tmp_path, monkeypatch, quiet_s=0.5, waker={"watch_s": 10.0})
    gone = {}

    def script():
        f = run_file(rig, ".waits")
        f.write_text(json.dumps({"id": "wait-1", "tasks": [], "prs": [], "until": "x",
                                 "until_ts": time.time() + 3600, "note": ""}) + "\n")
        time.sleep(1.5)
        f.unlink()
        gone["at"] = time.monotonic()

    threading.Thread(target=script, daemon=True).start()
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert time.monotonic() - gone["at"] >= 0.5 - 0.1, "the run went quiet while a wait was declared"
    assert wakes(rig) == []


def test_no_wake_once_the_finish_exists_and_late_settles_are_reported(tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch, waker={"watch_s": 0.05, "batch_s": 0.01})
    rig.busy_fn = lambda: time.monotonic() - rig.t0 < 1.0  # the finishing turn is still running

    def script():
        run_file(rig, ".finish").write_text("done")
        run.append_notice(run_file(rig, ".notices"), "late-1", "completed")

    threading.Thread(target=script, daemon=True).start()
    assert rig.go(brief) == 0
    assert wakes(rig) == [], "ergon woke the primus after its finish"
    assert rig.record()["unreported_settles"][0]["task_id"] == "late-1"
    assert "1 settle(s) after the primus's last wake were not reported to it: late-1 completed" in capsys.readouterr().out


def test_the_wake_knobs_are_read_from_the_environment():
    from ergon.config import ConfigError
    w = run.FinishWatch.from_env({"ERGON_RUN_WATCH_S": "5", "ERGON_RUN_PR_POLL_S": "60", "ERGON_RUN_BATCH_S": "90",
                                  "ERGON_RUN_MAX_WAKES_PER_HOUR": "4", "ERGON_RUN_QUIET_S": "100", "ERGON_RUN_UNANSWERED_S": "50"})
    assert w.unanswered_s == 50.0 and run.FinishWatch.from_env({}).unanswered_s == 600.0
    assert (w.watch_s, w.pr_poll_s, w.batch_s, w.max_wakes_per_hour, w.quiet_s) == (5.0, 60.0, 90.0, 4, 100.0)
    d = run.FinishWatch.from_env({})
    assert (d.watch_s, d.pr_poll_s, d.batch_s, d.max_wakes_per_hour) == (30.0, 120.0, 300.0, 12)
    for name, bad in (("ERGON_RUN_WATCH_S", "0"), ("ERGON_RUN_BATCH_S", "soon"), ("ERGON_RUN_MAX_WAKES_PER_HOUR", "0"),
                      ("ERGON_RUN_MAX_WAKES_PER_HOUR", "2.5")):
        with pytest.raises(ConfigError, match=name):
            run.FinishWatch.from_env({name: bad})


# --- the run's budget, by measured spend (issue 109) ----------------------------------------

def test_a_run_whose_tree_has_spent_its_budget_ends_over_budget(tmp_path, monkeypatch, brief, capsys):
    rig = Rig(tmp_path, monkeypatch, quiet_s=60.0)
    rig.tree_budget = 1000
    t_spent = time.monotonic() + 0.8
    rig.open_fn = lambda: ["w1"]  # a worker is still open: the meter refuses its next call
    rig.spend_fn = lambda: {"input_tokens": 900, "output_tokens": 150 if time.monotonic() >= t_spent else 50}
    assert rig.go(brief, safety_s=0.2) == run.EX_OVER_BUDGET
    assert rig.took < 6.0
    rec = rig.record()
    assert rec["outcome"] == "over-budget" and "1050 of 1000" in rec["reason"]
    assert rig.drains == 1  # ended like an over-budget root: drained, then stopped


def test_allowances_do_not_count_only_measured_spend_does(tmp_path, monkeypatch, brief):
    """The tree's spend is under the budget, whatever the tasks were allowed: the run goes on to its finish."""
    rig = Rig(tmp_path, monkeypatch)
    rig.tree_budget = 1000
    rig.spend_fn = lambda: {"input_tokens": 400, "output_tokens": 100}
    rig.open_fn = lambda: ["w1", "w2"]  # say each was given an allowance of 800
    rig.finish_at(0.8)
    assert rig.go(brief, safety_s=0.2) == 0
    assert rig.record()["outcome"] == "done"


# --- resume ----------------------------------------------------------------------------

def resume_rig(tmp_path, monkeypatch, brief, **kw):
    rig = Rig(tmp_path, monkeypatch, **kw)
    sha = run.load_brief(brief).sha256
    rec = {"run_id": "20261207T000000Z-abcd", "set": "t", "brief": str(brief), "brief_sha256": sha, "agent": "agent-a",
           "budget": 1000, "done": {"repo": "/nowhere", "check": "true"}, "root_task_id": "root-1",
           "started_at": "x", "outcome": None}
    run.write_record(run.runs_dir(rig.state) / f"{rec['run_id']}.json", rec)
    return rig


def nudges(rig):
    return [c for c in rig.calls if c[0] == "dispatch"]


def test_a_resumed_completed_root_with_no_finish_and_nothing_open_gets_exactly_one_nudge(tmp_path, monkeypatch, brief):
    rig = resume_rig(tmp_path, monkeypatch, brief, quiet_s=0.8)
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL  # nobody answers the nudge: quiet again, resumable
    (d,) = nudges(rig)
    assert d[-2:] == ("agent-a", run.NUDGE_TEXT) and "--notify" not in d
    meta = json.loads(d[d.index("--metadata") + 1])
    # under the root (issue 109): it is the run's while it works, and its spend is the run's
    assert meta == {"ergon_run": "20261207T000000Z-abcd", "ergon_kind": "nudge", "cabal_parent_task": "root-1"}
    assert rig.record()["nudged"][0]["task_id"] == "nudge-1"
    assert rig.record()["outcome"] is None
    assert not list(run.runs_dir(rig.state).glob("*.tasks"))


def test_a_resumed_run_finds_its_open_tasks_from_the_tree_alone(tmp_path, monkeypatch, brief):
    """Issue 109: a resume reads what of the run is open from the root's tree, with no record of its
    own and no list of the operator's conversations: an open task there holds the nudge back and keeps
    the quiet clock from starting until it ends."""
    rig = resume_rig(tmp_path, monkeypatch, brief, quiet_s=0.5)

    def no_list(*a, **k):
        raise AssertionError("the run's open tasks were read from the conversation list")

    monkeypatch.setattr(work, "conversations", no_list)
    t_open = time.monotonic() + 1.0
    rig.open_fn = lambda: [{"task_id": "timer1", "agent": "agent-a", "state": "scheduled"}] if time.monotonic() < t_open else []
    assert rig.go(brief, safety_s=0.2) == run.EX_TEMPFAIL
    assert rig.took >= 1.0 + 0.5 - 0.1, rig.took
    assert nudges(rig) == []  # the timer was open when the root was read
    assert set(rig.tree_reads) == {"root-1"}
    assert not list(run.runs_dir(rig.state).glob("*.tasks"))


def test_the_nudge_and_the_brief_file_of_a_resume(tmp_path, monkeypatch, brief):
    rig = resume_rig(tmp_path, monkeypatch, brief, quiet_s=0.8)
    runs = run.runs_dir(rig.state)
    kept = runs / "20261207T000000Z-abcd.brief"
    kept.write_text("the brief as dispatched")  # the file in the brief path has changed since; this one is kept
    rig.go(brief, safety_s=0.2)
    assert kept.read_text() == "the brief as dispatched"
    assert "brief tool first" in run.NUDGE_TEXT and "inbox" in run.NUDGE_TEXT
    assert run.NUDGE_TEXT.index("brief") < run.NUDGE_TEXT.index("inbox")


def test_a_resume_writes_a_missing_brief_file_back_at_mode_600(tmp_path, monkeypatch, brief):
    rig = resume_rig(tmp_path, monkeypatch, brief, quiet_s=0.8)
    rig.go(brief, safety_s=0.2)
    f = run.runs_dir(rig.state) / "20261207T000000Z-abcd.brief"
    assert f.read_text() == BRIEF and (f.stat().st_mode & 0o777) == 0o600


def test_no_nudge_when_something_is_open_or_running_or_a_finish_exists(tmp_path, monkeypatch, brief):
    rig = resume_rig(tmp_path, monkeypatch, brief)
    rig.open_fn = lambda: ["w1"]
    rig.finish_at(0.5)
    assert rig.go(brief, safety_s=0.2) == 0  # the finish ends it
    assert nudges(rig) == []

    t2 = tmp_path / "b"
    t2.mkdir()
    b2 = t2 / "b.md"
    b2.write_text(BRIEF)
    rig = resume_rig(t2, monkeypatch, b2, quiet_s=0.5)
    rig.busy_fn = lambda: time.monotonic() - rig.t0 < 0.7
    rig.go(b2, safety_s=0.2)
    assert nudges(rig) == []


def test_no_nudge_when_the_root_has_not_completed(tmp_path, monkeypatch, brief):
    rig = resume_rig(tmp_path, monkeypatch, brief, root="FAILED")
    assert rig.go(brief) == run.EX_FAILED
    assert nudges(rig) == []


# --- what the default reads do ------------------------------------------------------------

def test_the_open_list_is_the_trees_less_the_tasks_that_ask():
    body = {"open": [{"task_id": "w", "state": "working"}, {"task_id": "s", "state": "scheduled"},
                     {"task_id": "n", "state": "submitted"}, {"task_id": "q", "state": "input-required"}, "junk"]}
    assert run.open_in_tree(body) == ["w", "s", "n"]
    assert run.open_in_tree({}) == []


def test_in_run_is_the_root_and_its_tree():
    rows = [{"task_id": "root-1"}, {"task_id": "q-mine"}, {"task_id": "q-theirs"}, {"task_id": "q-deep"}]
    tree = lambda st, root: {"open": [{"task_id": "q-mine", "state": "input-required"}],  # noqa: E731
                             "descendants": [{"task_id": "q-mine"}, {"task_id": "q-deep", "state": "input-required"},
                                             {"task_id": "failed-1", "state": "failed"}]}
    assert run.in_run(tree, None, rows, "root-1") == [rows[0], rows[1], rows[3]]
    assert run.tree_members(tree(None, "root-1")) == {"q-mine", "q-deep", "failed-1"}


def test_in_run_keeps_every_question_when_the_tree_cannot_be_read():
    def tree(st, root):
        raise work.Unknown("cabal down")

    rows = [{"task_id": "a"}, {"task_id": "b"}]
    assert run.in_run(tree, None, rows, "root-1") == rows


def test_the_tree_is_read_from_cabals_admin_route(monkeypatch):
    seen = []
    monkeypatch.setattr(work, "_call", lambda state, method, path, body=None, what="": seen.append((method, path, what)) or {})
    work.tree(None, "root/1")
    assert seen == [("GET", "/admin/tasks/root%2F1/tree?all=true",
                     "task-tree route (GET /admin/tasks/{id}/tree?all=true, cabal 0.7.1)")]


def test_tree_over_budget_compares_input_and_output_with_the_root_budget():
    assert run.tree_over_budget({"root_budget": None, "spend": {"input_tokens": 10**9}}) is None
    assert run.tree_over_budget({"root_budget": 100, "spend": {"input_tokens": 60, "output_tokens": 39,
                                                               "cache_read_tokens": 10**6}}) is None
    assert "100 of 100" in run.tree_over_budget({"root_budget": 100, "spend": {"input_tokens": 60, "output_tokens": 40}})
    assert run.tree_over_budget({"root_budget": 100}) is None
    assert run.tree_over_budget({"root_budget": True, "spend": {"input_tokens": 5}}) is None


def test_busy_reads_cabals_running_list_for_the_primus_only(monkeypatch):
    monkeypatch.setattr(work, "running", lambda state: {"tasks": [{"target_agent": "wright-a", "task_id": "1"}]})
    assert run.default_busy(None, "primus") is False
    monkeypatch.setattr(work, "running", lambda state: {"tasks": [{"target_agent": "primus", "task_id": "2"}]})
    assert run.default_busy(None, "primus") is True


def test_the_wake_guard_reads_ergons_last_wake_only():
    """Issue 116: cabal queues no settle notice for the primus any more, so the finish waits only for a
    wake ergon itself dispatched. No wake: nothing to wait for, and cabal is not asked."""
    asked = []

    def cbl(*args, timeout=30):
        asked.append(args)
        return json.dumps({"id": args[1], "status": {"state": states[args[1]]}})

    states = {"wake-1": "TASK_STATE_WORKING", "wake-2": "TASK_STATE_COMPLETED", "wake-3": "TASK_STATE_SUBMITTED"}
    assert run.default_wake_open(cbl, "primus", None) is False and asked == []
    assert run.default_wake_open(cbl, "primus", "wake-1") is True
    assert run.default_wake_open(cbl, "primus", "wake-2") is False
    assert run.default_wake_open(cbl, "primus", "wake-3") is True
    assert asked[0] == ("task", "wake-1", "--raw", "--target", "primus")

    def broken(*args, timeout=30):
        return "not json"

    with pytest.raises(work.Unknown):
        run.default_wake_open(broken, "primus", "wake-1")


# --- the environment and the seat ------------------------------------------------------------

def test_the_primus_is_given_the_finish_file_and_the_quiet_time_is_read_from_the_environment(tmp_path, monkeypatch):
    seat = run.Seat("primus", "r1", tmp_path / "r1.root", None, tmp_path / "r1.finish")

    class Base:
        def __init__(self):
            self.state = StateDir("t", root=tmp_path / "home")
            self.state.cabal_home.mkdir(parents=True)
            (self.state.cabal_home / "token").write_text("tok")
            self.seat = seat

    from ergon.config import ConfigError
    suite = type("S", (run.RunSuiteMixin, Base), {})()
    monkeypatch.setattr(run, "uses_ledger", lambda a: True)
    assert suite.seat_env(SimpleNamespace(name="primus"))["ERGON_FINISH_FILE"] == str(tmp_path / "r1.finish")
    assert run.quiet_s_from_env({}) == 1800.0 and run.quiet_s_from_env({"ERGON_RUN_QUIET_S": "90"}) == 90.0
    for bad in ("soon", "0", "-5", "inf", "nan"):
        with pytest.raises(ConfigError, match="ERGON_RUN_QUIET_S"):
            run.quiet_s_from_env({"ERGON_RUN_QUIET_S": bad})


# --- the primus's questions in the run loop (issue 116, part 2) -------------------------------------

def _ask_row(rig, qid="q-1", text="which db?", deadline_in=3600.0):
    from ergon import asks
    now = time.time()
    asks.append_line(run_file(rig, ".asks"), {"id": qid, "event": "asked", "text": text, "for_whom": "operator",
                                              "at": now, "deadline": now + deadline_in})


def _ask_rig(tmp_path, monkeypatch, **kw):
    from ergon.config import RunConfig
    rig = Rig(tmp_path, monkeypatch, waker={"watch_s": 0.05, "batch_s": 600.0}, **kw)
    rig.set.run = RunConfig(ask_command=("notify", "{id}", "{question}"))
    rig.ran = []
    rig.watch.ask_run = lambda argv, timeout: rig.ran.append(argv) or 0
    return rig


def test_a_question_is_delivered_answered_and_wakes_the_primus_in_the_loop(tmp_path, monkeypatch, brief):
    from ergon import asks
    rig = _ask_rig(tmp_path, monkeypatch)

    def script():
        _ask_row(rig)
        time.sleep(0.5)
        asks.append_line(run_file(rig, ".answers"), {"id": "q-1", "text": "sqlite", "at": time.time(), "by": "rich"})
        rig.finish_at(0.6)

    threading.Thread(target=script, daemon=True).start()
    assert rig.go(brief) == 0
    assert rig.ran == [["notify", "q-1", "which db?"]]
    (wake,) = wakes(rig)
    assert "the operator answered question q-1: sqlite" in wake[-1]
    events = [json.loads(x)["event"] for x in run_file(rig, ".asks").read_text().splitlines()]
    assert events == ["asked", "delivered", "answered"]


def test_a_question_still_open_when_the_run_ends_is_withdrawn_and_listed_in_the_report(tmp_path, monkeypatch, brief, capsys):
    rig = _ask_rig(tmp_path, monkeypatch)

    def script():
        _ask_row(rig)
        rig.finish_at(0.8)

    threading.Thread(target=script, daemon=True).start()
    assert rig.go(brief) == 0
    events = [json.loads(x)["event"] for x in run_file(rig, ".asks").read_text().splitlines()]
    assert events == ["asked", "delivered", "withdrawn"]
    assert "ergon: question q-1 for operator was withdrawn unanswered: which db?" in capsys.readouterr().out
    assert wakes(rig) == []


def test_the_ask_deadline_reaches_the_ledger_in_askconf_from_the_set_or_the_env_override(tmp_path, monkeypatch, brief):
    from ergon import asks
    from ergon.config import RunConfig
    rig = _ask_rig(tmp_path, monkeypatch)
    rig.set.run = RunConfig(ask_deadline_h=2)
    rig.finish_at(0.3)
    assert rig.go(brief) == 0
    assert asks.read_deadline_s(run_file(rig, ".askconf")) == 7200
    two = _ask_rig(tmp_path / "two", monkeypatch)
    two.watch.ask_deadline_s = 90.0
    two.finish_at(0.3)
    assert two.go(brief) == 0
    assert asks.read_deadline_s(run_file(two, ".askconf")) == 90


def test_the_ask_knobs_are_read_from_the_environment():
    w = run.FinishWatch.from_env({"ERGON_RUN_ASK_DEADLINE_S": "120", "ERGON_RUN_ASK_RETRY_S": "5"})
    assert (w.ask_deadline_s, w.ask_retry_s) == (120.0, 5.0)
    d = run.FinishWatch.from_env({})
    assert (d.ask_deadline_s, d.ask_retry_s) == (None, 60.0)
