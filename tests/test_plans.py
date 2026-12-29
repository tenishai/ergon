"""Plans that outlive one run: `ergon plan new` and the primus's `propose_plan` (issue 121)."""
from __future__ import annotations

import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ergon import cli, plans, run
from ergon import ledger_mcp as lm
from ergon.cli import main, run_up
from ergon.config import load_brief
from ergon.state import Holder, StateDir
from ergon.suite import Suite
from ergon.supervisor import Supervisor

from test_ledger_mcp import TOKEN
from test_run_primus import BRIEF, Specs, make_set, suites

ISSUE = {"key": "a", "title": "A", "brief": "b", "acceptance": [{"text": "t", "verify": "v"}],
         "done_kind": "check", "done_check": "make test"}


class Work:
    """cabal's /work routes, as far as the ledger uses them."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, dict | None]] = []
        self.answer: tuple[int, dict] = (200, {"plan": {"id": "p1", "state": "proposed",
                                                        "issues": [{"position": 1, "id": "i1", "title": "A"}]}})


@pytest.fixture
def cabal():
    fake = Work()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["Authorization"] == f"Bearer {TOKEN}"
            fake.asked.append(("POST", self.path, body))
            code, out = fake.answer
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield fake
    srv.shutdown()


@pytest.fixture
def ledger(cabal, tmp_path, monkeypatch):
    monkeypatch.setattr(lm.Ledger, "_open_tasks", lambda self, root: [])
    return lm.Ledger(lm.Config.from_env({
        "ERGON_CABAL_URL": cabal.url, "ERGON_LEDGER_TOKEN": TOKEN, "ERGON_RUN_ID": "r1", "ERGON_PRIMUS": "primus",
        "ERGON_ROOT_TASK": "root", "ERGON_FINISH_FILE": str(tmp_path / "r1.finish")}))


def planning(tmp_path):
    plans.write_job(tmp_path / "r1.plan", {"mode": "new"})


def test_a_proposed_plan_is_stored_in_cabal_and_noted_beside_the_run(cabal, ledger, tmp_path):
    out = ledger.propose_plan("T", "G", [ISSUE])
    assert cabal.asked == [("POST", "/work/plans", {"title": "T", "goal": "G", "issues": [ISSUE], "agent": "primus"})]
    assert out["plan_id"] == "p1" and out["issues"] == [{"position": 1, "id": "i1", "title": "A"}]
    assert "You can't" in out["next"]
    noted = tmp_path / "r1.proposed"
    assert plans.proposed(noted) == ["p1"] and stat.S_IMODE(noted.stat().st_mode) == 0o600


@pytest.mark.parametrize(("code", "detail", "said"), [
    (404, "Not Found", "this cabal has no plans"),
    (404, "no plan 'p0'", "no plan 'p0'"),
    (422, "issues 'a' and 'b' both own x.py; make one need the other", "both own x.py"),
])
def test_a_refusal_says_why_and_notes_nothing(cabal, ledger, tmp_path, code, detail, said):
    cabal.answer = (code, {"detail": detail})
    with pytest.raises(lm.ToolError, match=said):
        ledger.propose_plan("T", "G", [ISSUE], replaces="p0")
    assert plans.proposed(tmp_path / "r1.proposed") == []


def test_a_planning_run_changes_its_plan_by_replacing_it(cabal, ledger, tmp_path):
    planning(tmp_path)
    ledger.propose_plan("T", "G", [ISSUE])
    with pytest.raises(lm.ToolError, match="already proposed plan p1"):
        ledger.propose_plan("T", "G", [ISSUE])
    ledger.propose_plan("T2", "G", [ISSUE], replaces="p1")
    assert cabal.asked[-1][2]["replaces"] == "p1" and len(cabal.asked) == 2


def test_a_planning_run_does_not_finish_without_a_plan(cabal, ledger, tmp_path):
    planning(tmp_path)
    with pytest.raises(lm.ToolError, match="none was proposed"):
        ledger.finish("s")
    assert not (tmp_path / "r1.finish").exists()
    ledger.propose_plan("T", "G", [ISSUE])
    assert "done-check" not in ledger.finish("s")["next"]
    assert (tmp_path / "r1.finish").exists()


def test_force_ends_a_planning_run_that_has_nothing_to_plan(ledger, tmp_path):
    planning(tmp_path)
    assert ledger.finish("nothing to do", force=True)["recorded"]


def test_a_job_file_that_cannot_be_read_is_not_taken_for_an_ordinary_run(ledger, tmp_path):
    (tmp_path / "r1.plan").write_text("{")
    with pytest.raises(lm.ToolError, match="can't tell what this run is for"):
        ledger.finish("s")
    assert not (tmp_path / "r1.finish").exists()


def test_every_issue_field_the_tool_offers_is_described():
    schema = next(t for t in lm._TOOLS if t["name"] == "propose_plan")["inputSchema"]
    issue = schema["properties"]["issues"]["items"]
    assert set(issue["properties"]) == {"key", "title", "brief", "acceptance", "non_goals", "files", "needs", "repo",
                                        "done_kind", "done_check"}  # cabal's IssueBody: it refuses any other
    assert issue["additionalProperties"] is False


# --- ergon plan new ----------------------------------------------------------------------

def test_the_planning_brief_keeps_the_header_and_puts_the_note_first(tmp_path):
    source = tmp_path / "goal.md"
    source.write_text(BRIEF)
    state = StateDir("t", root=tmp_path / "home")
    path = plans.planning_brief(state, source)
    got, was = load_brief(path), load_brief(source)
    assert (got.agent, got.budget, got.done_check, got.done_repo) == (was.agent, was.budget, was.done_check, was.done_repo)
    assert got.body.startswith("This run writes a plan and builds nothing.") and got.body.endswith("Do the thing.")
    assert got.sha256 != was.sha256  # so it never resumes, or is resumed by, a run that does the work
    assert plans.planning_brief(state, source) == path


def plan_run(tmp_path, propose: bool):
    s = make_set(tmp_path)
    state = StateDir("t", root=tmp_path / "home")
    state.ensure()
    (state.cabal_home / "token").write_text(TOKEN + "\n")
    (tmp_path / "goal.md").write_text(BRIEF)
    sup = Specs(Supervisor(state))
    base = suites(s, state, sup, Suite)

    class Planner(base):
        def cbl(self, *args, timeout=30):
            if args[0] == "dispatch":
                finish = Path(sup.specs["primus"].env["ERGON_FINISH_FILE"])
                assert plans.read_job(finish.with_suffix(".plan")) == {"mode": "new"}  # there before the first turn
                if propose:
                    finish.with_suffix(".proposed").write_text('{"plan": "p1"}\n')
            return super().cbl(*args, timeout=timeout)

    def never(*a):
        raise AssertionError("a planning run doesn't run the done-check")

    rc = run.execute(s, state, plans.planning_brief(state, tmp_path / "goal.md"), sup, run_up,
                     run.make_suite_class(Planner), drain=lambda st: None, check=never, safety_s=0.5,
                     questions=lambda st: [], job={"mode": "new"},
                     watch=run.FinishWatch(idle_gap_s=0.1, busy=lambda st, agent: False,
                                           tree=lambda *a: {"open": []}, wake_open=lambda *a: False))
    [record] = (state.root / "runs").glob("*.json")
    return rc, json.loads(record.read_text())


def test_a_planning_run_is_done_when_it_proposed_a_plan(tmp_path, capfd):
    rc, record = plan_run(tmp_path, propose=True)
    assert (rc, record["outcome"]) == (0, "done")
    assert "plan p1 is proposed; nothing starts until you approve it" in capfd.readouterr().out


def test_a_planning_run_with_no_plan_failed(tmp_path):
    rc, record = plan_run(tmp_path, propose=False)
    assert (rc, record["outcome"]) == (1, "no-plan")


def test_only_a_primus_can_write_a_plan(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    make_set(tmp_path)
    (tmp_path / "goal.md").write_text(BRIEF.replace('"primus"', '"worker"'))
    assert main(["plan", "new", str(tmp_path / "ergon.toml"), "--brief", str(tmp_path / "goal.md")]) == cli.EX_CONFIG
    assert "worker can't write a plan" in capfd.readouterr().err


# --- ergon plan show, approve, ... -------------------------------------------------------

@pytest.fixture
def set_with_cbl(tmp_path, monkeypatch):
    """A set, and a stand-in for `cbl` that records what it was called with. `work` is an unknown command
    while the file `old` exists, as in a cabal without plans."""
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    make_set(tmp_path)
    cbl = tmp_path / "cbl"
    cbl.write_text(f'#!/bin/sh\nif [ "$2" = --help ]; then [ ! -e {tmp_path}/old ]; exit; fi\n'
                   f'echo "$CABAL_URL $*" >> {tmp_path}/calls\necho shown\nexit 3\n')
    cbl.chmod(0o755)
    monkeypatch.setattr(cli, "tool", lambda name: str(cbl))
    started = []
    monkeypatch.setattr(cli.CabalOnly, "start_cabal", lambda self: started.append(self.s.cabal_review))
    monkeypatch.setattr(cli.CabalOnly, "login", lambda self: None)
    return tmp_path, started


def test_a_plan_command_starts_cabal_alone_when_the_set_is_down(set_with_cbl, capfd):
    tmp_path, started = set_with_cbl
    assert main(["plan", "show", str(tmp_path / "ergon.toml"), "p1", "--full"]) == 3  # cbl's own exit code
    assert started == [None]
    assert (tmp_path / "calls").read_text().split(" ", 1)[1] == "work show p1 --full\n"
    out = capfd.readouterr()
    assert out.out == "shown\n" and "starting its cabal" in out.err  # so --json stays JSON


def test_a_plan_command_uses_the_cabal_that_is_up(set_with_cbl, monkeypatch):
    tmp_path, started = set_with_cbl
    state = StateDir("t")
    state.ensure()
    state.record(Holder("ergon", 1, 1, None, ["ergon", "up"], 0.0))
    monkeypatch.setattr(cli, "is_ergon_up", lambda h: True)
    assert main(["plan", "list", str(tmp_path / "ergon.toml")]) == 3
    assert started == [] and "work list" in (tmp_path / "calls").read_text()


def test_a_cabal_without_plans_is_named_and_not_started(set_with_cbl, capfd):
    tmp_path, started = set_with_cbl
    (tmp_path / "old").touch()
    assert main(["plan", "list", str(tmp_path / "ergon.toml")]) == cli.EX_CONFIG
    assert "this cabal has no plans" in capfd.readouterr().err and started == [] and not (tmp_path / "calls").exists()


def test_a_plan_is_not_started_on_a_cabal_without_plans(set_with_cbl, monkeypatch, capfd):
    tmp_path, started = set_with_cbl
    (tmp_path / "old").touch()
    (tmp_path / "goal.md").write_text(BRIEF)
    monkeypatch.setattr(run, "execute", lambda *a, **kw: pytest.fail("a model would run for nothing"))
    brief = ["--brief", str(tmp_path / "goal.md")]
    for command in (["plan", "new"], ["run", "--plan", "p1"]):
        assert main([*command, str(tmp_path / "ergon.toml"), *brief]) == cli.EX_CONFIG
        assert "this cabal has no plans" in capfd.readouterr().err
    assert started == []


def test_a_running_plan_command_counts_as_a_live_set(monkeypatch):
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_cmdline", lambda pid: "python /bin/ergon plan new x.toml")
    assert cli.is_ergon_up(Holder("ergon", 1, 1, None, ["/bin/ergon", "plan", "new", "x.toml"], 0.0))
