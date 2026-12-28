"""`ergon run` (issue 48a): the brief, the run record, the outcome codes and the done-check.

The set's children are real processes (tests/fakechild.py). cabal is a scripted `cbl`; the
notice cabal's subscription would run is the real `python -m ergon.run notice` entry."""
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergon import run, work
from ergon.cli import run_up
from ergon.config import ConfigError, parse_brief
from ergon.state import StateDir
from ergon.supervisor import ChildFailed, ChildSpec, Supervisor

FAKECHILD = str(Path(__file__).with_name("fakechild.py"))

BRIEF = """+++
agent = "agent-a"
budget = 1234567
[done]
repo = "{repo}"
check = '''test -f ok.txt && echo "fine"'''
+++
Build the thing.
Then stop.
"""


def write_brief(path: Path, repo: str = "/nowhere", text: str = BRIEF) -> Path:
    path.write_text(text.format(repo=repo))
    return path


# --- the brief ---------------------------------------------------------------------------

def test_brief_parses_and_keeps_the_check_exactly():
    b = parse_brief(BRIEF.format(repo="~/r").encode())
    assert (b.agent, b.budget) == ("agent-a", 1234567)
    assert b.done_check == '''test -f ok.txt && echo "fine"'''
    assert b.done_repo == Path("~/r").expanduser()
    assert b.body == "Build the thing.\nThen stop."
    assert len(b.sha256) == 64


@pytest.mark.parametrize("text, why", [
    ("agent = 'a'\n", "must start with"),
    ("+++\nagent = 'a'\n", "no closing"),
    ("+++\nagent = \n+++\nbody", "valid TOML"),
    ("+++\nbudget = 5\n[done]\nrepo='r'\ncheck='c'\n+++\nbody", "`agent`"),
    ("+++\nagent='a'\nbudget = 0\n[done]\nrepo='r'\ncheck='c'\n+++\nbody", "positive integer"),
    ("+++\nagent='a'\nbudget = true\n[done]\nrepo='r'\ncheck='c'\n+++\nbody", "positive integer"),
    ("+++\nagent='a'\nbudget = 5\n+++\nbody", "[done]"),
    ("+++\nagent='a'\nbudget = 5\n[done]\nrepo='r'\ncheck='  '\n+++\nbody", "done.check"),
    ("+++\nagent='a'\nbudget = 5\n[done]\ncheck='c'\n+++\nbody", "done.repo"),
    ("+++\nagent='a'\nbudget = 5\nmodel='x'\n[done]\nrepo='r'\ncheck='c'\n+++\nbody", "unknown header"),
    ("+++\nagent='a'\nbudget = 5\n[done]\nrepo='r'\ncheck='c'\nwhen='x'\n+++\nbody", "unknown [done]"),
    ("+++\nagent='a'\nbudget = 5\n[done]\nrepo='r'\ncheck='c'\n+++\n\n", "no body"),
])
def test_a_bad_brief_is_refused(text, why):
    with pytest.raises(ConfigError, match=why.replace("[", r"\[").replace("]", r"\]")):
        parse_brief(text.encode())


# --- the notice --------------------------------------------------------------------------

def test_notice_entry_appends_a_normalised_line_and_reader_takes_whole_lines(tmp_path):
    f = tmp_path / "n"
    r = subprocess.run([sys.executable, "-m", "ergon.run", "notice", str(f), "t1", "TASK_STATE_INPUT_REQUIRED"])
    assert r.returncode == 0
    with open(f, "ab") as fh:
        fh.write(b'{"task_id": "t2", "sta')  # a partial line, not yet whole
    n = run.Notices(f)
    rows = n.new()
    assert [(x["task_id"], x["state"]) for x in rows] == [("t1", "input-required")]
    with open(f, "ab") as fh:
        fh.write(b'te": "completed"}\nnot json\n')
    assert [x["task_id"] for x in n.new()] == ["t2"]


def test_the_notice_command_is_added_to_identity_toml(tmp_path):
    class Base:
        def write_identity(self):
            p = tmp_path / "identity.toml"
            p.write_text("[cabal]\nport = 1\n")
            return p

    suite = run.make_suite_class(Base)
    s = suite.__new__(suite)
    s.notice_file = tmp_path / "x.notices"
    text = s.write_identity().read_text()
    import tomllib
    cmd = tomllib.loads(text)["notify"]["commands"][run.NOTIFY_NAME]
    assert cmd[1:4] == ["-m", "ergon.run", "notice"] and cmd[-2:] == ["{task_id}", "{state}"]
    assert cmd[4] == str(tmp_path / "x.notices")


# --- the run ------------------------------------------------------------------------------

def task_json(state: str, text: str = "", metadata: dict | None = None) -> str:
    msg = {"message": {"parts": [{"kind": "text", "text": text}]}} if text else {}
    return json.dumps({"id": "root-1", "status": {"state": f"TASK_STATE_{state}", **msg}, **({"metadata": metadata} if metadata else {})})


class Harness:
    """A scripted cabal and a real child, for `execute`."""

    def __init__(self, tmp_path, state_name, reply_text="", after=None):
        self.tmp = tmp_path
        self.state = StateDir("t", root=tmp_path / "home")
        self.sup = Supervisor(self.state)
        self.calls: list[tuple[str, ...]] = []
        self.pids: list[int] = []
        self.root_state, self.reply_text = state_name, reply_text
        self.drains = 0
        self.checks: list[tuple[Path, str]] = []
        self.on_drain = after
        self.open: list[dict] = []  # what cabal lists as input-required before the root is dispatched
        self.in_tree: set[str] = set()  # task ids cabal's tree lists as open under the root (issue 109)
        self.tree_error: Exception | None = None  # the tree route can't be read
        self.root_meta: dict | None = None  # the root's metadata as GetTask shows it
        self.task_errors: dict = {}  # task id -> the error `cbl task` raises for it
        self.open_later: list[dict] = []  # ... and once it has been (a descendant asked)
        self.set = SimpleNamespace(name="t", agents=[SimpleNamespace(name="agent-a")])
        h = self

        class FakeSuite:
            def __init__(self, s, state, sup, notice_file):
                self.sup, self.notice_file = sup, notice_file

            def up(self):
                r = self.sup.start(ChildSpec("agent-a", [sys.executable, FAKECHILD, "hang"], dict(os.environ)))
                h.pids.append(r.proc.pid)

            def cbl(self, *args, timeout=30):
                h.calls.append(args)
                if args[0] == "dispatch":
                    # What cabal's subscription does once the task settles.
                    subprocess.Popen([sys.executable, "-c",
                                      f"import time; time.sleep(0.4); import sys; sys.argv=['x','notice',{str(self.notice_file)!r},'root-1','TASK_STATE_{h.root_state}']; "
                                      "from ergon.run import main; main(sys.argv)"])
                    return json.dumps({"id": "root-1", "status": {"state": "TASK_STATE_WORKING"}})
                if args[0] == "task" and args[1] in h.task_errors:
                    raise h.task_errors[args[1]]
                if args[0] == "task":
                    return task_json(h.root_state, h.reply_text, h.root_meta)
                if args[:2] == ("review", "list"):
                    return json.dumps({"runs": [{"repo": "o/r", "pr": 7, "state": "approved"}]})
                if args[:2] == ("tasks", "--scheduled"):
                    return json.dumps({"tasks": [{}]})
                if args[0] == "tasks":
                    return json.dumps({"tasks": []})
                raise AssertionError(args)

        self.suite_class = FakeSuite

    def drain(self, state):
        self.drains += 1
        if self.on_drain:
            self.on_drain()

    def check(self, passes=True):
        def fn(repo, text, env=()):
            self.checks.append((repo, text))
            return run.CheckResult(passes, "" if passes else "it printed nothing good")
        return fn

    def go(self, brief_path, check=None):
        return run.execute(self.set, self.state, brief_path, self.sup, run_up, self.suite_class,
                           drain=self.drain, check=check or self.check(), safety_s=60,
                           questions=self.questions, watch=run.FinishWatch(tree=self.tree))

    def tree(self, state, root_id):
        """GET /admin/tasks/<root>/tree: the questions asked under the root are open in it."""
        assert root_id == "root-1"
        if self.tree_error is not None:
            raise self.tree_error
        rows = [{"task_id": t, "agent": "w", "state": "input-required"} for t in self.in_tree]
        return {"root_id": root_id, "open": rows, "descendants": rows}

    def questions(self, state):
        if isinstance(self.open, Exception):
            raise self.open
        return list(self.open_later if any(c[0] == "dispatch" for c in self.calls) else self.open)

    def record(self):
        (p,) = list((self.state.root / "runs").glob("*.json"))
        return json.loads(p.read_text())


def children_gone(h: Harness) -> bool:
    for pid in h.pids:
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            pass
    return h.state.holders() == []


@pytest.mark.parametrize("root, text, code, outcome", [
    ("FAILED", "the model said no", run.EX_FAILED, "failed"),
    ("CANCELED", "", run.EX_CANCELLED, "cancelled"),
    ("FAILED", "Token budget exhausted for root task", run.EX_OVER_BUDGET, "over-budget"),
    ("FAILED", "LLM unavailable: task 'r1': need 50000 tokens, only 120 remaining", run.EX_OVER_BUDGET, "over-budget"),
    ("FAILED", "task 'r1': a worker needs 9 tokens, only 3 left for the fan-out", run.EX_OVER_BUDGET, "over-budget"),
    ("FAILED", "cabal meter: root task 'root-1' has spent its token budget (1000 of 1000 input + output tokens)",
     run.EX_OVER_BUDGET, "over-budget"),
    ("REJECTED", "no", run.EX_FAILED, "failed"),
    ("AUTH_REQUIRED", "", run.EX_FAILED, "failed"),
    ("INPUT_REQUIRED", "which database?", run.EX_TEMPFAIL, "input-required"),
])
def test_each_stop_has_its_own_code_and_never_runs_the_check(tmp_path, capsys, root, text, code, outcome):
    h = Harness(tmp_path, root, text)
    assert h.go(write_brief(tmp_path / "b.md")) == code
    assert h.checks == [], "the done-check ran for a root that did not complete"
    rec = h.record()
    assert rec["outcome"] == outcome and rec["exit_code"] == code and rec["root_task_id"] == "root-1"
    assert h.drains == 1
    assert children_gone(h)
    out = capsys.readouterr()
    if code != run.EX_TEMPFAIL:
        assert "done" not in out.out.split("report")[0]
    if outcome == "input-required":
        assert "open questions" in out.err
    assert "ergon: report, from cabal's state" in out.out
    assert "approved: o/r#7" in out.out
    assert "1 task(s) scheduled" in out.out


def test_a_completed_root_with_a_passing_check_exits_0_and_runs_the_exact_text(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED", "ALL DONE, trust me")
    assert h.go(write_brief(tmp_path / "b.md", repo=str(tmp_path))) == 0
    assert h.checks == [(tmp_path, '''test -f ok.txt && echo "fine"''')]
    rec = h.record()
    assert rec["outcome"] == "done" and rec["exit_code"] == 0
    assert rec["done"]["check"] == '''test -f ok.txt && echo "fine"'''
    assert len(rec["brief_sha256"]) == 64 and rec["started_at"] and rec["finished_at"]
    assert "ALL DONE" not in capsys.readouterr().out, "the agent's reply was printed as the answer"
    assert children_gone(h)


def test_a_completed_root_whose_check_fails_exits_nonzero(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED", "ALL DONE")
    code = h.go(write_brief(tmp_path / "b.md"), check=h.check(passes=False))
    assert code == run.EX_CHECK_FAILED != 0
    assert h.record()["outcome"] == "check-failed"
    err = capsys.readouterr().err
    assert "it printed nothing good" in err and "ALL DONE" not in err


def test_a_failed_root_does_not_print_its_reply_as_the_answer(tmp_path, capsys):
    h = Harness(tmp_path, "FAILED", "Here is the answer: 42")
    h.go(write_brief(tmp_path / "b.md"))
    assert "Here is the answer" not in capsys.readouterr().out  # not "42": the run id carries the UTC time, e.g. T042259


def test_the_root_is_dispatched_detached_with_the_budget_and_a_notify_subscription(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.go(write_brief(tmp_path / "b.md"))
    (d,) = [c for c in h.calls if c[0] == "dispatch"]
    assert d[1:3] == ("--detach", "--raw")
    assert d[d.index("--notify") + 1] == "command:ergon-run"
    meta = json.loads(d[d.index("--metadata") + 1])
    assert meta["cabal_root_budget"] == 1234567  # the whole tree's budget, which cabal's meter holds it to (issue 109)
    assert "cabal_token_budget" not in meta and "cabal_parent_task" not in meta  # a root: no parent
    assert d[-3:] == ("--", "agent-a", "Build the thing.\nThen stop.")


def test_a_root_that_failed_with_reason_code_702_is_over_budget_whatever_its_words(tmp_path):
    h = Harness(tmp_path, "FAILED", "the agent stopped")
    h.root_meta = {"cabalReasonCode": 702, "cabalReasonMessage": "refused by the meter"}
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_OVER_BUDGET
    assert h.record()["outcome"] == "over-budget"


def test_reason_code_702_classifies_as_over_budget_and_others_do_not():
    assert run.classify(run.Root("failed", "", 702))[:2] == ("over-budget", run.EX_OVER_BUDGET)
    assert "702" in run.classify(run.Root("failed", "", 702))[2]
    assert run.classify(run.Root("failed", "it broke", 701))[:2] == ("failed", run.EX_FAILED)
    assert run.parse_task({"status": {"state": "TASK_STATE_FAILED"}, "metadata": {"cabalReasonCode": 702}}).reason_code == 702
    assert run.parse_task({"status": {"state": "TASK_STATE_FAILED"}, "metadata": {"cabal_reason_code": "702"}}).reason_code == 702
    assert run.parse_task({"status": {"state": "TASK_STATE_FAILED"}, "metadata": {"cabalReasonCode": "x"}}).reason_code is None
    assert run.parse_task({"status": {"state": "TASK_STATE_FAILED"}}).reason_code is None


def test_no_polling_a_settled_root_is_read_once_after_its_notice(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.go(write_brief(tmp_path / "b.md"))
    assert len([c for c in h.calls if c[0] == "task"]) == 1


@pytest.mark.parametrize("tamper", ["record", "brief"])
def test_a_check_that_differs_between_record_and_brief_is_refused(tmp_path, tamper, capsys):
    brief = write_brief(tmp_path / "b.md")
    h = Harness(tmp_path, "COMPLETED")

    def edit():
        if tamper == "record":
            (p,) = list((h.state.root / "runs").glob("*.json"))
            rec = json.loads(p.read_text())
            rec["done"]["check"] = "true"
            p.write_text(json.dumps(rec))
        else:
            brief.write_text(brief.read_text().replace("test -f ok.txt", "true"))

    h.on_drain = edit
    assert h.go(brief) == run.EX_RECORD_REFUSED
    assert h.checks == [], "a check whose text differs from the brief's was run"
    assert h.record()["outcome"] == "refused"
    assert "differs from the brief's" in capsys.readouterr().err


def test_the_agent_must_be_in_the_set(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    b = tmp_path / "b.md"
    b.write_text(BRIEF.format(repo="/x").replace('"agent-a"', '"nobody"'))
    with pytest.raises(ConfigError, match="not in set"):
        h.go(b)


def test_the_operator_stopping_the_run_before_the_root_settles_is_its_own_outcome(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.root_state = "WORKING"  # the notice says working: never terminal, so the run keeps waiting
    import signal
    import threading
    threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_STOPPED
    assert h.checks == [] and h.record()["outcome"] == "stopped"
    assert children_gone(h)


def test_the_operator_stopping_the_run_during_startup_is_a_stop_not_a_failure(tmp_path):
    import signal
    h = Harness(tmp_path, "COMPLETED")
    real_up = h.suite_class.up

    def slow_up(self):
        real_up(self)
        os.kill(os.getpid(), signal.SIGTERM)  # the operator's stop lands while the set is starting
        time.sleep(5)

    h.suite_class.up = slow_up
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_STOPPED == 130
    rec = h.record()
    assert rec["outcome"] == "stopped" and "during startup" in rec["reason"]
    assert h.checks == [] and h.calls == [] and children_gone(h)


def test_a_stop_during_the_drain_ends_as_stopped_and_never_runs_the_check(tmp_path):
    import signal
    h = Harness(tmp_path, "COMPLETED", after=lambda: os.kill(os.getpid(), signal.SIGTERM))
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_STOPPED == 130
    rec = h.record()
    assert rec["outcome"] == "stopped" and rec["exit_code"] == 130 and "before the done-check" in rec["reason"]
    assert h.drains == 1 and h.checks == [] and children_gone(h)


def test_a_stop_during_child_shutdown_ends_as_stopped_and_never_runs_the_check(tmp_path):
    import signal
    h = Harness(tmp_path, "COMPLETED")
    real_stop_all = h.sup.stop_all

    def stop_all(*a, **kw):
        os.kill(os.getpid(), signal.SIGTERM)  # the operator's stop lands while the children are stopping
        return real_stop_all(*a, **kw)

    h.sup.stop_all = stop_all
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_STOPPED
    assert h.record()["outcome"] == "stopped" and h.checks == [] and children_gone(h)


def test_a_child_that_dies_ends_the_run_nonzero_and_stops_the_rest(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    real_cbl = h.suite_class.cbl

    def dispatch_then_kill(self, *a, **kw):
        out = real_cbl(self, *a, **kw)
        if a[0] == "dispatch":
            os.kill(h.pids[0], 9)
        return out

    h.suite_class.cbl = dispatch_then_kill
    code = h.go(write_brief(tmp_path / "b.md"))
    assert code != 0 and h.checks == []
    assert h.record()["outcome"] == "failed"


def test_a_dispatch_that_cbl_refuses_fails_the_run(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    from ergon.supervisor import ChildFailed

    def boom(self, *a, **kw):
        raise ChildFailed("cbl dispatch", "failed with code 1", [], 1)

    h.suite_class.cbl = boom
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    assert children_gone(h)


# --- open questions (issue 48b) -----------------------------------------------------------

def ask(task_id="child-9", asker="agent-b", target="operator", text="which database?"):
    return {"task_id": task_id, "target_agent": asker, "caller_agent": target, "state": "input-required",
            "result_snippet": text}


def test_a_descendant_that_ends_input_required_exits_75_and_lists_the_question(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED", "all done")
    h.open_later = [ask(), ask("child-10", "agent-c", "agent:legatus", "merge or rebase?")]
    h.in_tree = {"child-9", "child-10"}
    marker = h.state.cabal_home / "cabal.db"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("kept")
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_TEMPFAIL
    assert h.checks == [], "the done-check ran with a question open"
    out = capsys.readouterr()
    assert "child-9: asked by agent-b, for operator: which database?" in out.out
    assert "child-10: asked by agent-c, for agent:legatus: merge or rebase?" in out.out
    assert "--answer" in out.out and "input-required" in out.err
    rec = h.record()
    assert rec["outcome"] == "input-required" and rec["exit_code"] == 75
    assert marker.read_text() == "kept", "the cabal home was removed"
    assert children_gone(h)


def test_a_second_run_lists_the_questions_and_dispatches_nothing(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED")
    h.open = [ask()]
    code = h.go(write_brief(tmp_path / "b.md"))
    assert code == run.EX_TEMPFAIL
    assert [c for c in h.calls if c[0] == "dispatch"] == [], "new work was dispatched past an open question"
    assert h.drains == 0 and h.checks == []
    out = capsys.readouterr()
    assert "child-9: asked by agent-b, for operator" in out.out
    assert "unanswered" in out.err
    assert h.record()["root_task_id"] is None
    assert children_gone(h)


def test_the_printed_way_to_answer_brings_the_set_up_first(tmp_path, capsys):
    """cbl's --answer is a call to the running cabal, and an answered task whose agent is down fails
    when cabal starts it, so the instruction must start with `ergon up` and end with `ergon down`."""
    h = Harness(tmp_path, "COMPLETED")
    h.open = [ask()]
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_TEMPFAIL
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("ergon:   ")]
    assert len(lines) == 4
    steps = [ln.split("`")[1] for ln in lines]
    assert steps[0].startswith("ergon up ")
    assert steps[1].startswith("ergon cbl --set ") and "--answer" in steps[1]
    assert "--wait" in steps[2]
    assert steps[3].startswith("ergon down --set ")
    assert run.question_lines([], "x") == []


def test_unsupported_names_the_route_that_was_called(tmp_path):
    """A 404 on the questions list must not say the running-tasks list is missing."""
    import urllib.error

    from ergon import work
    from ergon.state import StateDir

    st = StateDir("s", root=tmp_path)
    (st.cabal_home).mkdir(parents=True)
    (st.cabal_home / "identity.toml").write_text("port = 1\n")
    (st.cabal_home / "token").write_text("t")

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)

    import unittest.mock as m
    with m.patch("urllib.request.urlopen", boom):
        with pytest.raises(work.Unsupported, match="open-questions list") as e:
            work.input_required(st)
        assert "running-tasks" not in str(e.value)
        with pytest.raises(work.Unsupported, match="running-tasks list"):
            work.running(st)
        with pytest.raises(work.Unsupported, match="scheduled-tasks list"):
            work.scheduled(st)


def test_after_the_answer_schedules_the_task_the_run_proceeds(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.open = [ask()]
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_TEMPFAIL
    h.open = []  # `cbl task --answer` made the task scheduled; it no longer lists as input-required
    for p in (h.state.root / "runs").glob("*"):
        p.unlink()
    assert h.go(write_brief(tmp_path / "b.md", repo=str(tmp_path))) == 0
    assert len([c for c in h.calls if c[0] == "dispatch"]) == 1


def test_an_unreadable_question_list_never_counts_as_none(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.open = work_unknown = __import__("ergon.work", fromlist=["Unknown"]).Unknown("no cabal")
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    assert [c for c in h.calls if c[0] == "dispatch"] == []
    # And after the root completed: the questions can't be read, so it isn't done.
    h2 = Harness(tmp_path / "two", "COMPLETED")
    (tmp_path / "two").mkdir()
    calls = iter([[], work_unknown])

    def flaky(state):
        v = next(calls)
        if isinstance(v, Exception):
            raise v
        return v

    h2.questions = flaky
    assert h2.go(write_brief(tmp_path / "two" / "b.md")) == run.EX_FAILED
    assert h2.checks == []


def test_a_failed_root_still_lists_its_open_questions(tmp_path, capsys):
    h = Harness(tmp_path, "FAILED", "boom")
    h.open_later = [ask()]
    h.in_tree = {"child-9"}
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    assert "child-9" in capsys.readouterr().out


def test_a_question_from_unrelated_work_in_the_set_does_not_end_the_run(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED", "all done")
    h.open_later = [ask("other-1"), ask("other-2"), ask("other-3")]  # none of them under this run's root
    assert h.go(write_brief(tmp_path / "b.md", repo=str(tmp_path))) == 0
    assert len(h.checks) == 1
    assert "other-1" not in capsys.readouterr().out


def test_the_runs_own_question_ends_it_beside_an_unrelated_one(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED", "all done")
    h.open_later = [ask("other-1"), ask("mine-1")]
    h.in_tree = {"mine-1"}
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_TEMPFAIL
    out = capsys.readouterr()
    assert "mine-1" in out.out and "other-1" not in out.out
    assert "1 task(s) of this run" in out.err


def test_a_question_counts_as_the_runs_when_the_tree_cannot_be_read(tmp_path):
    h = Harness(tmp_path, "COMPLETED", "all done")
    h.open_later = [ask("odd-1")]
    h.tree_error = work.Unknown("cabal answered 500 to GET /admin/tasks/root-1/tree")
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_TEMPFAIL


def test_the_root_is_dispatched_with_the_run_tag(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    h.go(write_brief(tmp_path / "b.md", repo=str(tmp_path)))
    (d,) = [c for c in h.calls if c[0] == "dispatch"]
    assert json.loads(d[d.index("--metadata") + 1])["ergon_run"] == h.record()["run_id"]


def test_the_list_is_cabals_input_required_conversations_and_a_cut_list_is_unknown(tmp_path, monkeypatch):
    from ergon import work
    seen = []

    def fake(state, method, path, body=None, **kw):
        seen.append(path)
        return {"conversations": [ask(f"t{i}") for i in range(3)]}

    monkeypatch.setattr(work, "_call", fake)
    assert len(work.input_required(None, limit=5)) == 3
    assert "state=input-required" in seen[0]
    with pytest.raises(work.Unknown, match="cut short"):
        work.input_required(None, limit=3)


# --- the done-check, for real -------------------------------------------------------------

def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    mine = tmp_path / "mine"
    git(tmp_path, "clone", "-q", str(origin), str(mine))
    (mine / "ok.txt").write_text("x")
    git(mine, "add", ".")
    git(mine, "commit", "-q", "-m", "one")
    git(mine, "push", "-q", "origin", "HEAD:main")
    git(mine, "fetch", "-q")
    git(mine, "remote", "set-head", "origin", "main")
    return origin, mine


def test_the_check_runs_at_the_default_branch_after_a_fetch_not_at_a_workers_branch(repos, tmp_path):
    origin, mine = repos
    # A worker's branch: checked out in the repo, with a file the default branch lacks.
    git(mine, "checkout", "-q", "-b", "worker")
    (mine / "branch-only.txt").write_text("x")
    git(mine, "add", ".")
    git(mine, "commit", "-q", "-m", "worker")
    assert run.run_done_check(mine, "test ! -f branch-only.txt && test -f ok.txt").passed
    assert not run.run_done_check(mine, "test -f branch-only.txt").passed
    # Merged work lands on origin through another clone; the check must fetch to see it.
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "merged.txt").write_text("x")
    git(other, "add", ".")
    git(other, "commit", "-q", "-m", "merged")
    git(other, "push", "-q", "origin", "HEAD:main")
    assert run.run_done_check(mine, "test -f merged.txt").passed
    assert subprocess.run(["git", "-C", str(mine), "worktree", "list"], capture_output=True, text=True
                          ).stdout.count("\n") == 1, "the check's checkout was left behind"


def test_a_failing_check_reports_its_output_and_a_hung_one_is_killed(repos):
    _, mine = repos
    r = run.run_done_check(mine, "echo nope; exit 3")
    assert not r.passed and "exited 3" in r.detail and "nope" in r.detail
    t = time.monotonic()
    r = run.run_done_check(mine, "sleep 30", timeout_s=1)
    assert not r.passed and "killed" in r.detail and time.monotonic() - t < 10


def test_the_check_cannot_pass_when_there_is_no_repo_or_no_fetch(tmp_path):
    assert not run.run_done_check(tmp_path / "nope", "true").passed
    lone = tmp_path / "lone"
    git(tmp_path, "init", "-q", str(lone))
    assert not run.run_done_check(lone, "true").passed  # no origin to fetch


def test_a_stop_during_the_done_check_kills_the_check_and_finalises_the_record(repos, tmp_path):
    import signal
    import threading
    _, mine = repos
    marker = tmp_path / "survived"
    h = Harness(tmp_path, "COMPLETED")
    seen = {}

    def slow_check(repo, text, env=()):
        threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        t = time.monotonic()
        try:
            return run.run_done_check(mine, f"sleep 5; echo x > {marker}")
        finally:
            seen["took"] = time.monotonic() - t

    assert h.go(write_brief(tmp_path / "b.md"), check=slow_check) == run.EX_STOPPED == 130
    rec = h.record()
    assert rec["outcome"] == "stopped" and rec["exit_code"] == 130 and rec["finished_at"]
    assert "done-check" in rec["reason"] and seen["took"] < 4
    time.sleep(5)
    assert not marker.exists(), "the check outlived the stop"
    assert subprocess.run(["git", "-C", str(mine), "worktree", "list"], capture_output=True, text=True
                          ).stdout.count("\n") == 1, "the check's checkout was left behind"
    assert signal.getsignal(signal.SIGTERM) is not None and children_gone(h)


@pytest.mark.parametrize("exc", [ConfigError("no cabal binary on PATH"), subprocess.TimeoutExpired("cbl", 30)])
def test_an_error_out_of_run_up_still_finalises_the_record_as_failed(tmp_path, capsys, exc):
    h = Harness(tmp_path, "COMPLETED")

    def boom(self):
        raise exc

    h.suite_class.up = boom
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    rec = h.record()
    assert rec["outcome"] == "failed" and rec["exit_code"] == 1 and rec["finished_at"]
    assert str(exc) in rec["reason"] and h.checks == []


def test_a_dispatch_that_times_out_fails_the_run(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    real = h.suite_class.cbl

    def cbl(self, *args, timeout=30):
        if args[0] == "dispatch":
            raise subprocess.TimeoutExpired("cbl", 30)
        return real(self, *args, timeout=timeout)

    h.suite_class.cbl = cbl
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    rec = h.record()
    assert rec["outcome"] == "failed" and "couldn't dispatch" in rec["reason"] and children_gone(h)


def test_the_cli_run_command_is_registered_and_has_help():
    from ergon import cli

    with pytest.raises(SystemExit) as e:
        cli.main(["run", "--help"])
    assert e.value.code == 0


# --- resume after a SIGKILL (issue 48d) --------------------------------------------------

DRIVER = str(Path(__file__).with_name("rundriver.py"))


class Killed:
    """`ergon run` as a process: start it, SIGKILL it once the root is recorded, start it again."""

    def __init__(self, tmp_path):
        self.home, self.log, self.taskstate = tmp_path / "home", tmp_path / "dispatches", tmp_path / "taskstate"
        self.brief = write_brief(tmp_path / "b.md")
        self.taskstate.write_text("WORKING")
        self.state = StateDir("t", root=self.home)

    def start(self, *extra, env=None):
        return subprocess.Popen([sys.executable, DRIVER, str(self.home), str(self.brief), str(self.log),
                                 str(self.taskstate), *extra], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True, env={**os.environ, **(env or {})})

    def kill_mid_run(self):
        p = self.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            recs = list((self.state.root / "runs").glob("*.json"))
            if recs and json.loads(recs[0].read_text()).get("root_task_id"):
                break
            time.sleep(0.1)
        else:
            p.kill()
            raise AssertionError("the root was never recorded")
        p.kill()  # SIGKILL: the process, not the set
        p.communicate()
        for h in self.state.holders():  # what `ergon down` or a restart would clear
            try:
                os.killpg(h.pgid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.3)

    def dispatches(self) -> int:
        return self.log.read_text().count("dispatch") if self.log.exists() else 0

    def records(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted((self.state.root / "runs").glob("*.json"))]


def test_a_killed_run_started_again_reattaches_to_the_same_root_with_one_dispatch(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    (first,) = k.records()
    assert first["root_task_id"] == "root-1" and first["outcome"] is None
    k.taskstate.write_text("COMPLETED")  # it finished while ergon was dead
    p = k.start()
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert k.dispatches() == 1
    (rec,) = k.records()  # the same record, not a second one
    assert rec["run_id"] == first["run_id"] and rec["root_task_id"] == "root-1"
    assert rec["outcome"] == "done" and len(rec["resumed_at"]) == 1
    assert "resuming root task root-1" in out and "no new dispatch" in out


def test_a_resumed_root_that_is_still_working_is_followed_to_its_end(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    p = k.start()
    time.sleep(2)  # still working: the resumed run waits
    assert p.poll() is None
    k.taskstate.write_text("FAILED")  # the safety look finds it
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_FAILED, err
    assert k.dispatches() == 1 and k.records()[0]["outcome"] == "failed"


def test_a_record_whose_root_cabal_does_not_know_refuses_with_a_reason_and_no_dispatch(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    k.taskstate.write_text("unknown")
    p = k.start()
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_CANNOT_RESUME, err
    assert "can't resume" in err and "root-1" in err and "no such task" in err and "--fresh" in err
    assert k.dispatches() == 1, "a second dispatch happened"
    (rec,) = k.records()
    assert rec["outcome"] is None, "a refusal must leave the record resumable"


def test_a_child_that_fails_while_a_resume_starts_up_leaves_the_record_resumable(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    p = k.start(env={"CRASH_UP": "1"})
    out, err = p.communicate(timeout=60)
    assert p.returncode == 1, err
    (rec,) = k.records()
    assert rec["outcome"] is None and len(rec["resumed_at"]) == 1
    k.taskstate.write_text("COMPLETED")
    p = k.start()  # healthy again: it reattaches, it does not dispatch
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert k.dispatches() == 1, "a second root was dispatched"
    (rec,) = k.records()
    assert rec["outcome"] == "done" and len(rec["resumed_at"]) == 2


def test_a_child_that_dies_while_a_resumed_root_is_followed_leaves_the_record_resumable(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    p = k.start(env={"CHILD_MODE": "die-soon"})  # the root is still working when the child exits
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_FAILED, err
    (rec,) = k.records()
    assert rec["outcome"] is None
    k.taskstate.write_text("COMPLETED")
    p = k.start()
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert k.dispatches() == 1 and k.records()[0]["outcome"] == "done"


def test_an_error_out_of_run_up_on_a_resume_leaves_the_record_resumable(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    p = k.start(env={"RAISE_UP": "1"})  # run_up raises: 79's wrapper must not close the resumed record
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_FAILED, err
    assert "no cabal binary" in err
    (rec,) = k.records()
    assert rec["outcome"] is None and rec.get("exit_code") is None
    k.taskstate.write_text("COMPLETED")
    p = k.start()
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert k.dispatches() == 1, "a second root was dispatched"
    assert k.records()[0]["outcome"] == "done"


def test_a_first_run_whose_run_up_raises_is_closed_as_failed(tmp_path):
    k = Killed(tmp_path)
    p = k.start(env={"RAISE_UP": "1"})
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_FAILED, err
    (rec,) = k.records()
    assert rec["outcome"] == "failed" and "no cabal binary" in rec["reason"]


def test_a_first_run_whose_child_dies_is_closed_as_failed(tmp_path):
    k = Killed(tmp_path)
    p = k.start(env={"CHILD_MODE": "die-soon"})
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_FAILED, err
    (rec,) = k.records()
    assert rec["outcome"] == "failed"


def test_fresh_dispatches_anew_and_records_the_override(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    (old,) = k.records()
    k.taskstate.write_text("COMPLETED")
    time.sleep(1.1)  # a run id is stamped to the second: the new record must not reuse the old id
    p = k.start("--fresh")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert k.dispatches() == 2
    by_id = {r["run_id"]: r for r in k.records()}
    (new,) = [r for r in by_id.values() if r["run_id"] != old["run_id"]]
    assert new["operator_override"] == {"fresh": True, "superseded": [old["run_id"]]}
    assert by_id[old["run_id"]]["outcome"] == "superseded"
    # and the superseded record is not resumed by a later start
    p = k.start()
    p.communicate(timeout=60)
    assert k.dispatches() == 3


def test_a_root_that_is_already_terminal_finishes_from_its_state_without_a_dispatch(tmp_path):
    k = Killed(tmp_path)
    k.kill_mid_run()
    k.taskstate.write_text("CANCELED")
    p = k.start()
    out, err = p.communicate(timeout=60)
    assert p.returncode == run.EX_CANCELLED, err
    assert k.dispatches() == 1 and k.records()[0]["outcome"] == "cancelled"


def test_a_resume_with_open_questions_refuses_and_stays_resumable(tmp_path, capsys):
    h = Harness(tmp_path, "COMPLETED")
    b = write_brief(tmp_path / "b.md")
    brief = run.load_brief(b)
    rec = run.start_record("20260101T000000Z-" + brief.sha256[:8], h.set, b, brief)
    rec["root_task_id"] = "root-1"
    run.write_record(h.state.root / "runs" / f"{rec['run_id']}.json", rec)
    h.open = [ask()]
    assert h.go(b) == run.EX_TEMPFAIL
    assert h.calls == [], "the root was read or dispatched past an open question"
    assert "child-9: asked by agent-b" in capsys.readouterr().out
    assert h.record()["outcome"] is None
    h.open = []  # answered: the next start reattaches to the same root
    assert h.go(b) == 0
    assert not [c for c in h.calls if c[0] == "dispatch"]
    assert ("task", "root-1", "--raw", "--target", "agent-a") in h.calls


def test_a_record_with_no_root_id_that_meets_an_open_question_stays_resumable(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    b = write_brief(tmp_path / "b.md")
    brief = run.load_brief(b)
    rec = run.start_record("20260101T000000Z-" + brief.sha256[:8], h.set, b, brief)
    assert rec["root_task_id"] is None  # killed between cabal accepting the dispatch and the record write
    run.write_record(h.state.root / "runs" / f"{rec['run_id']}.json", rec)
    h.open = [ask()]
    assert h.go(b) == run.EX_TEMPFAIL
    assert h.calls == []
    after = h.record()
    assert after["outcome"] is None and "exit_code" not in after and len(after["resumed_at"]) == 1
    h.open = []  # answered: the next start resumes the same record, and dispatches (no root to reattach to)
    assert h.go(b) == 0
    assert [c[0] for c in h.calls].count("dispatch") == 1
    assert h.record()["run_id"] == rec["run_id"]


def seeded_resume(tmp_path):
    """A killed run: a record with a root id and no outcome, and a Harness to start it again."""
    h = Harness(tmp_path, "COMPLETED")
    b = write_brief(tmp_path / "b.md")
    brief = run.load_brief(b)
    rec = run.start_record("20260101T000000Z-" + brief.sha256[:8], h.set, b, brief)
    rec["root_task_id"] = "root-1"
    run.write_record(h.state.root / "runs" / f"{rec['run_id']}.json", rec)
    return h, b


def test_a_resume_that_cannot_read_the_questions_leaves_the_record_resumable(tmp_path):
    h, b = seeded_resume(tmp_path)
    h.open = work.Unknown("admin API: HTTP 503")
    assert h.go(b) == run.EX_FAILED
    assert h.calls == [], "the root was read or dispatched past unreadable questions"
    after = h.record()
    assert after["outcome"] is None and "exit_code" not in after and "finished_at" not in after
    h.open = []  # readable again: the next start reattaches, it does not dispatch a second root
    assert h.go(b) == 0
    assert not [c for c in h.calls if c[0] == "dispatch"]
    assert ("task", "root-1", "--raw", "--target", "agent-a") in h.calls
    assert h.record()["outcome"] == "done"


def test_a_resume_that_meets_an_open_question_does_not_dispatch_on_the_next_start(tmp_path):
    h, b = seeded_resume(tmp_path)
    h.open = [ask()]
    assert h.go(b) == run.EX_TEMPFAIL
    assert h.record()["outcome"] is None
    h.open = []
    assert h.go(b) == 0
    assert not [c for c in h.calls if c[0] == "dispatch"]


def test_a_resume_whose_root_cannot_be_read_leaves_the_record_resumable(tmp_path):
    h, b = seeded_resume(tmp_path)
    h.task_errors["root-1"] = ChildFailed("cabal", "timed out", [])  # a transient error, not a missing task
    assert h.go(b) == run.EX_CANNOT_RESUME
    assert not [c for c in h.calls if c[0] == "dispatch"]
    after = h.record()
    assert after["outcome"] is None and "exit_code" not in after
    h.task_errors.clear()  # cabal answers again
    assert h.go(b) == 0
    assert not [c for c in h.calls if c[0] == "dispatch"]
    assert h.record()["outcome"] == "done"


def test_killing_the_root_agent_mid_run_leaves_no_worker_and_exits_nonzero(tmp_path, monkeypatch):
    """The root's worker is a grandchild that ignores SIGTERM: the whole group has to go."""
    from ergon import supervisor
    monkeypatch.setattr(supervisor, "STOP_GRACE_S", 1.0)
    h = Harness(tmp_path, "COMPLETED")
    pidfile = tmp_path / "worker.pid"

    def up(self):
        r = self.sup.start(ChildSpec("agent-a", [sys.executable, FAKECHILD, "grandchild", "0", str(pidfile)],
                                     dict(os.environ)))
        h.pids.append(r.proc.pid)
        deadline = time.monotonic() + 10
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    real_cbl = h.suite_class.cbl

    def dispatch_then_kill(self, *a, **kw):
        out = real_cbl(self, *a, **kw)
        if a[0] == "dispatch":
            os.kill(h.pids[0], 9)  # the root agent dies; its worker is still running
        return out

    h.suite_class.up = up
    h.suite_class.cbl = dispatch_then_kill
    code = h.go(write_brief(tmp_path / "b.md"))
    worker = int(pidfile.read_text())
    assert code != 0 and h.checks == [] and h.record()["outcome"] == "failed"
    with pytest.raises(ProcessLookupError):
        os.kill(worker, 0)  # no worker survives
    assert children_gone(h)


# --- a child that survives the final stop (issue 48, issue 60) -------------------------------

def _stop_leaves(h: Harness, monkeypatch, names):
    real = h.sup.stop_all

    def stop_all():
        real()  # really stop them, so the test leaves nothing behind
        return list(names)

    monkeypatch.setattr(h.sup, "stop_all", stop_all)


def test_a_run_that_would_be_done_exits_1_when_a_child_survives_the_stop(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path, "COMPLETED")
    _stop_leaves(h, monkeypatch, ["agent-a"])
    code = h.go(write_brief(tmp_path / "b.md"))
    rec = h.record()
    assert code == run.EX_FAILED
    assert rec["outcome"] == "stop-failed" and rec["exit_code"] == run.EX_FAILED
    assert "agent-a" in rec["reason"] and "couldn't be stopped" in rec["reason"]
    assert "stop-failed" in capsys.readouterr().err


def test_a_survivor_keeps_a_nonzero_exit_code_and_is_named_in_the_reason(tmp_path, monkeypatch):
    h = Harness(tmp_path, "CANCELED")
    _stop_leaves(h, monkeypatch, ["agent-a"])
    code = h.go(write_brief(tmp_path / "b.md"))
    rec = h.record()
    assert code == run.EX_CANCELLED and rec["outcome"] == "cancelled"
    assert "agent-a" in rec["reason"] and "couldn't be stopped" in rec["reason"]


def test_a_startup_stop_with_a_survivor_stays_130_and_names_it(tmp_path, monkeypatch):
    import signal
    h = Harness(tmp_path, "COMPLETED")
    _stop_leaves(h, monkeypatch, ["agent-a"])
    real_up = h.suite_class.up

    def slow_up(self):
        real_up(self)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)

    h.suite_class.up = slow_up
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_STOPPED
    rec = h.record()
    assert rec["outcome"] == "stopped" and rec["exit_code"] == run.EX_STOPPED
    assert "during startup" in rec["reason"] and "also still running" in rec["reason"] and "agent-a" in rec["reason"]
    assert "did not stay up" not in rec["reason"]


def test_a_child_that_dies_during_startup_with_a_survivor_is_still_a_failure(tmp_path, monkeypatch):
    h = Harness(tmp_path, "COMPLETED")
    _stop_leaves(h, monkeypatch, ["agent-a"])
    real_up = h.suite_class.up

    def dying_up(self):
        real_up(self)
        os.kill(h.pids[0], 9)
        time.sleep(5)

    h.suite_class.up = dying_up
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_FAILED
    assert h.record()["outcome"] == "failed"


def test_a_clean_stop_leaves_the_reason_alone(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    assert h.go(write_brief(tmp_path / "b.md")) == run.EX_OK
    assert "couldn't be stopped" not in h.record()["reason"]


# --- issues 123 and 129: the done-check's environment and record --------------------------------

def test_the_done_check_gets_the_base_environment_and_only_the_variables_done_env_names(repos, monkeypatch):
    _, mine = repos
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("GH_TOKEN", "ghp-secret")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    assert run.run_done_check(mine, 'test -z "$ANTHROPIC_API_KEY" && test -z "$GH_TOKEN" && test -n "$PATH"').passed
    assert not run.run_done_check(mine, 'test -n "$DATABASE_URL"').passed
    assert run.run_done_check(mine, 'test "$DATABASE_URL" = sqlite://', ("DATABASE_URL",)).passed


def test_the_done_check_result_names_the_commit_and_hashes_the_output(repos):
    _, mine = repos
    head = subprocess.run(["git", "-C", str(mine), "rev-parse", "origin/main"], capture_output=True, text=True, check=True).stdout.strip()
    r = run.run_done_check(mine, "echo fine")
    assert r.passed and r.sha == head and r.exit_code == 0
    assert r.output_sha256 == hashlib.sha256(b"fine\n").hexdigest()
    assert run.run_done_check(mine, "exit 4").record() == {"passed": False, "sha": head, "exit_code": 4,
                                                          "output_sha256": hashlib.sha256(b"").hexdigest()}


def test_a_done_run_records_what_the_check_checked(tmp_path):
    h = Harness(tmp_path, "COMPLETED")
    res = run.CheckResult(True, "", "a" * 40, 0, "b" * 64)
    assert h.go(write_brief(tmp_path / "b.md"), check=lambda repo, text, env=(): res) == run.EX_OK
    rec = h.record()
    assert rec["done_check"] == {"passed": True, "sha": "a" * 40, "exit_code": 0, "output_sha256": "b" * 64}
    assert "passed at aaaaaaaaaaaa" in rec["reason"]


def test_done_env_is_parsed_recorded_and_must_match_the_brief(tmp_path):
    b = parse_brief(b"+++\nagent='a'\nbudget = 5\n[done]\nrepo='r'\ncheck='c'\nenv=['DATABASE_URL']\n+++\nbody")
    assert b.done_env == ("DATABASE_URL",)
    for bad in ("env='X'", "env=['1BAD']", "env=['A B']", "env=[3]"):
        with pytest.raises(ConfigError, match="done.env"):
            parse_brief(f"+++\nagent='a'\nbudget = 5\n[done]\nrepo='r'\ncheck='c'\n{bad}\n+++\nbody".encode())


def test_budget_words_count_only_when_the_failure_has_no_reason_code():
    assert run.classify(run.Root("failed", "couldn't parse the budget table", None))[:2] == ("over-budget", run.EX_OVER_BUDGET)
    assert run.classify(run.Root("failed", "couldn't parse the budget table", 701))[:2] == ("failed", run.EX_FAILED)


def test_the_wakers_open_tasks_come_from_the_tree(tmp_path):
    # Issue 129 item 5: the open tasks are cabal's tree; ergon keeps no file of them.
    tree = {"open": [{"task_id": "t1", "agent": "wright-a", "state": "working"},
                     {"task_id": "t2", "agent": "wright-b", "state": "scheduled"},
                     {"task_id": "w3", "agent": "primus", "state": "working"}]}
    watch = run.FinishWatch(tree=lambda st, root: tree, now=lambda: 0.0)
    waker = run.make_waker(None, None, SimpleNamespace(agent="primus"), {"run_id": "r1"}, tmp_path / "r1.json",
                           "root", run.Notices(tmp_path / "r1.notices"), watch)
    tree["descendants"] = [{"task_id": "w0", "agent": "primus", "state": "completed"},
                           {"task_id": "t0", "agent": "wright-a", "state": "failed"}]
    assert waker.wake_ids() == {"w0", "w3"}, "the primus's tasks in any state, and no one else's (issue 121)"
    assert waker.wake_states() == {"w0": "completed", "w3": "working"}, "how each wake ended (issue 39)"
    assert waker.open_tasks() == [
        {"task_id": "t1", "agent": "wright-a", "state": "working"},
        {"task_id": "t2", "agent": "wright-b", "state": "scheduled"},
    ], "the primus's own turn is not listed"
    assert sorted(p.name for p in tmp_path.iterdir()) == [], "no file of the run's tasks"


def test_the_wakers_reviews_come_from_the_sets_cabal(tmp_path):
    asked = []
    watch = run.FinishWatch(reviews=lambda st: asked.append(st) or [{"id": "r1"}], now=lambda: 0.0)
    waker = run.make_waker(None, "the state", SimpleNamespace(agent="primus"), {"run_id": "r1"}, tmp_path / "r1.json",
                           "root", run.Notices(tmp_path / "r1.notices"), watch)
    assert waker.reviews() == [{"id": "r1"}] and asked == ["the state"]
