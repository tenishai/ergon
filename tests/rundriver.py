"""`ergon run`'s `execute` with a scripted cabal, as a process a test can SIGKILL (issue 48d).

usage: rundriver.py <home> <brief> <log> <taskstate-file> [--fresh]
CRASH_UP=1 makes `up()` raise ChildFailed; RAISE_UP=1 makes it raise a ConfigError (run_up does not catch that); CHILD_MODE=die-soon makes the child exit after half a second.
A real child (fakechild.py) stands in for the set. The scripted cabal appends `dispatch` to <log>
on a dispatch and answers a `task` read with the state in <taskstate-file>; `unknown` there makes
it say it has no such task."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from ergon import run
from ergon.config import ConfigError
from ergon.cli import run_up
from ergon.state import StateDir
from ergon.supervisor import ChildFailed, ChildSpec, Supervisor

FAKECHILD = str(Path(__file__).with_name("fakechild.py"))
home, brief, log, statefile = (Path(a) for a in sys.argv[1:5])
fresh = "--fresh" in sys.argv


class FakeSuite:
    def __init__(self, s, state, sup, notice_file):
        self.sup = sup

    def up(self):
        if os.environ.get("RAISE_UP"):
            raise ConfigError("no cabal binary on PATH")
        if os.environ.get("CRASH_UP"):
            raise ChildFailed("cabal", "exited with code 1 before it was ready", [])
        self.sup.start(ChildSpec("agent-a", [sys.executable, FAKECHILD, os.environ.get("CHILD_MODE", "hang")], dict(os.environ)))

    def cbl(self, *args, timeout=30):
        if args[0] == "dispatch":
            with open(log, "a") as f:
                f.write("dispatch\n")
            return json.dumps({"id": "root-1", "status": {"state": "TASK_STATE_WORKING"}})
        if args[0] == "task":
            st = statefile.read_text().strip()
            if st == "unknown":
                raise ChildFailed("cbl", "no such task", [])
            return json.dumps({"id": args[1], "status": {"state": f"TASK_STATE_{st}"}})
        if args[0] == "tasks":
            return json.dumps({"tasks": []})
        if args[:2] == ("review", "list"):
            return json.dumps({"runs": []})
        raise AssertionError(args)


state = StateDir("t", root=home)
sup = Supervisor(state)
s = SimpleNamespace(name="t", agents=[SimpleNamespace(name="agent-a")])
sys.exit(run.execute(s, state, brief, sup, run_up, FakeSuite, drain=lambda st: None,
                     check=lambda repo, text, env=(): run.CheckResult(True, ""), safety_s=0.5,
                     questions=lambda st: [], fresh=fresh))
