"""The primus's waits and wakes (issue 116): the run loop's `Waker` on a fake clock, with every outside
read and write a callable. No model, cabal or GitHub is involved."""
import json
import subprocess
from datetime import UTC, datetime

import pytest

from ergon import waits


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Rig:
    def __init__(self, tmp_path, **kw):
        self.clock = Clock()
        self.busy = False
        self.sent: list[str] = []
        self.said: list[str] = []
        self.prs: dict[str, dict] = {}
        self.pr_reads: list[str] = []
        self.fail_dispatch = False
        self.waker = waits.Waker(
            wait_path=tmp_path / "r.waits", wakes_path=tmp_path / "r.wakes", escalation_path=tmp_path / "r.escalation",
            now=self.clock, busy=lambda: self.busy, dispatch=self.dispatch,
            details=lambda ids: {i: {"agent": f"agent-{i}", "reply": f"reply of {i}"} for i in ids},
            pr_state=self.pr_state, offset=lambda: 42, say=self.said.append,
            **{"watch_s": 30.0, "pr_poll_s": 120.0, "batch_s": 300.0, "max_wakes_per_hour": 12, **kw})
        self.tmp = tmp_path

    def dispatch(self, text):
        if self.fail_dispatch:
            raise RuntimeError("cabal down")
        self.sent.append(text)
        return f"wake-{len(self.sent)}"

    def pr_state(self, ref):
        self.pr_reads.append(ref)
        return dict(self.prs[ref])

    def wait(self, **w):
        row = {"id": w.pop("id", "w1"), "tasks": [], "mode": "any", "settled": [], "prs": [],
               "until": "later", "until_ts": self.clock.t + 10_000, "note": "", **w}
        (self.tmp / "r.waits").write_text(json.dumps(row) + "\n")
        return row

    def settle(self, task_id, state="completed"):
        self.waker.add([{"task_id": task_id, "state": state, "at": self.clock.t}])

    def step(self, advance=30.0):
        self.clock.t += advance
        return self.waker.step()


# --- task waits ---------------------------------------------------------------------------------

def test_an_any_wait_fires_on_one_of_its_tasks_and_ignores_others(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a", "b"], mode="any", note="building a and b")
    rig.settle("x")
    assert rig.step() is None, "a settle the wait does not name wakes nobody"
    rig.settle("b", "failed")
    assert rig.step() == "wake-1"
    text = rig.sent[0]
    assert "task b settled" in text and "building a and b" in text
    assert "- x on agent-x: completed: reply of x" in text and "- b on agent-b: failed: reply of b" in text
    assert not (tmp_path / "r.waits").exists(), "a fired wait is cleared"


def test_an_all_wait_fires_only_when_every_task_settled_counting_the_ones_settled_at_wait_time(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a", "b", "c"], mode="all", settled=["a"])
    rig.settle("b")
    assert rig.step() is None
    rig.settle("c", "input-required")
    assert rig.step() == "wake-1"
    assert "all 3 task(s) you waited for have settled" in rig.sent[0]


def test_a_non_settle_state_is_not_a_settle(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.waker.add([{"task_id": "a", "state": "working"}, {"state": "completed"}])
    assert rig.step() is None and rig.waker.unreported == []


# --- until, replaced waits ------------------------------------------------------------------------

def test_until_is_a_clock_wake(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(until="2026-12-14T09:00:00Z", until_ts=rig.clock.t + 100, note="the build window")
    assert rig.step() is None
    assert rig.step(advance=80) == "wake-1"
    assert "your until time 2026-12-14T09:00:00Z came" in rig.sent[0] and "the build window" in rig.sent[0]


def test_a_replaced_wait_drops_the_old_conditions(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(id="w1", tasks=["a"])
    assert rig.step() is None
    rig.wait(id="w2", tasks=["b"], note="new plan")
    rig.settle("a")
    assert rig.step() is None, "the replaced wait's task woke the primus"
    rig.settle("b")
    assert rig.step() == "wake-1" and "new plan" in rig.sent[0] and "task b settled" in rig.sent[0]


def test_a_replaced_wait_drops_a_pr_change_seen_under_the_old_one(tmp_path):
    rig = Rig(tmp_path)
    ref = "o/r#1"
    rig.prs[ref] = {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}
    rig.wait(id="w1", prs=[ref])
    rig.step()  # snapshot
    rig.prs[ref]["head"] = "bbb"
    rig.busy = True  # the change is seen while the primus runs, so the wake is held
    assert rig.step(advance=120) is None
    rig.wait(id="w2", tasks=["t"])  # the primus replaced the wait in that turn
    rig.busy = False
    assert rig.step() is None, "the old wait's PR change woke the primus"


def test_clearing_keeps_a_newer_wait_the_primus_wrote(tmp_path):
    path = tmp_path / "r.waits"
    path.write_text(json.dumps({"id": "new"}) + "\n")
    assert waits.clear_wait(path, "old") is False and path.exists()
    assert waits.clear_wait(path, "new") is True and not path.exists()
    assert waits.read_wait(path) is None
    path.write_text("garbage")
    assert waits.read_wait(path) is None


# --- pull request waits -------------------------------------------------------------------------

def test_a_pr_wait_snapshots_at_the_first_look_and_fires_on_a_change_at_the_next_poll(tmp_path):
    rig = Rig(tmp_path)
    ref = "tenishai/ergon#116"
    rig.prs[ref] = {"head": "aaa", "review": "REVIEW_REQUIRED", "labels": [], "state": "OPEN", "merged": False}
    rig.wait(prs=[ref])
    assert rig.step() is None and rig.pr_reads == [ref]  # the snapshot
    rig.prs[ref]["review"] = "APPROVED"
    assert rig.step() is None and rig.pr_reads == [ref], "polled before pr_poll_s"
    rig.step(advance=60)
    assert rig.step(advance=60) == "wake-1"
    assert rig.pr_reads == [ref, ref]
    assert f"{ref}: review decision APPROVED (was REVIEW_REQUIRED)" in rig.sent[0]


@pytest.mark.parametrize("change, phrase", [
    ({"head": "bbb"}, "new head bbb"),
    ({"labels": ["ready"]}, "labels ['ready']"),
    ({"state": "MERGED", "merged": True}, ": merged (was OPEN)"),
    ({"state": "CLOSED"}, ": CLOSED (was OPEN)"),
])
def test_each_pr_field_is_a_change(change, phrase):
    before = {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}
    (got,) = waits.pr_changes("o/r#1", before, {**before, **change})
    assert phrase in got
    assert waits.pr_changes("o/r#1", before, dict(before)) == []


def _gh_down(rig):
    def broken(ref):
        rig.pr_reads.append(ref)
        raise RuntimeError("gh is not logged in")
    rig.waker.pr_state = broken


def test_an_unreadable_pr_wakes_once_and_says_the_wait_stands(tmp_path):
    # Issue 140: a PR nobody can read must not look like a quiet one.
    rig = Rig(tmp_path)
    _gh_down(rig)
    rig.wait(prs=["o/r#1"], note="watching the PR")
    assert rig.step(advance=120) is None, "one failed read is not reported"
    assert rig.step(advance=120) == "wake-1"
    text = rig.sent[0]
    assert text.startswith("ergon woke you. Your wait still stands; why you were woken: couldn't read o/r#1 "
                           "(gh is not logged in); ergon keeps looking")
    assert "watching the PR" in text, "the primus sees the note it would otherwise overwrite"
    assert "end your turn to keep waiting, and call wait_for only to change it" in text
    assert "To wait again" not in text
    assert (tmp_path / "r.waits").exists(), "the wait stays"
    for _ in range(10):
        assert rig.step(advance=120) is None, "still broken: no more wakes"
    assert len(rig.pr_reads) == 12, "ergon keeps looking"


def test_one_failed_read_then_a_good_one_says_nothing(tmp_path):
    rig = Rig(tmp_path)
    fail = [True]

    def flaky(ref):
        if fail[0]:
            raise RuntimeError("HTTP 502")
        return rig.pr_state(ref)

    rig.waker.pr_state = flaky
    rig.prs["o/r#1"] = {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}
    rig.wait(prs=["o/r#1"])
    assert rig.step(advance=120) is None
    fail[0] = False
    for _ in range(3):
        assert rig.step(advance=120) is None
    fail[0] = True
    assert rig.step(advance=120) is None, "the count starts again after a good read"


def test_setting_the_wait_again_on_a_pr_still_unreadable_does_not_wake_again(tmp_path):
    # Prudence, PR 141 round 1: a primus that calls wait_for after each wake must not loop to the wake cap.
    rig = Rig(tmp_path)
    _gh_down(rig)
    rig.wait(prs=["o/r#1"])
    rig.step(advance=120)
    assert rig.step(advance=120) == "wake-1"
    for i in range(20):
        rig.wait(id=f"w{i + 2}", prs=["o/r#1"])
        assert rig.step(advance=120) is None
    assert not rig.waker.capped
    rig.wait(id="w99", prs=["o/r#2"])
    rig.step(advance=120)
    assert rig.step(advance=120) == "wake-2" and "couldn't read o/r#2" in rig.sent[1], "another ref is news"


def test_an_unreadable_pr_that_reads_again_wakes_once_more_and_is_watched(tmp_path):
    rig = Rig(tmp_path)
    fail = [True]

    def flaky(ref):
        if fail[0]:
            raise RuntimeError("HTTP 502")
        return rig.pr_state(ref)

    rig.waker.pr_state = flaky
    rig.prs["o/r#1"] = {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}
    rig.wait(prs=["o/r#1"])
    rig.step(advance=120)
    assert rig.step(advance=120) == "wake-1"
    fail[0] = False
    assert rig.step(advance=120) == "wake-2"
    assert "o/r#1 can be read again" in rig.sent[1] and "Your wait still stands" in rig.sent[1]
    assert rig.step(advance=120) is None, "the snapshot was taken: nothing changed"
    rig.prs["o/r#1"]["head"] = "bbb"
    assert rig.step(advance=120) == "wake-3" and rig.sent[2].startswith("ergon woke you. What fired: o/r#1")
    assert "To wait again, call wait_for" in rig.sent[2]
    assert not (tmp_path / "r.waits").exists(), "a real change fires the wait"


def test_a_change_made_while_a_pr_was_unreadable_still_fires(tmp_path):
    rig = Rig(tmp_path)
    fail = [True]

    def flaky(ref):
        if fail[0]:
            raise RuntimeError("HTTP 502")
        return rig.pr_state(ref)

    rig.waker.pr_state = flaky
    w = rig.wait(prs=["o/r#1"], set_at=rig.clock.t)
    rig.step(advance=120)
    assert rig.step(advance=120) == "wake-1"
    updated = datetime.fromtimestamp(w["set_at"] + 60, UTC).isoformat()
    rig.prs["o/r#1"] = {"head": "bbb", "review": None, "labels": [], "state": "OPEN", "merged": False,
                        "updated": updated}
    fail[0] = False
    assert rig.step(advance=120) == "wake-2"
    assert "can be read again" in rig.sent[1] and "changed on GitHub" in rig.sent[1]
    assert "What fired:" in rig.sent[1], "the change fires the wait"


def test_a_ref_that_can_never_be_read_wakes_once_and_is_not_read_again(tmp_path):
    rig = Rig(tmp_path)

    def bad(ref):
        rig.pr_reads.append(ref)
        raise ValueError(f"not owner/repo#n: {ref}")

    rig.waker.pr_state = bad
    rig.wait(prs=["o/r1"])
    assert rig.step(advance=120) == "wake-1" and "won't look at it again" in rig.sent[0]
    for _ in range(5):
        assert rig.step(advance=120) is None
    rig.wait(id="w2", prs=["o/r1"])
    assert rig.step(advance=120) is None
    assert rig.pr_reads == ["o/r1"]


def test_the_until_wake_names_the_prs_still_unreadable(tmp_path):
    rig = Rig(tmp_path)
    _gh_down(rig)
    rig.wait(prs=["o/r#1"], until_ts=rig.clock.t + 1000)
    rig.step(advance=120)
    assert rig.step(advance=120) == "wake-1"
    while (tmp_path / "r.waits").exists():
        rig.step(advance=120)
    assert "your until time later came (o/r#1 still can't be read: since " in rig.sent[-1]


def test_a_broken_read_held_while_the_primus_runs_is_not_lost(tmp_path):
    rig = Rig(tmp_path)
    _gh_down(rig)
    rig.wait(prs=["o/r#1"])
    rig.busy = True
    rig.step(advance=120)
    assert rig.step(advance=120) is None
    rig.busy = False
    assert rig.step(advance=120) == "wake-1" and "couldn't read o/r#1" in rig.sent[0]


def test_a_broken_read_held_while_the_primus_sets_a_new_wait_is_not_lost(tmp_path):
    # Prudence, PR 141 round 2: the broken state carries to the new wait, so a dropped notice would leave
    # the primus untold until the ref reads again or `until` comes.
    rig = Rig(tmp_path)
    _gh_down(rig)
    rig.wait(prs=["o/r#1"])
    rig.busy = True
    rig.step(advance=120)
    assert rig.step(advance=120) is None, "broken now, but held: the primus is running"
    rig.wait(id="w2", prs=["o/r#1"])
    assert rig.step(advance=120) is None
    rig.busy = False
    assert rig.step(advance=120) == "wake-1" and "couldn't read o/r#1" in rig.sent[0]


def test_one_pr_poll_stops_at_its_budget_and_the_rest_wait_for_the_next(tmp_path):
    rig = Rig(tmp_path)
    read = []

    def slow(ref):  # a hanging network: each read takes most of a gh timeout
        read.append(ref)
        rig.clock.t += 25
        return {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}

    rig.waker.pr_state = slow
    rig.wait(prs=["o/r#1", "o/r#2", "o/r#3", "o/r#4"])
    rig.step(advance=0)
    assert read == ["o/r#1", "o/r#2", "o/r#3"]  # 0, 25 and 50 s in; at 75 s the budget is spent


def test_gh_pr_state_reads_one_graphql_call(tmp_path):
    seen = []
    body = {"data": {"repository": {"pullRequest": {"headRefOid": "abc", "reviewDecision": "APPROVED", "state": "OPEN",
                                                    "merged": False, "updatedAt": "2026-12-14T20:00:00Z",
                                                    "labels": {"nodes": [{"name": "b"}, {"name": "a"}]}}}}}

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    assert waits.gh_pr_state("tenishai/ergon#116", run) == {
        "head": "abc", "review": "APPROVED", "labels": ["a", "b"], "state": "OPEN", "merged": False,
        "updated": "2026-12-14T20:00:00Z"}
    argv = seen[0]
    assert argv[:3] == ["gh", "api", "graphql"] and "owner=tenishai" in argv and "name=ergon" in argv
    assert "number=116" in argv
    with pytest.raises(RuntimeError, match="exited 1"):
        waits.gh_pr_state("o/r#1", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no auth"))
    with pytest.raises(RuntimeError, match="unexpected"):
        waits.gh_pr_state("o/r#1", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, '{"data": {}}', ""))


# --- the backstop batch -------------------------------------------------------------------------

def test_with_no_wait_settles_wake_the_primus_at_most_once_per_batch(tmp_path):
    rig = Rig(tmp_path)
    assert rig.step() is None  # nothing settled: nothing to say
    rig.settle("a")
    for _ in range(8):  # 30 s steps: the first batch is due 300 s after the loop started
        assert rig.step() is None
    assert rig.step(advance=60) == "wake-1"
    assert "1 task settle(s) and you set no wait" in rig.sent[0] and "- a on agent-a" in rig.sent[0]
    rig.settle("b")
    rig.settle("c")
    assert rig.step(advance=200) is None, "a second batch inside batch_s"
    assert rig.step(advance=100) == "wake-2"
    assert "- b on" in rig.sent[1] and "- c on" in rig.sent[1] and "- a on" not in rig.sent[1]


def test_with_an_active_wait_unnamed_settles_do_not_batch(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["z"])
    rig.settle("a")
    for _ in range(30):
        assert rig.step() is None
    assert rig.waker.active()


def test_a_wake_waits_while_the_primus_runs_and_goes_once_it_stops(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.settle("a")
    rig.busy = True
    assert rig.step() is None and rig.step() is None
    rig.busy = False
    assert rig.step() == "wake-1" and len(rig.sent) == 1


def test_a_busy_check_that_fails_holds_the_wake(tmp_path):
    rig = Rig(tmp_path)

    def boom():
        raise RuntimeError("cabal down")

    rig.waker.busy = boom
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() is None and rig.sent == []


def test_a_failed_dispatch_is_tried_again_and_loses_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.settle("a")
    rig.fail_dispatch = True
    assert rig.step() is None and (tmp_path / "r.waits").exists() and rig.waker.unreported
    rig.fail_dispatch = False
    assert rig.step() == "wake-1"


def _cabal_tasks(rig):
    """The primus's tasks in cabal, as the waker reads them. `rig.lands` says whether a failed send got through."""
    rig.cabal, rig.lands, rig.tree_down = {"nudge-0"}, False, False

    def wake_ids():
        if rig.tree_down:
            raise RuntimeError("cabal down")
        return set(rig.cabal)

    def dispatch(text):
        rig.sent.append(text)
        tid = f"wake-{len(rig.sent)}"
        if not rig.fail_dispatch or rig.lands:
            rig.cabal.add(tid)
        if rig.fail_dispatch:
            raise subprocess.TimeoutExpired("cbl", 30)
        return tid

    rig.waker.wake_ids, rig.waker.dispatch = wake_ids, dispatch


def test_a_send_that_timed_out_but_landed_is_the_wake_and_is_not_sent_again(tmp_path):
    # Issue 121: cabal took the wake, the CLI timed out, and a second wake went out uncounted.
    rig = Rig(tmp_path)
    _cabal_tasks(rig)
    rig.fail_dispatch = rig.lands = True
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1"
    assert rig.waker.last_wake_id == "wake-1" and len(rig.waker.wake_times) == 1, "the cap counts it"
    assert not (tmp_path / "r.waits").exists() and rig.waker.unreported == []
    assert [w["task_id"] for w in waits.read_wakes(tmp_path / "r.wakes")] == ["wake-1"]
    assert rig.step() is None and len(rig.sent) == 1


def test_a_send_that_lands_late_is_found_at_the_next_step(tmp_path):
    rig = Rig(tmp_path)
    _cabal_tasks(rig)
    rig.fail_dispatch = True
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() is None
    rig.cabal.add("wake-1")
    rig.settle("b")  # after the send: not in its text, so it must stay unreported
    sent_at = rig.clock.t
    assert rig.step() == "wake-1" and len(rig.sent) == 1
    assert [s["task_id"] for s in rig.waker.unreported] == ["b"]
    (row,) = waits.read_wakes(tmp_path / "r.wakes")
    assert row["settles"] == ["a"] and row["at"] == sent_at


def test_a_send_that_never_landed_goes_again_at_the_next_step(tmp_path):
    rig = Rig(tmp_path)
    _cabal_tasks(rig)
    rig.fail_dispatch = True
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() is None
    rig.fail_dispatch = False
    assert rig.step() == "wake-2" and len(rig.waker.wake_times) == 1


def test_no_second_send_while_cabal_cant_say_whether_the_first_landed(tmp_path):
    rig = Rig(tmp_path)
    _cabal_tasks(rig)
    rig.fail_dispatch = rig.lands = True
    rig.wait(tasks=["a"])
    rig.settle("a")
    ids, calls = rig.waker.wake_ids, []

    def flaky():
        calls.append(1)
        if len(calls) in (2, 3):  # the look right after the send, and the next step's; a later read works again
            raise RuntimeError("cabal down")
        return ids()

    rig.waker.wake_ids = flaky
    assert rig.step() is None and len(calls) == 2
    assert rig.step() is None and len(rig.sent) == 1, "held, though a read later in this step would have worked"
    assert rig.step() == "wake-1" and len(rig.sent) == 1


def test_a_wake_is_held_when_the_tasks_before_it_cant_be_read(tmp_path):
    rig = Rig(tmp_path)
    _cabal_tasks(rig)
    rig.tree_down = True
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() is None and rig.sent == []
    rig.tree_down = False
    assert rig.step() == "wake-1"


def test_a_wake_log_that_cant_be_written_neither_repeats_the_wake_nor_hides_it_from_the_cap(tmp_path, monkeypatch):
    # Issue 121: the same wake went out every watch_s, and the cap never saw one.
    rig = Rig(tmp_path)
    real = waits.append_line
    full = [True]

    def append(path, row):
        if full[0]:
            raise OSError(28, "No space left on device")
        real(path, row)

    monkeypatch.setattr(waits, "append_line", append)
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1"
    assert len(rig.waker.wake_times) == 1 and not (tmp_path / "r.waits").exists()
    for _ in range(5):
        assert rig.step() is None
    assert len(rig.sent) == 1
    assert len([s for s in rig.said if "can't write its wake log" in s]) == 1, "told once"
    assert "wake log" in (tmp_path / "r.escalation").read_text()
    full[0] = False
    rig.step()
    assert [w["task_id"] for w in waits.read_wakes(tmp_path / "r.wakes")] == ["wake-1"], "written once it can be"


def test_a_torn_wake_row_does_not_spoil_the_retry(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    real, torn = waits.os.write, [True]

    def write(fd, data):
        return real(fd, data[:9] if torn[0] else data)

    monkeypatch.setattr(waits.os, "write", write)
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1" and waits.read_wakes(tmp_path / "r.wakes") == []
    torn[0] = False
    rig.step()
    assert [w["task_id"] for w in waits.read_wakes(tmp_path / "r.wakes")] == ["wake-1"]


def test_a_fired_wait_whose_file_cant_be_removed_does_not_fire_again(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    real = waits.clear_wait

    def stuck(path, wait_id):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(waits, "clear_wait", stuck)
    rig.wait(until_ts=rig.clock.t)
    assert rig.step() == "wake-1"
    assert rig.step() is None and len(rig.sent) == 1
    assert rig.waker.active() is False, "the run may go quiet: nothing is left to wake the primus"
    monkeypatch.setattr(waits, "clear_wait", real)
    assert rig.step() is None and not (tmp_path / "r.waits").exists()
    rig.wait(id="w2", until_ts=rig.clock.t)
    assert rig.waker.active() is True
    assert rig.step() == "wake-2", "a new wait works as before"


def test_steps_between_watch_intervals_do_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a"])
    assert rig.step() is None
    rig.settle("a")
    assert rig.step(advance=10) is None, "decided before watch_s"
    assert rig.step(advance=20) == "wake-1"


# --- the wake log and the cap -------------------------------------------------------------------

def test_each_wake_is_logged_and_a_resume_restores_it(tmp_path):
    rig = Rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.settle("a")
    rig.step()
    (row,) = waits.read_wakes(tmp_path / "r.wakes")
    assert row["task_id"] == "wake-1" and row["settles"] == ["a"] and row["wait_id"] == "w1"
    assert row["notices_offset"] == 42 and row["at"] == rig.clock.t
    again = Rig(tmp_path)
    assert again.waker.load() == 42
    assert again.waker.wake_times == [row["at"]] and again.waker.last_wake_id == "wake-1"


def test_more_than_the_cap_in_an_hour_stops_the_wakes_and_escalates(tmp_path):
    rig = Rig(tmp_path, max_wakes_per_hour=3)
    for i in range(3):
        rig.wait(id=f"w{i}", until_ts=rig.clock.t + 1)
        assert rig.step() == f"wake-{i + 1}"
    rig.wait(id="w9", until_ts=rig.clock.t + 1)
    assert rig.step() is None
    assert rig.waker.capped and len(rig.sent) == 3
    esc = json.loads((tmp_path / "r.escalation").read_text())
    assert "woken 3 times in the last hour" in esc["reason"] and "cap is 3" in esc["reason"]
    assert any("ESCALATION" in line for line in rig.said)
    assert not rig.waker.active(), "a capped waker keeps nothing alive"
    rig.clock.t += 7200  # even after the hour has rolled, this ergon run wakes no more
    assert rig.step() is None and len(rig.sent) == 3


def test_the_cap_counts_a_rolling_hour(tmp_path):
    rig = Rig(tmp_path, max_wakes_per_hour=2)
    for i in range(2):
        rig.wait(id=f"a{i}", until_ts=rig.clock.t + 1)
        assert rig.step()
    rig.clock.t += 3600  # the two wakes are now more than an hour old
    rig.wait(id="b", until_ts=rig.clock.t + 1)
    assert rig.step() == "wake-3" and not rig.waker.capped


def test_the_cap_counts_wakes_of_an_earlier_ergon_run(tmp_path):
    first = Rig(tmp_path, max_wakes_per_hour=2)
    for i in range(2):
        first.wait(id=f"a{i}", until_ts=first.clock.t + 1)
        assert first.step()
    again = Rig(tmp_path, max_wakes_per_hour=2)
    again.clock.t = first.clock.t
    again.waker.load()
    again.wait(id="b", until_ts=again.clock.t + 1)
    assert again.step() is None and again.waker.capped


def test_the_wake_text_cuts_each_reply_and_the_list():
    settles = [{"task_id": f"t{i}", "agent": "w", "state": "completed", "reply": "x" * 500} for i in range(waits.LIST_MAX + 3)]
    text = waits.wake_text(["task t0 settled"], settles, "my note")
    first = next(line for line in text.splitlines() if line.startswith("- t0 "))
    assert first.endswith("x" * waits.REPLY_CHARS + "...")
    assert "and 3 more, listed in your next wake" in text
    assert "my note" in text and "wait_for" in text


def test_an_all_wait_counts_settles_reported_by_earlier_wakes_after_a_restart(tmp_path):
    rig = Rig(tmp_path)
    w = rig.wait(tasks=["a", "b"], mode="all", set_at=rig.clock.t)
    rig.clock.t += 5
    (tmp_path / "r.wakes").write_text(json.dumps({"at": rig.clock.t, "task_id": "wake-0", "reasons": ["an answer"],
                                                   "wait_id": None, "settles": ["a", "x"], "notices_offset": 7}) + "\n")
    fresh = Rig(tmp_path)
    fresh.clock.t = rig.clock.t
    fresh.waker.load()
    fresh.settle("b")
    assert fresh.step() == "wake-1", "the settle of a, reported before the restart, still counts"
    assert w["id"] == "w1"


def test_a_settle_reported_before_the_wait_was_set_does_not_count(tmp_path):
    rig = Rig(tmp_path)
    (tmp_path / "r.wakes").write_text(json.dumps({"at": rig.clock.t - 100, "task_id": "wake-0", "reasons": [],
                                                   "settles": ["a"], "notices_offset": 0}) + "\n")
    rig.wait(tasks=["a", "b"], mode="all", set_at=rig.clock.t)
    rig.settle("b")
    assert rig.step() is None


def test_a_pr_updated_between_the_wait_and_the_first_look_fires(tmp_path):
    # Issue 125: the snapshot is taken at the first look, so a change before it is already in the snapshot.
    rig = Rig(tmp_path)
    set_at = rig.clock.t
    rig.prs["o/r#1"] = {"head": "b" * 40, "review": "APPROVED", "labels": [], "state": "OPEN", "merged": False,
                        "updated": datetime.fromtimestamp(set_at + 10, UTC).isoformat().replace("+00:00", "Z")}
    rig.wait(prs=["o/r#1"], set_at=set_at)
    assert rig.step() == "wake-1"
    assert "o/r#1: changed on GitHub at" in rig.sent[0] and "after you set the wait" in rig.sent[0]


def test_a_pr_last_updated_before_the_wait_takes_a_quiet_snapshot(tmp_path):
    rig = Rig(tmp_path)
    set_at = rig.clock.t
    rig.prs["o/r#1"] = {"head": "a" * 40, "review": None, "labels": [], "state": "OPEN", "merged": False,
                        "updated": datetime.fromtimestamp(set_at - 60, UTC).isoformat()}
    rig.wait(prs=["o/r#1"], set_at=set_at)
    assert rig.step() is None
    rig.prs["o/r#1"]["head"] = "c" * 40
    assert rig.step(advance=120) == "wake-1"


def test_updated_after_reads_githubs_timestamps_and_ignores_bad_ones():
    assert waits.updated_after({"updated": "1970-01-12T13:46:50Z"}, 1_000_000.0) is True
    assert waits.updated_after({"updated": "1970-01-12T13:46:30Z"}, 1_000_000.0) is False
    assert waits.updated_after({"updated": "not a time"}, 1.0) is False
    assert waits.updated_after({}, 1.0) is False
    assert waits.updated_after({"updated": "1970-01-12T13:46:50Z"}, None) is False


def test_a_change_in_the_second_the_wait_was_set_counts():
    # Issue 133: updatedAt has whole seconds, set_at has fractions. A change at 13:46:40.9, after a wait
    # set at 13:46:40.7, reads as 13:46:40, which is before set_at.
    assert waits.updated_after({"updated": "1970-01-12T13:46:40Z"}, 1_000_000.7) is True
    assert waits.updated_after({"updated": "1970-01-12T13:46:39Z"}, 1_000_000.7) is True  # 1.7 s before: within the slack
    assert waits.updated_after({"updated": "1970-01-12T13:46:38Z"}, 1_000_000.7) is False  # 2.7 s before


def test_settles_past_the_list_cap_are_carried_into_the_next_wake(tmp_path):
    # Issue 129 item 4: the inbox is capped too, so a settle cut from a wake must come in the next one.
    rig = Rig(tmp_path, batch_s=60.0)
    n = waits.LIST_MAX + 5
    for i in range(n):
        rig.settle(f"t{i:03d}")
    assert rig.step() is None  # the first look starts the batch clock
    assert rig.step(advance=60) == "wake-1"
    assert f"Settled since your last wake: {n}:" in rig.sent[0] and "and 5 more, listed in your next wake" in rig.sent[0]
    assert "t049" in rig.sent[0] and "t050" not in rig.sent[0]
    assert len(rig.waker.unreported) == 5 and rig.waker.active()
    assert rig.step(advance=60) == "wake-2"
    assert "Settled since your last wake: 5:" in rig.sent[1] and all(f"t{i:03d}" in rig.sent[1] for i in range(50, n))
    assert "more, listed" not in rig.sent[1] and rig.waker.unreported == []


def test_settles_carried_past_the_list_cap_survive_a_restart(tmp_path):
    # The wake's notices_offset is already past the carried settles, so the wake row must keep them.
    rig = Rig(tmp_path, batch_s=60.0)
    n = waits.LIST_MAX + 3
    for i in range(n):
        rig.settle(f"t{i:03d}")
    assert rig.step() is None
    assert rig.step(advance=60) == "wake-1"
    row = waits.read_wakes(tmp_path / "r.wakes")[-1]
    assert [c["task_id"] for c in row["carried"]] == ["t050", "t051", "t052"]
    fresh = Rig(tmp_path, batch_s=60.0)
    fresh.clock.t = rig.clock.t
    assert fresh.waker.load() == 42
    assert [s["task_id"] for s in fresh.waker.unreported] == ["t050", "t051", "t052"] and fresh.waker.active()
    assert fresh.step(advance=60) == "wake-1"  # the fresh rig numbers its own dispatches
    assert all(f"t05{i}" in fresh.sent[0] for i in range(3))
    assert waits.read_wakes(tmp_path / "r.wakes")[-1]["carried"] == []


def test_a_wake_lists_the_runs_open_tasks(tmp_path):
    # Issue 129 item 5: the primus saw settles and questions, never the tasks still running.
    rig = Rig(tmp_path)
    rig.waker.open_tasks = lambda: [{"task_id": "t7", "agent": "wright-a", "state": "working"},
                                    {"task_id": "t8", "agent": "wright-b", "state": "scheduled"}]
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1"
    text = rig.sent[0]
    assert "Tasks still open (2); do not send them again:" in text
    assert "- t7 on wright-a: working" in text and "- t8 on wright-b: scheduled" in text


def test_a_wake_still_goes_when_the_open_tasks_cant_be_read(tmp_path):
    rig = Rig(tmp_path)

    def broken():
        raise RuntimeError("cabal down")
    rig.waker.open_tasks = broken
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1" and "Tasks still open" not in rig.sent[0]


def test_the_wake_text_caps_the_open_tasks_it_lists():
    tasks = [{"task_id": f"t{i}", "agent": "w", "state": "working"} for i in range(waits.LIST_MAX + 2)]
    text = waits.wake_text(["x"], [], None, open_tasks=tasks)
    assert f"Tasks still open ({waits.LIST_MAX + 2})" in text and "- and 2 more" in text


# --- a wake that failed goes again (issue 39) ----------------------------------------------------

def failing_rig(tmp_path, **kw):
    """A rig whose wakes' states the test sets: `rig.states[task id]`."""
    rig = Rig(tmp_path, **kw)
    rig.states = {}
    rig.waker.wake_states = lambda: dict(rig.states)
    return rig


def rows(tmp_path):
    return [json.loads(line) for line in (tmp_path / "r.wakes").read_text().splitlines()]


@pytest.mark.parametrize("state", ["failed", "canceled", "rejected"])
def test_what_a_failed_wake_told_goes_again_after_the_batch(tmp_path, state):
    rig = failing_rig(tmp_path)
    rig.wait(tasks=["a"], note="then review a")
    rig.settle("a")
    assert rig.step() == "wake-1"
    rig.states["wake-1"] = "working"
    assert rig.step() is None and not rig.waker.active()
    rig.states["wake-1"] = state
    assert rig.step() is None, "it goes at most once per batch"
    assert rig.waker.active(), "the run must not end quiet with a wake to repeat"
    assert rig.step(advance=300) == "wake-2"
    text = rig.sent[1]
    assert "task a settled" in text and "then review a" in text and "- a on agent-a: completed: reply of a" in text
    assert "repeats 1 earlier wake(s)" in text and "wake-1" in text
    assert "you set no wait" not in text, "its own reasons say why"
    rig.states["wake-2"] = "completed"
    assert rig.step(advance=600) is None and not rig.waker.active() and len(rig.sent) == 2


@pytest.mark.parametrize("state", ["completed", "input-required"])
def test_a_wake_that_ended_well_is_not_repeated(tmp_path, state):
    rig = failing_rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1"
    rig.states["wake-1"] = state
    assert rig.step(advance=600) is None and rig.waker.unreported == [] and not rig.waker.active()
    assert "repeats" not in rig.sent[0]


def test_a_failed_wake_repeats_a_reason_that_had_no_settle(tmp_path):
    rig = failing_rig(tmp_path)
    rig.wait(until="2026-12-14T09:00:00Z", until_ts=rig.clock.t + 10, note="the build window")
    assert rig.step() == "wake-1"
    rig.states["wake-1"] = "failed"
    assert rig.step(advance=300) == "wake-2"
    assert "your until time 2026-12-14T09:00:00Z came" in rig.sent[1] and "the build window" in rig.sent[1]


def test_a_new_wait_that_fires_takes_the_failed_wake_with_it_and_its_own_note(tmp_path):
    rig = failing_rig(tmp_path)
    rig.wait(id="w1", tasks=["a"], note="old plan")
    rig.settle("a")
    assert rig.step() == "wake-1"
    rig.wait(id="w2", tasks=["b"], note="new plan")  # set before the turn failed
    rig.states["wake-1"] = "failed"
    rig.settle("b")
    assert rig.step() == "wake-2", "a fired wait does not wait for the batch"
    text = rig.sent[1]
    assert "task a settled" in text and "task b settled" in text
    assert "new plan" in text and "old plan" not in text
    assert "- a on" in text and "- b on" in text


def test_a_wake_that_keeps_failing_repeats_each_reason_once_and_stops_at_the_cap(tmp_path):
    rig = failing_rig(tmp_path, batch_s=30.0, max_wakes_per_hour=3)
    rig.wait(tasks=["a"])
    rig.settle("a")
    for n in range(1, 4):
        assert rig.step() == f"wake-{n}"
        rig.states[f"wake-{n}"] = "failed"
    assert rig.sent[2].count("task a settled") == 1 and "wake-2" in rig.sent[2] and "wake-1" not in rig.sent[2]
    assert rig.step() is None and rig.waker.capped
    assert "task a settled" in (tmp_path / "r.escalation").read_text()


def test_states_that_cant_be_read_are_read_again(tmp_path):
    rig = failing_rig(tmp_path)
    rig.wait(tasks=["a"])
    rig.settle("a")
    assert rig.step() == "wake-1"

    def down():
        raise RuntimeError("cabal down")

    good, rig.waker.wake_states = rig.waker.wake_states, down
    rig.states["wake-1"] = "failed"
    assert rig.step(advance=300) is None
    rig.waker.wake_states = good
    assert rig.step() == "wake-2" and "- a on" in rig.sent[1]


@pytest.mark.parametrize("seen", [True, False])
def test_a_failed_wake_goes_again_after_a_restart(tmp_path, seen):
    rig = failing_rig(tmp_path)
    rig.wait(tasks=["a"], note="then review a")
    rig.settle("a")
    assert rig.step() == "wake-1"
    if seen:  # the first `ergon run` saw it fail; else it stopped before that
        rig.states["wake-1"] = "failed"
        assert rig.step() is None
        assert rows(tmp_path)[-1] == {"wake": "wake-1", "ended": "failed"}
    again = failing_rig(tmp_path)
    again.sent.append("the wake before the restart")
    again.clock.t = rig.clock.t
    again.states["wake-1"] = "failed"
    assert again.waker.load() == 42 and len(again.waker.wake_times) == 1, "an end row is not a wake"
    assert again.step(advance=300) == "wake-2"
    assert "- a on" in again.sent[1] and "then review a" in again.sent[1]
    third = failing_rig(tmp_path)
    third.clock.t = again.clock.t
    third.states.update({"wake-1": "failed", "wake-2": "completed"})
    third.waker.load()
    assert third.step(advance=600) is None and third.sent == [], "a repeated wake is not repeated again"


def test_a_wake_row_from_before_this_counts_as_reported(tmp_path):
    rig = failing_rig(tmp_path)
    (tmp_path / "r.wakes").write_text(json.dumps(
        {"at": rig.clock.t, "task_id": "old", "reasons": ["x"], "settles": ["a"], "notices_offset": 7}) + "\n")
    rig.states["old"] = "failed"
    assert rig.waker.load() == 7
    assert rig.step(advance=600) is None and not rig.waker.active()


def test_a_repeated_wake_counts_the_settles_that_came_since(tmp_path):
    rig = failing_rig(tmp_path)
    rig.step()
    rig.settle("a")
    assert rig.step(advance=300) == "wake-1" and "1 task settle(s) and you set no wait" in rig.sent[0]
    rig.states["wake-1"] = "failed"
    rig.settle("b")
    rig.settle("c")
    assert rig.step(advance=300) == "wake-2"
    assert "3 task settle(s) and you set no wait" in rig.sent[1] and "1 task settle(s)" not in rig.sent[1]


# --- cabal's review of a watched PR (issue 28) ----------------------------------------------------

REF = "o/r#1"


def review_run(clock, state="stopped", age=0.0, **over):
    """cabal's run row; `updated_at` is naive UTC, as cabal gives it."""
    at = datetime.fromtimestamp(clock.t - age, UTC).replace(tzinfo=None).isoformat()
    return {"id": "r2", "repo": "o/r", "pr": 1, "sha": "abcdef0123456789", "round": 2, "state": state,
            "reason": "constance found 1 wrong", "version": 3, "updated_at": at, **over}


def review_rig(tmp_path, runs, **wait):
    rig = Rig(tmp_path)
    rig.runs = runs(rig.clock) if callable(runs) else runs
    rig.waker.reviews = lambda: list(rig.runs)
    rig.prs[REF] = {"head": "aaa", "review": None, "labels": [], "state": "OPEN", "merged": False}
    rig.wait(prs=[wait.pop("ref", REF)], set_at=rig.clock.t, note="PR 1 is in review", **wait)
    return rig


@pytest.mark.parametrize("state", ["stopped", "failed", "changes", "approved", "unmerged", "canceled"])
def test_a_review_that_ends_fires_the_wait_though_github_shows_nothing(tmp_path, state):
    rig = review_rig(tmp_path, lambda c: [review_run(c, "running", version=2)])
    assert rig.step() is None
    rig.runs = [review_run(rig.clock, state)]
    assert rig.step(advance=120) == "wake-1"
    assert f"{REF}: cabal's review round 2 at abcdef012345 ended {state}: constance found 1 wrong" in rig.sent[0]
    assert "PR 1 is in review" in rig.sent[0] and not (tmp_path / "r.waits").exists()


@pytest.mark.parametrize("state", ["queued", "running", "merging", "merged"])
def test_a_review_still_open_or_merged_does_not_fire(tmp_path, state):
    rig = review_rig(tmp_path, [])
    assert rig.step() is None
    rig.runs = [review_run(rig.clock, state)]
    assert rig.step(advance=120) is None


def test_a_review_that_ended_before_the_wait_does_not_fire_until_the_next_one_ends(tmp_path):
    rig = review_rig(tmp_path, lambda c: [review_run(c, age=60)])
    assert rig.step() is None and rig.step(advance=120) is None
    old = rig.runs[0]
    rig.runs = [review_run(rig.clock, "running", id="r3", round=3, version=1), old]
    assert rig.step(advance=120) is None, "an older run of the same PR says nothing"
    rig.runs = [review_run(rig.clock, "approved", id="r3", round=3, reason=""), old]
    assert rig.step(advance=120) == "wake-1" and "round 3 at abcdef012345 ended approved (read" in rig.sent[0]


def test_a_review_that_ended_between_the_wait_and_the_first_look_fires(tmp_path):
    rig = review_rig(tmp_path, [], ref="O/R#1")  # GitHub names ignore case
    rig.prs["O/R#1"] = rig.prs[REF]
    rig.clock.t += 5
    rig.runs = [review_run(rig.clock)]
    assert rig.step() == "wake-1" and "ended stopped" in rig.sent[0]


def test_another_prs_review_does_not_fire(tmp_path):
    rig = review_rig(tmp_path, [])
    assert rig.step() is None
    rig.runs = [review_run(rig.clock, pr=11), review_run(rig.clock, repo="o/r2")]
    assert rig.step(advance=120) is None


def test_reviews_that_cant_be_read_leave_github_watched_and_are_read_again(tmp_path):
    rig = review_rig(tmp_path, [])
    good = rig.waker.reviews

    def down():
        raise RuntimeError("cabal down")

    rig.waker.reviews = down
    assert rig.step() is None
    rig.waker.reviews = good
    rig.runs = [review_run(rig.clock)]
    assert rig.step(advance=120) == "wake-1", "it ended after the wait was set, so the first good look fires"


def test_a_secret_in_a_reviews_reason_is_hidden(tmp_path):
    secret = "ghp_" + "a1B2" * 9
    rig = review_rig(tmp_path, [])
    rig.step()
    rig.runs = [review_run(rig.clock, "failed", reason=f"push failed: {secret}")]
    assert rig.step(advance=120) == "wake-1" and secret not in rig.sent[0] and "[hidden]" in rig.sent[0]


def test_a_review_that_ended_between_two_waits_does_not_fire_the_second(tmp_path):
    rig = review_rig(tmp_path, lambda c: [review_run(c, "running", version=2)], tasks=["a"])
    assert rig.step() is None
    rig.settle("a")
    assert rig.step() == "wake-1"
    rig.runs = [review_run(rig.clock)]
    rig.clock.t += 60
    rig.wait(id="w2", prs=[REF], set_at=rig.clock.t)
    assert rig.step(advance=120) is None, "its persona has it call `review` before it waits"


def test_two_reviews_that_end_the_same_way_both_count(tmp_path):
    rig = review_rig(tmp_path, lambda c: [review_run(c, age=60)])
    assert rig.step() is None
    rig.runs = [review_run(rig.clock, id="r3", round=3), *rig.runs]  # it began and ended between two polls
    assert rig.step(advance=120) == "wake-1" and "round 3 at" in rig.sent[0]
