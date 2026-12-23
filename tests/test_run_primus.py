"""The primus's ledger environment under `ergon run`, and not under `ergon up` (issue 48, step 4).

A real `Suite` builds each agent's environment; its children are fakechild processes and cabal is
scripted, so the environment is read off the ChildSpec the supervisor was given."""
import json
import logging
import sys
from pathlib import Path

import pytest

from ergon import run
from ergon.cli import run_up
from ergon.config import ConfigError, load
from ergon.state import StateDir
from ergon.suite import Suite, uses_ledger
from ergon.supervisor import ChildSpec, Supervisor

FAKECHILD = str(Path(__file__).with_name("fakechild.py"))
TOKEN = "eyJhbGciOiJ.operatorpayload.sigsigsig"
LEDGER_VARS = {"PRIMUS_PYTHON", "ERGON_LEDGER_TOKEN", "ERGON_RUN_ID", "ERGON_PRIMUS",
               "ERGON_ROOT_TASK_FILE", "ERGON_FINISH_FILE"}
LEDGER_BUNDLE = """name: primus
tools:
  provider: mcp
  servers:
    - name: ledger
      command: ["${PRIMUS_PYTHON:-python3}", "-m", "ergon.ledger_mcp"]
"""
BRIEF = """+++
agent = "primus"
budget = 777000
[done]
repo = "/nowhere"
check = "true"
+++
Do the thing.
"""


def make_set(tmp_path, brief_agent_bundle=LEDGER_BUNDLE, worker_bundle="name: worker\ntools:\n  provider: none\n"):
    for name, text in (("primus", brief_agent_bundle), ("worker", worker_bundle)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "agent.yaml").write_text(text)
    (tmp_path / "ergon.toml").write_text("""
[set]
name = "t"
[[agent]]
name = "primus"
bundle = "primus"
port = 19301
[[agent]]
name = "worker"
bundle = "worker"
port = 19302
""")
    return load(tmp_path / "ergon.toml")


class Specs:
    """What the supervisor was asked to start."""

    def __init__(self, real: Supervisor):
        self.real, self.specs = real, {}

    def start(self, spec):
        self.specs[spec.name] = spec
        return self.real.start(ChildSpec(spec.name, [sys.executable, FAKECHILD, "hang"], spec.env))

    def __getattr__(self, name):
        return getattr(self.real, name)


def suites(s, state, sup, base_class):
    class EnvSuite(base_class):
        def up(self):
            self.state.ensure()
            for agent in self.s.agents:
                self.sup.start(ChildSpec(agent.name, ["daedalus", "run", str(agent.bundle)],
                                         self.agent_env(agent, "liminal-tok")))

        def cbl(self, *args, timeout=30):
            if args[0] == "dispatch":
                finish = sup.specs.get("primus") and sup.specs["primus"].env.get("ERGON_FINISH_FILE")
                if finish:  # the primus's `finish`, called in its first turn
                    Path(finish).write_text("done")
                return json.dumps({"id": "root-9", "status": {"state": "TASK_STATE_WORKING"}})
            if args[0] == "task":
                return json.dumps({"id": args[1], "status": {"state": "TASK_STATE_COMPLETED"}})
            if args[0] == "tasks":
                return json.dumps({"tasks": []})
            if args[:2] == ("review", "list"):
                return json.dumps({"runs": []})
            raise AssertionError(args)

    return EnvSuite


def go_run(tmp_path, caplog=None, bundle=LEDGER_BUNDLE, worker_bundle="name: worker\ntools:\n  provider: none\n"):
    s = make_set(tmp_path, bundle, worker_bundle)
    state = StateDir("t", root=tmp_path / "home")
    state.ensure()
    state.cabal_home.mkdir(parents=True, exist_ok=True)
    (state.cabal_home / "token").write_text(TOKEN + "\n")
    brief = tmp_path / "b.md"
    brief.write_text(BRIEF)
    sup = Specs(Supervisor(state))
    base = suites(s, state, sup, Suite)
    notices_class = run.make_suite_class(base)
    rc = run.execute(s, state, brief, sup, run_up, notices_class, drain=lambda st: None,
                     check=lambda repo, text, env=(): run.CheckResult(True, ""), safety_s=0.5, questions=lambda st: [],
                     watch=run.FinishWatch(idle_gap_s=0.1, busy=lambda st, agent: False,
                                           tree=lambda *a: {"open": []}, wake_open=lambda *a: False))
    return rc, sup.specs, state


def test_uses_ledger_reads_the_bundle_literally(tmp_path):
    s = make_set(tmp_path)
    assert uses_ledger(s.agents[0]) and not uses_ledger(s.agents[1])


def test_ergon_run_gives_the_primus_the_ledger_environment_and_nobody_else(tmp_path):
    rc, specs, state = go_run(tmp_path)
    assert rc == 0
    env = specs["primus"].env
    assert LEDGER_VARS <= set(env)
    assert env["ERGON_LEDGER_TOKEN"] == TOKEN and env["PRIMUS_PYTHON"] == sys.executable
    assert env["ERGON_PRIMUS"] == "primus"
    assert "ERGON_RUN_BUDGET" not in env  # the run's budget is the root's, in cabal (issue 109)
    assert env["ERGON_CABAL_URL"].startswith("http://127.0.0.1:")  # set by the suite already
    record = json.loads(next((state.root / "runs").glob("*.json")).read_text())
    assert env["ERGON_RUN_ID"] == record["run_id"]
    assert "ERGON_ROOT_TASK" not in env  # a fresh run does not know its root at bring-up
    assert env["ERGON_FINISH_FILE"] == str(state.root / "runs" / f"{record['run_id']}.finish")
    assert not any(k.startswith("ERGON_LEDGER") or k in ("ERGON_ROOT_TASK", "ERGON_ROOT_TASK_FILE", "ERGON_RUN_ID",
                                                          "PRIMUS_PYTHON", "ERGON_FINISH_FILE")
                   for k in specs["worker"].env)
    assert not {"ERGON_PRIMUS_SUB", "ERGON_CONSULT_TIMEOUT_S"} & set(env)  # ergon run doesn't know them


def test_the_root_id_reaches_the_file_the_environment_names(tmp_path):
    rc, specs, _ = go_run(tmp_path)
    assert Path(specs["primus"].env["ERGON_ROOT_TASK_FILE"]).read_text() == "root-9\n"


def test_a_resume_also_sets_the_root_in_the_environment(tmp_path):
    seat = run.Seat("primus", "r1", tmp_path / "r1.root", "root-3")

    class Base:
        def __init__(self):
            self.state = StateDir("t", root=tmp_path / "home")
            self.state.cabal_home.mkdir(parents=True)
            (self.state.cabal_home / "token").write_text(TOKEN)
            self.seat = seat

    suite = type("S", (run.RunSuiteMixin, Base), {})()
    s = make_set(tmp_path)
    assert suite.seat_env(s.agents[0])["ERGON_ROOT_TASK"] == "root-3"


def test_plain_ergon_up_starts_the_primus_without_any_ledger_variable(tmp_path):
    s = make_set(tmp_path)
    state = StateDir("t", root=tmp_path / "home")
    state.ensure()
    state.cabal_home.mkdir(parents=True, exist_ok=True)
    (state.cabal_home / "token").write_text(TOKEN)  # even with an operator login on disk
    suite = Suite(s, state, Supervisor(state))
    for agent in s.agents:
        env = suite.agent_env(agent, "liminal-tok")
        assert not (LEDGER_VARS | {"ERGON_ROOT_TASK"}) & set(env) - {"ERGON_CABAL_URL"}
        assert TOKEN not in env.values()


def test_a_worker_that_is_the_briefs_agent_gets_nothing_because_its_bundle_has_no_ledger(tmp_path):
    rc, specs, _ = go_run(tmp_path, bundle="name: primus\ntools:\n  provider: none\n")
    assert rc == 0
    assert not (LEDGER_VARS & set(specs["primus"].env))


def test_a_missing_operator_token_fails_the_run_with_a_reason_and_starts_nothing(tmp_path):
    s = make_set(tmp_path)
    state = StateDir("t", root=tmp_path / "home")
    state.ensure()
    state.cabal_home.mkdir(parents=True, exist_ok=True)
    suite = run.make_suite_class(Suite)(s, state, Supervisor(state), tmp_path / "n")
    suite.seat = run.Seat("primus", "r", tmp_path / "r.root")
    with pytest.raises(ConfigError, match="operator token"):
        suite.agent_env(s.agents[0], "x")


def test_the_token_is_in_no_argv_no_log_no_record_and_no_file_ergon_wrote(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    rc, specs, state = go_run(tmp_path)
    assert rc == 0
    for spec in specs.values():
        assert not any(TOKEN in a for a in spec.argv)
    assert TOKEN not in caplog.text
    for p in state.root.rglob("*"):
        if p.is_file() and p != state.cabal_home / "token":  # the operator's own login file
            assert TOKEN not in p.read_bytes().decode(errors="replace"), p


def test_only_the_briefs_agent_gets_it_even_when_another_bundle_declares_the_server(tmp_path):
    rc, specs, _ = go_run(tmp_path, worker_bundle=LEDGER_BUNDLE)
    assert rc == 0
    assert LEDGER_VARS <= set(specs["primus"].env)
    assert not (LEDGER_VARS & set(specs["worker"].env))


def test_ergon_run_writes_the_brief_at_mode_600_and_a_second_wakes_server_reads_it(tmp_path):
    from ergon import ledger_mcp as lm

    rc, specs, state = go_run(tmp_path)
    assert rc == 0
    env = specs["primus"].env
    path = Path(env["ERGON_FINISH_FILE"]).with_suffix(".brief")
    assert path == state.root / "runs" / f"{env['ERGON_RUN_ID']}.brief"
    assert path.read_text() == BRIEF and (path.stat().st_mode & 0o777) == 0o600
    assert not list(path.parent.glob("*.tmp"))
    # A later wake starts a fresh server process with the same environment: it reads the same brief.
    cfg = lm.Config.from_env({**env, "ERGON_CABAL_URL": "http://127.0.0.1:1", "ERGON_PRIMUS_SUB": "op"})
    out = lm.Ledger(cfg).brief()
    assert out["run_id"] == env["ERGON_RUN_ID"] and out["done"] == {"repo": "/nowhere", "check": "true"}
    assert out["brief"] == "Do the thing."
