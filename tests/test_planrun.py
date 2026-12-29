"""`ergon run --plan`: the run loop's side of a plan, and the primus's tools for it (issue 121)."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ergon import cli, planrun, plans, run
from ergon import ledger_mcp as lm
from ergon.cli import main, run_up
from ergon.config import ConfigError, load_brief
from ergon.run import CheckResult
from ergon.state import StateDir
from ergon.suite import Suite
from ergon.supervisor import Supervisor

from test_ledger_mcp import TOKEN
from test_run_primus import BRIEF, Specs, make_set, suites
from test_waits import Rig as WakeRig

SHA = "a" * 40
OK = CheckResult(True, "", SHA, 0, "b" * 64)
FAILED = CheckResult(False, "exit 1\nboom", SHA, 1, "b" * 64)


def issue(position=1, state="open", **kw):
    who = {"open": "lead", "in_review": "lead", "claimed": "wright-a", "blocked": "operator"}.get(state)
    return {"id": f"i{position}", "position": position, "title": f"T{position}", "brief": "Write the parser.",
            "acceptance": [{"id": "A1", "text": "it parses", "verify": "make test"}], "non_goals": ["No CLI."],
            "files": ["parse.py"], "repo": None, "branch": None, "pr": None, "failed_tries": 0, "failures": [],
            "blocked_reason": None, "done_kind": "check", "done_check": "make test", "needs": [], "state": state,
            "ready": state == "open", "next": {"who": who, "why": "start it"} if who else None, **kw}


def plan_of(*issues, state="approved"):
    return {"id": "p1", "title": "Parser", "goal": "Parse it all.", "state": state, "paused_reason": None,
            "issues": list(issues)}


class Cabal:
    """cabal's /work routes: answers every one with `plan`, and does what a check or a block does to it."""

    def __init__(self):
        self.plan = plan_of(issue())
        self.posts: list[tuple[str, dict]] = []
        self.refuse: tuple[int, str] | None = None
        self.running: list[str] = []  # task ids

    def post(self, path, body):
        self.posts.append((path, body))
        if path.endswith("/abort"):
            tid = path.split("/")[-2]
            self.running.remove(tid)
            next(i for i in self.plan["issues"] if i.get("task_id") == tid).update(state="open", task_id=None)
            return
        row = next(i for i in self.plan["issues"] if i["id"] == path.split("/")[-2])
        if path.endswith("/check") and body["exit_code"] == 0:
            row.update(state="done", ready=False, next=None)
            if all(i["state"] == "done" for i in self.plan["issues"]):
                self.plan["state"] = "done"
        elif path.endswith("/block"):
            row.update(state="blocked", ready=False, next={"who": body.get("on", "operator"), "why": body["reason"]})
        elif path.endswith("/pr"):
            row.update(pr=body["pr"], branch=body.get("branch"))


@pytest.fixture
def cabal():
    fake = Cabal()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self):
            assert self.headers["Authorization"] == f"Bearer {TOKEN}"
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            code, out = 200, None
            if fake.refuse:
                code, out = fake.refuse[0], {"detail": fake.refuse[1]}
            elif self.command == "POST":
                fake.post(self.path, json.loads(body or b"{}"))
            elif self.path == "/admin/tasks/running":
                out = {"tasks": [{"task_id": t} for t in fake.running]}
            data = json.dumps(out or {"plan": fake.plan}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = answer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield fake
    srv.shutdown()


@pytest.fixture
def state(cabal, tmp_path, monkeypatch):
    st = StateDir("t", root=tmp_path / "home")
    st.ensure()
    (st.cabal_home / "token").write_text(TOKEN + "\n")
    monkeypatch.setattr(planrun, "cabal_url", lambda s: cabal.url)
    return st


@pytest.fixture
def pr(state, tmp_path):
    """A PlanRun whose check answers `pr.result` and notes the commands it ran in `pr.ran`."""
    ran = []

    def check(command, stop):
        ran.append(command)
        return p.result
    p = planrun.PlanRun("p1", state, tmp_path / "r1.json", tmp_path, check, say=lambda text: None, look_s=0.0)
    p.ran, p.result = ran, OK
    return p


def settle(p):
    """Steps until the check that was asked for is told; what the steps said."""
    said, until = [], time.monotonic() + 10
    while time.monotonic() < until:
        said += p.step(time.monotonic())
        if not p.busy():
            return said
        time.sleep(0.01)
    raise AssertionError("the check never ended")


def ask(tmp_path, n=1):
    lm.append_line(plans.checks_file_for(tmp_path / "r1.json"), {"id": f"c{n}", "issue": f"i{n}"})


def test_the_end_of_a_run_cancels_only_what_still_runs_on_the_plan(cabal, pr):
    cabal.plan = plan_of(issue(state="claimed", task_id="t1"), issue(2, "claimed", task_id="t2"), issue(3, task_id=None))
    cabal.running = ["t1", "t-other"]  # t2 waits for a person's answer, so cabal doesn't list it as running
    result = run.Result()
    run.end_plan(pr, result)
    assert [p for p, _ in cabal.posts] == ["/admin/tasks/t1/abort"]
    assert [i["state"] for i in cabal.plan["issues"]] == ["open", "claimed", "open"]
    assert any("issue 1 (T1) [open]" in line for line in result.report)


def test_a_cancel_that_fails_does_not_hide_where_the_plan_stands(cabal, pr, monkeypatch):
    cabal.plan = plan_of(issue(state="claimed", task_id="t1"))
    monkeypatch.setattr(pr, "let_go", lambda: (_ for _ in ()).throw(planrun.CabalError("gone")))
    result = run.Result()
    run.end_plan(pr, result)
    assert result.plan_state == "approved" and len(result.report) == 1


# --- checks ------------------------------------------------------------------------------

def test_a_check_that_passes_is_reported_with_its_commit_and_the_primus_is_told(cabal, pr, tmp_path):
    cabal.plan = plan_of(issue(state="in_review"), issue(2))
    ask(tmp_path)
    assert pr.busy()
    said = settle(pr)
    assert cabal.posts == [("/work/issues/i1/check", {"command": "make test", "exit_code": 0, "sha": SHA,
                                                     "output_sha256": "b" * 64})]
    assert said == [f"the check of issue 1 (T1) passed at {SHA[:12]}: the issue is done"]
    assert plans.read_checks(plans.checks_file_for(pr.record_path)) == []


def test_a_check_that_fails_is_reported_too_and_its_output_reaches_the_primus(cabal, pr, tmp_path):
    cabal.plan = plan_of(issue(state="in_review"))
    pr.result = FAILED
    ask(tmp_path)
    assert settle(pr) == ["the check of issue 1 (T1) failed: exit 1\nboom"]
    assert cabal.posts[0][1]["exit_code"] == 1


def test_a_check_that_never_ran_is_not_reported_as_a_result(cabal, pr, tmp_path):
    pr.result = CheckResult(False, "git fetch failed: no route")
    ask(tmp_path)
    assert settle(pr) == ["the check of issue 1 (T1) couldn't be run: git fetch failed: no route"]
    assert cabal.posts == []


def test_a_check_for_another_repository_is_not_run_here(cabal, pr, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:Acme/one.git"], check=True)
    assert planrun.origin(tmp_path) == "Acme/one"
    cabal.plan = plan_of(issue(state="in_review", repo="acme/two"))
    ask(tmp_path)
    assert "is about acme/two" in settle(pr)[0] and pr.ran == []
    cabal.plan = plan_of(issue(state="in_review", repo="acme/ONE"))
    ask(tmp_path, 1)
    lm.append_line(plans.checks_file_for(pr.record_path), {"id": "again", "issue": "i1"})
    settle(pr)
    assert pr.ran == ["make test"]


def test_a_check_cut_off_by_the_end_of_the_run_is_run_again_by_the_next(cabal, pr, tmp_path):
    started = threading.Event()

    def check(command, stop):
        started.set()
        while not stop():
            time.sleep(0.01)
        return CheckResult(False, "the check was stopped", SHA)
    pr.check = check
    ask(tmp_path)
    pr.step(time.monotonic())
    assert started.wait(5)
    pr.close()
    assert cabal.posts == [] and len(plans.read_checks(plans.checks_file_for(pr.record_path))) == 1


def test_a_stopped_done_check_is_killed_with_everything_it_started(tmp_path):
    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(tmp_path / "clone")], check=True)
    seen = []

    def stop():
        seen.append(1)
        return len(seen) > 1
    t0 = time.monotonic()
    res = run.run_done_check(tmp_path / "clone", "sleep 60 & sleep 60", should_stop=stop)
    assert res.detail == "the check was stopped" and res.exit_code is None and time.monotonic() - t0 < 20
    ok = run.run_done_check(tmp_path / "clone", "sleep 1.2; echo hi", should_stop=lambda: False)
    assert ok.passed and ok.exit_code == 0


# --- before the work ---------------------------------------------------------------------

def test_a_check_that_passes_before_the_work_blocks_its_issue_and_asks_once(cabal, pr):
    cabal.plan = plan_of(issue(), issue(2, done_kind="pr_merged", done_check=None), issue(3, failed_tries=1))
    pr.try_checks(cabal.plan, lambda: False)
    assert [p for p, _ in cabal.posts] == ["/work/issues/i1/block"] and "already passes" in cabal.posts[0][1]["reason"]
    cabal.plan["issues"][0].update(state="open")  # the person unblocked it: do it anyway
    pr.try_checks(cabal.plan, lambda: False)
    assert len(cabal.posts) == 1 and pr.ran == ["make test"]


def test_a_check_that_fails_before_the_work_is_as_it_should_be(cabal, pr):
    pr.result = FAILED
    pr.try_checks(cabal.plan, lambda: False)
    pr.try_checks(cabal.plan, lambda: False)
    assert cabal.posts == [] and pr.ran == ["make test"]


def test_a_check_that_could_not_be_tried_is_tried_by_the_next_run(cabal, pr):
    pr.result = CheckResult(False, "git fetch failed")
    pr.try_checks(cabal.plan, lambda: False)
    pr.try_checks(cabal.plan, lambda: False)
    assert len(pr.ran) == 2


# --- news --------------------------------------------------------------------------------

def test_the_primus_hears_of_issues_that_can_start_now_and_could_not_before(cabal, pr):
    cabal.plan = plan_of(issue(), issue(2, ready=False, next={"who": "nobody", "why": "waits for 1"}),
                         issue(3, "blocked", next={"who": "sam", "why": "?"}), issue(4, "claimed"))
    assert pr.step(1.0) == []  # the first look of a new run: the primus reads the plan itself
    for i in cabal.plan["issues"][1:]:
        i.update(state="open", ready=True)
    assert pr.step(2.0) == ["issue 2 (T2) can start now", "issue 3 (T3) can start now"]  # 4: its task's end told it
    assert pr.step(3.0) == []


def test_a_resumed_run_says_what_can_start_and_the_plans_end_is_said_once(cabal, pr):
    pr.resumed = True
    assert pr.step(1.0) == ["issue 1 (T1) can start now"]
    cabal.plan["state"] = "done"
    cabal.plan["issues"][0].update(state="done", ready=False)
    assert pr.step(2.0) == ["the plan is done: finish the run"] and pr.step(3.0) == []


def test_a_cabal_that_does_not_answer_is_looked_at_again(cabal, pr):
    pr.resumed = True
    cabal.refuse = (500, "down")
    assert pr.step(1.0) == []
    cabal.refuse = None
    assert pr.step(2.0) == ["issue 1 (T1) can start now"]


def test_news_wakes_the_primus_once_and_leaves_its_wait_alone(tmp_path):
    rig = WakeRig(tmp_path)
    rig.wait(tasks=["a"])
    rig.waker.news.append("issue 2 (T2) can start now")
    assert rig.waker.active() and rig.step() == "wake-1" and "issue 2 (T2) can start now" in rig.sent[0]
    assert (tmp_path / "r.waits").exists() and rig.waker.news == []
    assert rig.step(600.0) is None
    rig.settle("a")
    assert rig.step() == "wake-2"


def test_news_that_could_not_be_sent_is_sent_later(tmp_path):
    rig = WakeRig(tmp_path)
    rig.fail_dispatch = True
    rig.waker.news.append("issue 2 (T2) can start now")
    assert rig.step() is None and rig.waker.news
    rig.fail_dispatch = False
    assert rig.step(600.0) == "wake-1"
    assert "can start now" in rig.sent[0] and rig.waker.news == []


# --- the primus's tools ------------------------------------------------------------------

@pytest.fixture
def ledger(cabal, tmp_path, monkeypatch):
    monkeypatch.setattr(lm.Ledger, "_open_tasks", lambda self, root: [])
    plans.write_job(tmp_path / "r1.plan", {"mode": "run", "plan": "p1"})
    return lm.Ledger(lm.Config.from_env({
        "ERGON_CABAL_URL": cabal.url, "ERGON_LEDGER_TOKEN": TOKEN, "ERGON_RUN_ID": "r1", "ERGON_PRIMUS": "primus",
        "ERGON_ROOT_TASK": "root", "ERGON_FINISH_FILE": str(tmp_path / "r1.finish")}))


def test_plan_shows_where_each_issue_stands_and_one_in_full(cabal, ledger):
    cabal.plan = plan_of(issue(), issue(2, needs=["i1"], ready=False))
    out = ledger.plan()
    assert out["goal"] == "Parse it all." and [i["needs"] for i in out["issues"]] == [[], [1]]
    assert "brief" not in out["issues"][0]
    assert ledger.plan("2")["brief"] == ledger.plan("i2")["brief"] == "Write the parser."
    with pytest.raises(lm.ToolError, match="no issue '7'; it has 1 to 2"):
        ledger.plan("7")


def test_a_check_is_asked_for_once_until_it_is_done(ledger, tmp_path):
    path = plans.checks_file_for(tmp_path / "r1.json")
    ledger.run_check("1")
    ledger.run_check("i1")
    [row] = plans.read_checks(path)
    assert row["issue"] == "i1"
    lm.append_line(path, {"done": row["id"]})
    ledger.run_check("1")
    assert len(plans.read_checks(path)) == 1


@pytest.mark.parametrize(("row", "said"), [
    (issue(done_kind="pr_merged", done_check=None), "it has no check"),
    (issue(state="claimed"), "is claimed"),
])
def test_a_check_that_makes_no_sense_is_refused(cabal, ledger, tmp_path, row, said):
    cabal.plan = plan_of(row)
    with pytest.raises(lm.ToolError, match=said):
        ledger.run_check("1")
    assert plans.read_checks(plans.checks_file_for(tmp_path / "r1.json")) == []


def test_record_pr_and_block_issue_reach_cabal(cabal, ledger):
    assert ledger.record_pr("1", 12, "feat/x")["pr"] == 12
    ledger.block_issue("1", "Which grammar?", "sam")
    assert cabal.posts == [("/work/issues/i1/pr", {"pr": 12, "agent": "primus", "branch": "feat/x"}),
                           ("/work/issues/i1/block", {"reason": "Which grammar?", "agent": "primus", "on": "sam"})]


def test_the_run_does_not_finish_while_an_issue_is_the_primuss(cabal, ledger, tmp_path):
    with pytest.raises(lm.ToolError, match="still yours to act on: issue 1: start it"):
        ledger.finish("s")
    ledger.run_check("1")
    with pytest.raises(lm.ToolError, match="hasn't finished"):
        ledger.finish("s")
    assert not (tmp_path / "r1.finish").exists()
    assert ledger.finish("left for tomorrow", force=True)["recorded"]


def test_the_run_finishes_when_the_rest_waits_for_a_person(cabal, ledger):
    cabal.plan = plan_of(issue(state="done"), issue(2, "blocked"))
    assert "the next run carries on" in ledger.finish("s")["next"]


def test_an_ordinary_run_has_no_issues(ledger, tmp_path):
    (tmp_path / "r1.plan").unlink()
    with pytest.raises(lm.ToolError, match="doesn't work through a plan"):
        ledger.run_check("1")
    with pytest.raises(lm.ToolError, match="has no plan"):
        ledger.plan()


def test_the_worker_gets_the_approved_text_word_for_word_and_the_notes_apart():
    row = issue(brief="Line one.\n\n  indented `x`", done_kind="pr_merged", done_check=None, repo="acme/one")
    text = lm.issue_brief(plan_of(row), row, "Use branch b.")
    approved, _, how = text.partition("## How this task goes")
    for part in ("Line one.\n\n  indented `x`", "Parse it all.", "A1: it parses (checked by: make test)", "- No CLI.", "- parse.py"):
        assert part in approved
    assert "Use branch b." in how and "Use branch b." not in approved and "Open a pull request in acme/one" in how


@pytest.mark.parametrize(("tries", "said", "unsaid"), [
    (1, "Continue branch feat/x (pull request 4).", "last try"),
    (2, "Start again from the default branch", "Continue branch"),
])
def test_the_third_try_starts_over_and_every_retry_knows_why_the_others_failed(tries, said, unsaid):
    row = issue(branch="feat/x", pr=4, failed_tries=tries, failures=["it timed out"])
    text = lm.issue_brief(plan_of(row), row, "n")
    assert said in text and unsaid not in text and "- it timed out" in text


def test_create_task_claims_the_issue_and_sends_its_text(ledger, monkeypatch):
    sent = []

    def capture(self, target, text, metadata, notify=False):
        sent.append((target, text, metadata))
        return {"id": "t1", "status": {"state": "TASK_STATE_SUBMITTED"}}
    monkeypatch.setattr(lm.Ledger, "_send", capture)
    monkeypatch.setattr(lm.Ledger, "_resolve_target", lambda self, name: (name, {}))
    ledger.create_task("wright-a", "look at x", issue="1")
    [(target, text, metadata)] = sent
    assert target == "wright-a" and "Write the parser." in text and "look at x" in text
    assert metadata["cabal_work_issue"] == "i1"


# --- ergon run --plan --------------------------------------------------------------------

def test_the_brief_of_a_plans_runs_is_the_goals_header_and_stays_the_same(state, tmp_path):
    source = tmp_path / "goal.md"
    source.write_text(BRIEF)
    planning = load_brief(plans.planning_brief(state, source))
    with pytest.raises(ConfigError, match="doesn't have the brief plan p1 was made from"):
        plans.run_brief(state, "p1", None)
    plans.keep_goal(state, "p1", planning.text)
    path = plans.run_brief(state, "p1", None)
    got = load_brief(path)
    assert (got.agent, got.budget, got.done_check) == (planning.agent, planning.budget, planning.done_check)
    assert got.body.startswith("This run works through plan p1") and "Do the thing" not in got.body
    assert load_brief(plans.run_brief(state, "p1", source)).sha256 == got.sha256  # so a cut-off run resumes
    with pytest.raises(ConfigError, match="not a plan id"):
        plans.run_brief(state, "../x", None)


def test_both_briefs_name_the_agents_the_primus_can_send_work_to(state, tmp_path):
    source = tmp_path / "goal.md"
    source.write_text(BRIEF)
    s = make_set(tmp_path)
    said = "The agents you can send work to: `worker`."
    planning = load_brief(plans.planning_brief(state, source, s)).body
    assert said in planning and planning.index(said) < planning.index("The goal:")
    assert said in load_brief(plans.run_brief(state, "p1", source, s)).body
    assert "send work to" not in load_brief(plans.planning_brief(state, source)).body


def plan_run(cabal, state, tmp_path, monkeypatch, check=OK):
    """`execute` on plan p1 with a primus that finishes in its first turn. (exit code, record, was it dispatched)."""
    s = make_set(tmp_path)
    (tmp_path / "goal.md").write_text(BRIEF)
    sup = Specs(Supervisor(state))
    sent = []

    class Suite_(suites(s, state, sup, Suite)):
        def cbl(self, *args, timeout=30):
            if args[0] == "dispatch":
                sent.append(args)
            return super().cbl(*args, timeout=timeout)
    monkeypatch.setattr(run, "run_done_check", lambda *a, **kw: FAILED)  # the issues' checks
    rc = run.execute(s, state, plans.run_brief(state, "p1", tmp_path / "goal.md"), sup, run_up, run.make_suite_class(Suite_),
                     drain=lambda st: None, check=lambda *a: check, safety_s=0.5, questions=lambda st: [],
                     job={"mode": "run", "plan": "p1"},
                     watch=run.FinishWatch(idle_gap_s=0.1, busy=lambda st, agent: False,
                                           tree=lambda *a: {"open": []}, wake_open=lambda *a: False))
    [record] = (state.root / "runs").glob("*.json")
    return rc, json.loads(record.read_text()), bool(sent)


def test_a_run_that_leaves_work_exits_75_and_says_what_and_who(cabal, state, tmp_path, monkeypatch, capfd):
    cabal.plan = plan_of(issue(state="done"), issue(2, "blocked", next={"who": "operator", "why": "which grammar?"}))
    rc, record, sent = plan_run(cabal, state, tmp_path, monkeypatch)
    assert (rc, record["outcome"], sent) == (75, "plan-open", True)
    out = capfd.readouterr()
    assert "issue 2 (T2) [blocked] next: operator, which grammar?" in out.out and "ergon run --plan p1" in out.err


@pytest.mark.parametrize(("check", "want"), [(OK, 0), (FAILED, run.EX_CHECK_FAILED)])
def test_a_finished_plan_is_decided_by_the_done_check_with_nothing_dispatched(cabal, state, tmp_path, monkeypatch, capfd, check, want):
    cabal.plan = plan_of(issue(state="done"), state="done")
    rc, record, sent = plan_run(cabal, state, tmp_path, monkeypatch, check)
    assert (rc, sent) == (want, False)
    assert record["outcome"] == ("check-failed" if want else "done")
    out = capfd.readouterr()
    assert "every issue of the plan is finished" in out.out + out.err


def test_a_plan_nobody_approved_is_not_started(cabal, state, tmp_path, monkeypatch, capfd):
    cabal.plan = plan_of(issue(), state="proposed")
    rc, record, sent = plan_run(cabal, state, tmp_path, monkeypatch)
    assert (rc, record["outcome"], sent) == (1, "refused", False)
    assert "isn't approved" in capfd.readouterr().err and cabal.posts == []


def test_a_cabal_without_plans_starts_nothing_and_is_named(cabal, state, tmp_path, monkeypatch, capfd):
    cabal.refuse = (404, "Not Found")
    rc, _, sent = plan_run(cabal, state, tmp_path, monkeypatch)
    assert (rc, sent) == (1, False) and "this cabal has no plans" in capfd.readouterr().err


def test_run_wants_a_brief_or_a_plan_and_a_primus_for_a_plan(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    make_set(tmp_path)
    (tmp_path / "goal.md").write_text(BRIEF.replace('"primus"', '"worker"'))
    toml = str(tmp_path / "ergon.toml")
    assert main(["run", toml]) == 2
    assert main(["run", toml, "--plan", "p1", "--brief", str(tmp_path / "goal.md")]) == cli.EX_CONFIG
    assert "worker can't work through a plan" in capfd.readouterr().err
