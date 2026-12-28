"""The primus's questions (issue 116, part 2): the waker's `Asks` on a fake clock, with every command a
callable, and `ergon answer`. No model, cabal or subprocess is involved."""
import json

import pytest

from ergon import asks, waits
from ergon.cli import main

SET = "lab"


class Rig:
    def __init__(self, tmp_path, command=("notify", "{id}", "{question}"), fallback=None, **kw):
        self.t = 1_000_000.0
        self.tmp = tmp_path
        self.busy = False
        self.sent: list[str] = []
        self.cmds: list[list[str]] = []
        self.said: list[str] = []
        self.errs: list[str] = []
        self.exits: dict[str, list[int]] = {}  # the first word of the command -> exit codes, then 0
        self.asks = waits.Asks(
            asks_path=tmp_path / "r.asks", answers_path=tmp_path / "r.answers",
            escalation_path=tmp_path / "r.escalation", run_id="r", set_name=SET, now=lambda: self.t,
            command=command, fallback=fallback, retry_s=60.0, run=self.run, err=self.errs.append)
        self.waker = waits.Waker(
            wait_path=tmp_path / "r.waits", wakes_path=tmp_path / "r.wakes", escalation_path=tmp_path / "r.escalation",
            now=lambda: self.t, busy=lambda: self.busy, dispatch=self.dispatch, details=lambda ids: {},
            say=self.said.append, asks=self.asks, **{"watch_s": 30.0, "batch_s": 10**9, "max_wakes_per_hour": 12, **kw})

    def run(self, argv, timeout):
        self.cmds.append(argv)
        codes = self.exits.get(argv[0], [])
        return codes.pop(0) if codes else 0

    def dispatch(self, text):
        self.sent.append(text)
        return f"wake-{len(self.sent)}"

    def ask(self, text="which db?", for_whom="operator", deadline_s=3600.0):
        qid = f"q-{len(self.rows()):08d}"
        asks.append_line(self.tmp / "r.asks", {"id": qid, "event": "asked", "text": text, "for_whom": for_whom,
                                               "at": self.t, "deadline": self.t + deadline_s})
        return qid

    def rows(self):
        return [r for r in asks.read_rows(self.tmp / "r.asks") if r["event"] == "asked"]

    def events(self, qid):
        return [r["event"] for r in asks.read_rows(self.tmp / "r.asks") if r["id"] == qid]

    def answer(self, qid, text="sqlite", by="rich"):
        asks.append_line(self.tmp / "r.answers", {"id": qid, "text": text, "at": self.t, "by": by})

    def step(self, advance=30.0):
        self.t += advance
        return self.waker.step()


def test_a_question_is_delivered_once_and_a_delivered_one_is_not_sent_again(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask("which db?")
    rig.step()
    assert rig.cmds == [["notify", qid, "which db?"]]
    assert rig.events(qid) == ["asked", "delivered"]
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "primary"
    rig.step(), rig.step()
    assert len(rig.cmds) == 1


def test_placeholders_are_filled_per_argument_in_one_pass_with_no_shell(tmp_path):
    rig = Rig(tmp_path, command=("n", "--run={run}", "--set={set}", "{id}|{for_whom}|{deadline}", "{question}; rm -rf"))
    qid = rig.ask("literal {deadline} here", "legatus")
    rig.step()
    (argv,) = rig.cmds
    assert argv[:3] == ["n", "--run=r", f"--set={SET}"] and argv[3].startswith(f"{qid}|legatus|1970-")
    assert argv[4] == "literal {deadline} here; rm -rf"


def test_a_failed_command_is_retried_after_the_retry_delay_then_the_fallback_runs_once(tmp_path):
    rig = Rig(tmp_path, command=("p", "{id}"), fallback=("f", "{id}"))
    rig.exits = {"p": [1, 1, 1]}
    qid = rig.ask()
    rig.step()
    assert [c[0] for c in rig.cmds] == ["p"]
    rig.step(advance=30)
    assert [c[0] for c in rig.cmds] == ["p"], "retried before ask_retry_s"
    rig.step(advance=60)
    rig.step(advance=60)
    assert [c[0] for c in rig.cmds] == ["p", "p", "p", "f"]
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "fallback"
    rig.step(advance=300)
    assert len(rig.cmds) == 4, "a delivered question was sent again"


def test_both_failing_prints_the_question_writes_the_escalation_and_never_resends(tmp_path):
    rig = Rig(tmp_path, command=("p",), fallback=("f",))
    rig.exits = {"p": [1] * 9, "f": [1] * 9}
    qid = rig.ask("which   db?", "legatus")
    for _ in range(4):
        rig.step(advance=60)
    assert [c[0] for c in rig.cmds] == ["p", "p", "p", "f"]
    assert rig.errs == [f'ergon: QUESTION {qid} for legatus: which db? (answer: ergon answer --set {SET} {qid} "<text>")']
    esc = json.loads((tmp_path / "r.escalation").read_text())
    assert qid in esc["reason"] and "which db?" in esc["reason"]
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "stderr"
    rig.step(advance=600)
    assert len(rig.cmds) == 4 and len(rig.errs) == 1


def test_with_no_command_configured_it_goes_straight_to_stderr(tmp_path):
    rig = Rig(tmp_path, command=None)
    qid = rig.ask()
    rig.step()
    assert rig.cmds == [] and len(rig.errs) == 1 and qid in rig.errs[0]
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "stderr"


def test_a_reminder_goes_at_half_the_deadline_through_the_fallback_if_set_else_the_primary(tmp_path):
    rig = Rig(tmp_path, fallback=("f", "{id}", "{question}"))
    qid = rig.ask("which db?", deadline_s=1000)
    rig.step()
    rig.step(advance=400)
    assert len(rig.cmds) == 1
    rig.step(advance=100)
    assert rig.cmds[1] == ["f", qid, "Reminder: which db?"]
    assert rig.events(qid) == ["asked", "delivered", "reminded"]
    rig.step(advance=100)
    assert len(rig.cmds) == 2, "reminded twice"
    (tmp_path / "x").mkdir()
    other = Rig(tmp_path / "x")
    q2 = other.ask(deadline_s=1000)
    other.step()
    other.step(advance=500)
    assert other.cmds[1][0] == "notify" and other.events(q2)[-1] == "reminded"


def test_an_expired_question_wakes_the_primus_once_and_is_closed(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask("which db?", deadline_s=100)
    rig.step()
    assert rig.step(advance=100) == "wake-1"
    assert f"question {qid} got no answer by 1970-" in rig.sent[0] and "which db?" in rig.sent[0]
    assert rig.events(qid)[-1] == "expired"
    assert rig.step(advance=600) is None and len(rig.sent) == 1
    assert rig.waker.active() is False


def test_an_answer_wakes_the_primus_once_with_the_text_and_closes_the_question(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask("which db?")
    rig.step()
    rig.answer(qid, "use  sqlite\nplease")
    assert rig.step() == "wake-1"
    assert f"the operator answered question {qid}: use sqlite please" in rig.sent[0]
    assert rig.events(qid)[-1] == "answered"
    assert rig.step(advance=3000) is None and len(rig.sent) == 1, "an answered question expired too"


def test_an_answer_beats_a_deadline_that_passed_after_it_was_given(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask(deadline_s=100)
    rig.step()
    rig.answer(qid)
    rig.step(advance=500)
    assert "the operator answered" in rig.sent[0] and "no answer" not in rig.sent[0]


def test_an_answer_for_an_unknown_or_closed_id_wakes_nobody(tmp_path, caplog):
    rig = Rig(tmp_path)
    qid = rig.ask()
    rig.step()
    rig.answer("q-nothere")
    with caplog.at_level("WARNING"):
        assert rig.step() is None
    assert "q-nothere" in caplog.text and rig.sent == []
    rig.answer(qid, "first")
    assert rig.step() == "wake-1"
    rig.answer(qid, "second")
    assert rig.step() is None and len(rig.sent) == 1


def test_a_wake_held_while_the_primus_runs_is_not_lost_and_closes_only_when_sent(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask()
    rig.step()
    rig.answer(qid)
    rig.busy = True
    assert rig.step() is None and rig.events(qid)[-1] == "delivered"
    rig.busy = False
    assert rig.step() == "wake-1" and rig.events(qid)[-1] == "answered"
    # a failed dispatch loses nothing either
    q2 = rig.ask("another?")
    rig.step()
    rig.answer(q2)
    orig, rig.waker.dispatch = rig.waker.dispatch, lambda text: (_ for _ in ()).throw(RuntimeError("down"))
    assert rig.step() is None and rig.events(q2)[-1] == "delivered"
    rig.waker.dispatch = orig
    assert rig.step() == "wake-2"


def test_answer_and_expiry_wakes_count_toward_the_cap_and_the_cap_goes_out_through_ask_command(tmp_path):
    rig = Rig(tmp_path, max_wakes_per_hour=2)
    for i in range(2):
        rig.answer(rig.ask(f"q{i}?"))
        rig.step()
        rig.step()
    assert len(rig.sent) == 2
    qid = rig.ask("q3?")
    rig.step()
    rig.answer(qid)
    assert rig.step() is None and rig.waker.capped
    assert len(rig.sent) == 2
    escalation = rig.cmds[-1]
    assert escalation[0] == "notify" and escalation[1] == "escalation" and "woken 2 times" in escalation[2]
    assert rig.waker.active() is False


def test_the_wake_lists_the_questions_still_open_but_not_the_one_it_answers(tmp_path):
    rig = Rig(tmp_path)
    one, two = rig.ask("first?" + "x" * 200, "legatus"), rig.ask("second?")
    rig.step()
    rig.answer(two)
    rig.step()
    text = rig.sent[0]
    assert "Questions still open (1)" in text and f"- {one} (for legatus, until 1970-" in text
    assert "first?" in text and "x" * 200 not in text and "..." in text
    assert two not in text.split("Questions still open")[1]


def test_an_answer_wake_does_not_clear_the_primus_wait(tmp_path):
    rig = Rig(tmp_path)
    (tmp_path / "r.waits").write_text(json.dumps({"id": "w1", "tasks": ["a"], "mode": "any", "settled": [], "prs": [],
                                                   "until": "later", "until_ts": rig.t + 10**6, "note": "my note"}) + "\n")
    qid = rig.ask()
    rig.step()
    rig.answer(qid)
    rig.step()
    assert (tmp_path / "r.waits").exists()
    # PR 141: the wake says the wait stands and gives its note back, so the primus keeps it rather than
    # setting a new one over a note it hasn't seen.
    assert "Your wait still stands" in rig.sent[0] and "my note" in rig.sent[0]
    assert "To wait again" not in rig.sent[0]


def test_an_answer_whose_closing_cant_be_written_is_told_once(tmp_path, monkeypatch):
    # Issue 121: a full disk must not turn one answer into a wake at every step.
    rig = Rig(tmp_path)
    qid = rig.ask()
    rig.step()
    rig.answer(qid)
    real = waits.append_line

    def full(path, row):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(waits, "append_line", full)
    for _ in range(4):
        rig.step()
    assert len(rig.sent) == 1 and rig.waker.active() is False
    monkeypatch.setattr(waits, "append_line", real)
    rig.step()
    assert waits.read_asks(tmp_path / "r.asks")[qid].closed == "answered" and len(rig.sent) == 1


@pytest.mark.parametrize("command", [("notify", "{id}", "{question}"), None])
def test_a_question_is_sent_and_reminded_once_while_the_file_cant_be_written(tmp_path, monkeypatch, command):
    """Issue 38: a send the file didn't take was sent again at every step."""
    rig = Rig(tmp_path, command=command)
    qid = rig.ask("which db?", deadline_s=1000)
    out = lambda: [a[-1] for a in rig.cmds if a[1] == qid] if command else rig.errs  # noqa: E731
    disk = {"full": True}
    real = waits.append_line

    def write(path, row):
        if disk["full"]:
            raise OSError(28, "No space left on device")
        real(path, row)

    monkeypatch.setattr(waits, "append_line", write)
    for _ in range(4):
        rig.step()
    assert len(out()) == 1, "the question was sent again"
    told = [json.loads(line)["reason"] for line in (tmp_path / "r.escalation").read_text().splitlines()]
    assert sum("can't write its question file" in t for t in told) == 1, "told once per outage"
    disk["full"] = False
    rig.step()
    assert rig.events(qid) == ["asked", "delivered"] and len(out()) == 1

    disk["full"] = True  # a second outage, at the reminder
    rig.step(advance=500)
    for _ in range(3):
        rig.step()
    assert len(out()) == 2 and "which db?" in out()[1], "the reminder was sent again"
    told = [json.loads(line)["reason"] for line in (tmp_path / "r.escalation").read_text().splitlines()]
    assert sum("can't write its question file" in t for t in told) == 2
    disk["full"] = False
    rig.step()
    assert rig.events(qid) == ["asked", "delivered", "reminded"] and len(out()) == 2


def test_a_reminder_still_goes_when_the_delivery_isnt_recorded_yet(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    qid = rig.ask("which db?", deadline_s=1000)
    real = waits.append_line

    def full(path, row):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(waits, "append_line", full)
    rig.step()
    rig.step(advance=500)
    rig.step()
    assert [a[2] for a in rig.cmds if a[1] == qid] == ["which db?", "Reminder: which db?"]
    monkeypatch.setattr(waits, "append_line", real)
    rig.step()
    assert rig.events(qid) == ["asked", "delivered", "reminded"]


def test_an_answer_whose_closing_is_torn_is_told_once(tmp_path, monkeypatch):
    # Prudence, PR 143: a short write counted as written, and the retry joined the torn line and was skipped.
    rig = Rig(tmp_path)
    qid = rig.ask()
    rig.step()
    rig.answer(qid)
    real, disk = asks.os.write, ["torn"]

    def write(fd, data):
        if disk[0] == "full":
            raise OSError(28, "No space left on device")
        return real(fd, data[:9] if disk[0] == "torn" else data)

    monkeypatch.setattr(asks.os, "write", write)
    rig.step()
    disk[0] = "full"
    rig.step()
    rig.step()
    disk[0] = "ok"
    for _ in range(3):
        rig.step()
    assert len(rig.sent) == 1
    assert asks.read_asks(tmp_path / "r.asks")[qid].closed == "answered"


def test_a_row_after_a_torn_line_is_read(tmp_path):
    path = tmp_path / "r.asks"
    asks.append_line(path, {"n": 1})
    with path.open("a") as f:
        f.write('{"n": 2, "te')
    asks.append_line(path, {"n": 3})
    asks.append_line(path, {"n": 4})
    assert asks.read_rows(path) == [{"n": 1}, {"n": 3}, {"n": 4}]
    assert path.read_text().count("\n\n") == 0 and path.stat().st_mode & 0o777 == 0o600


def test_an_open_question_keeps_the_run_from_going_quiet(tmp_path):
    rig = Rig(tmp_path)
    assert rig.waker.active() is False
    rig.ask()
    assert rig.waker.active() is True


def test_withdraw_closes_every_open_question_and_a_closed_one_is_not_redelivered(tmp_path):
    rig = Rig(tmp_path)
    one, two = rig.ask("one?"), rig.ask("two?")
    rig.step()
    rig.answer(two)
    rig.step()
    gone = rig.asks.withdraw(rig.t)
    assert [q.id for q in gone] == [one] and rig.events(one)[-1] == "withdrawn"
    assert rig.asks.withdraw(rig.t) == []
    n = len(rig.cmds)
    rig.step(advance=5000)
    assert len(rig.cmds) == n and len(rig.sent) == 1
    # a question withdrawn before it was delivered is never sent
    (tmp_path / "b").mkdir()
    rig2 = Rig(tmp_path / "b")
    rig2.ask()
    rig2.asks.withdraw(rig2.t)
    rig2.step()
    assert rig2.cmds == []


def test_a_restart_resends_nothing_and_still_finds_the_answer(tmp_path):
    rig = Rig(tmp_path)
    qid = rig.ask()
    rig.step()
    again = Rig(tmp_path)  # a new `ergon run` on the same files
    again.t = rig.t
    again.answer(qid)
    assert again.step() == "wake-1" and again.cmds == []


# --- ergon answer ----------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path))
    runs = tmp_path / SET / "runs"
    runs.mkdir(parents=True)
    return runs


def put(runs, run, qid, *events, deadline=None):
    import time
    now = time.time()
    asks.append_line(runs / f"{run}.asks", {"id": qid, "event": "asked", "text": "which db?", "for_whom": "operator",
                                            "at": now, "deadline": deadline or now + 3600})
    for e in events:
        asks.append_line(runs / f"{run}.asks", {"id": qid, "event": e, "at": now})


def test_ergon_answer_finds_the_run_with_the_question_open_and_appends_the_answer(home, monkeypatch, capsys):
    monkeypatch.setenv("USER", "rich")
    put(home, "20261201T000000Z-aaaa", "q-1", "answered")
    put(home, "20261214T000000Z-bbbb", "q-2")
    assert main(["answer", "--set", SET, "q-2", "use", "sqlite"]) == 0
    (row,) = asks.read_answers(home / "20261214T000000Z-bbbb.answers")
    assert row["id"] == "q-2" and row["text"] == "use sqlite" and row["by"] == "rich" and row["at"] > 0
    assert not (home / "20261201T000000Z-aaaa.answers").exists()
    assert "answered question q-2 of run 20261214T000000Z-bbbb" in capsys.readouterr().out


def test_ergon_answer_refuses_unknown_closed_and_expired_questions(home, capsys):
    import time
    put(home, "r1", "q-done", "answered")
    put(home, "r1", "q-gone", "withdrawn")
    put(home, "r1", "q-late", deadline=time.time() - 5)
    assert main(["answer", "--set", SET, "q-nope", "x"]) == 1
    assert "no run of set lab has a question q-nope" in capsys.readouterr().err
    for qid, why in (("q-done", "is answered"), ("q-gone", "is withdrawn"), ("q-late", "expired at")):
        assert main(["answer", "--set", SET, qid, "x"]) == 1
        assert why in capsys.readouterr().err
    assert not (home / "r1.answers").exists()


def test_ergon_answer_with_no_runs_directory_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path))
    assert main(["answer", "--set", "none", "q-1", "x"]) == 1
    assert "no run of set none" in capsys.readouterr().err


def test_escalations_are_appended_so_one_never_hides_another(tmp_path):
    p = tmp_path / "r.escalation"
    waits.write_escalation(p, "question q-1 was not delivered", 1.0)
    waits.write_escalation(p, "woken 12 times in the last hour", 2.0)
    rows = [json.loads(line) for line in p.read_text().splitlines()]
    assert [r["reason"] for r in rows] == ["question q-1 was not delivered", "woken 12 times in the last hour"]
    assert (p.stat().st_mode & 0o777) == 0o600


def test_a_run_that_will_resume_keeps_its_questions_open_and_says_how_to_answer(tmp_path):
    from ergon import run
    rig = Rig(tmp_path)
    qid = rig.ask("which   db?")
    rig.step()
    (line,) = run.open_ask_lines(rig.waker, SET)
    assert f"question {qid} for operator is still open: which db?" in line
    assert f"ergon answer --set {SET} {qid}" in line
    assert rig.events(qid)[-1] == "delivered"  # nothing was withdrawn
    assert run.open_ask_lines(None, SET) == []


def test_a_failing_reminder_tries_the_other_command_then_stderr_and_is_recorded_once(tmp_path):
    rig = Rig(tmp_path, fallback=("f", "{id}", "{question}"))
    rig.exits["f"] = [1] * 100  # the fallback is broken; the primary works
    qid = rig.ask("which db?", deadline_s=1000)
    rig.step()  # delivered by the primary
    for _ in range(4):
        rig.step(advance=500 if _ == 0 else 60)
    assert [c[0] for c in rig.cmds] == ["notify", "f", "f", "f", "notify"]
    assert rig.cmds[-1] == ["notify", qid, "Reminder: which db?"]
    assert rig.events(qid) == ["asked", "delivered", "reminded"]
    rig.step(advance=60)
    assert len(rig.cmds) == 5, "a recorded reminder is not sent again"
    # both broken: stderr, recorded, and then nothing more
    (tmp_path / "b").mkdir()
    two = Rig(tmp_path / "b", fallback=("f", "{id}", "{question}"))
    two.exits["f"] = [1] * 100
    q2 = two.ask(deadline_s=1000)
    two.step()
    two.exits["notify"] = [1] * 100
    for _ in range(4):
        two.step(advance=500 if _ == 0 else 60)
    assert two.errs and two.errs[-1].startswith(f"ergon: REMINDER: QUESTION {q2}")
    assert two.events(q2)[-1] == "reminded"
    n = len(two.cmds)
    two.step(advance=60)
    assert len(two.cmds) == n


def test_ergon_answer_refuses_an_empty_answer(home, capsys):
    put(home, "r1", "q-1")
    for text in ([""], ["  ", " "]):
        assert main(["answer", "--set", SET, "q-1", *text]) == 2
        assert "the answer is empty" in capsys.readouterr().err
    assert not (home / "r1.answers").exists()


def test_a_command_that_times_out_is_not_sent_again_and_is_recorded_unverified(tmp_path):
    # Issue 119: a timeout may have delivered (a slow Slack post), so neither a retry nor the fallback runs.
    rig = Rig(tmp_path, command=("p", "{id}"), fallback=("f", "{id}"))
    timeouts = []
    plain = rig.run

    def run(argv, timeout):
        if argv[0] == "p" and not timeouts:
            timeouts.append(argv)
            plain(argv, timeout)
            return waits.TIMED_OUT
        return plain(argv, timeout)

    rig.asks.run = run
    qid = rig.ask(deadline_s=10_000)
    for _ in range(6):
        rig.step(advance=60)
    assert [c[0] for c in rig.cmds] == ["p"], "a timed-out question was sent again"
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "primary-unverified"
    assert rig.errs == []


def test_a_timed_out_fallback_and_reminder_are_not_repeated(tmp_path):
    rig = Rig(tmp_path, command=("p", "{id}"), fallback=("f", "{id}"))
    rig.exits = {"p": [1, 1, 1]}
    plain = rig.run
    rig.asks.run = lambda argv, timeout: (plain(argv, timeout), waits.TIMED_OUT)[1] if argv[0] == "f" else plain(argv, timeout)
    qid = rig.ask(deadline_s=1000)
    for _ in range(4):
        rig.step(advance=60)
    assert [c[0] for c in rig.cmds] == ["p", "p", "p", "f"]
    assert asks.read_asks(tmp_path / "r.asks")[qid].delivered == "fallback-unverified"
    rig.step(advance=300)  # past half the deadline: the reminder goes through the fallback, which times out
    rig.step(advance=60)
    rig.step(advance=60)
    assert [c[0] for c in rig.cmds] == ["p", "p", "p", "f", "f"], "a timed-out reminder was sent again"
    assert rig.events(qid)[-1] == "reminded" and rig.errs == []


def test_run_command_tells_a_timeout_from_a_command_that_could_not_start(tmp_path):
    assert waits.run_command([str(tmp_path / "no-such-command")]) == -1
    assert waits.run_command(["sleep", "5"], timeout=0.2) is waits.TIMED_OUT
    assert waits.run_command(["true"]) == 0


def test_reaching_the_open_question_cap_tells_the_operator_once(tmp_path):
    # Issue 126: the ledger refuses past the cap; the run tells the operator when it is reached.
    rig = Rig(tmp_path, command=("p", "{id}", "{question}"))
    rig.asks.max_open = 2
    rig.ask("one?")
    rig.step()
    assert not (tmp_path / "r.escalation").exists()
    q2 = rig.ask("two?")
    rig.step()
    rig.step()
    esc = [json.loads(line) for line in (tmp_path / "r.escalation").read_text().splitlines()]
    assert len(esc) == 1 and "2 questions open (the cap is 2)" in esc[0]["reason"] and "two?" in esc[0]["reason"]
    told = [c for c in rig.cmds if c[1] == "escalation"]
    assert len(told) == 1 and "the cap is 2" in told[0][2]
    rig.answer(q2)
    rig.step()  # the answer wakes the primus and closes q2
    rig.step()  # one question open: below the cap again
    rig.ask("three?")
    rig.step()
    rig.step()
    assert len([c for c in rig.cmds if c[1] == "escalation"]) == 2, "told again after dropping below and climbing back"


def test_an_all_wait_still_counts_a_settle_after_an_answer_wakes_the_primus_in_between(tmp_path):
    # Issue 122: the answer's wake clears the unreported settles but not the wait.
    rig = Rig(tmp_path)
    (tmp_path / "r.waits").write_text(json.dumps({"id": "w1", "tasks": ["a", "b"], "mode": "all", "settled": [],
                                                  "prs": [], "until": "later", "until_ts": rig.t + 10**6,
                                                  "set_at": rig.t, "note": ""}) + "\n")
    qid = rig.ask()
    rig.step()
    rig.waker.add([{"task_id": "a", "state": "completed", "at": rig.t}])
    rig.answer(qid)
    assert rig.step() == "wake-1" and "answered question" in rig.sent[0]
    assert (tmp_path / "r.waits").exists(), "the answer's wake did not clear the wait"
    rig.waker.add([{"task_id": "b", "state": "completed", "at": rig.t}])
    assert rig.step() == "wake-2"
    assert "all 2 task(s) you waited for have settled" in rig.sent[1]
