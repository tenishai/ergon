"""The primus's ledger against a real cabal. `create_task(not_before=...)` (issue 92): cabal holds the
task `scheduled` and delivers it when it is due. Issue 116: a task the ledger sends notifies cabal's
command target `ergon-run`, as `ergon run` configures it, so its settle reaches runs/<id>.notices and
starts no task on the primus; a task to the primus itself is refused. Needs cabal's code (the
`tenish-cabal` pin); skipped where it is not installed, as the unit CI installs ergon alone."""
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("cabal")
uvicorn = pytest.importorskip("uvicorn")
from cryptography.fernet import Fernet  # noqa: E402

from ergon import ledger_mcp as lm  # noqa: E402


class PrimusStub:
    """The primus agent as cabal's router sees it: it records each task it is handed."""

    name = "primus"

    def __init__(self):
        self.tasks = []

    async def handle_task(self, task):
        from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
        self.tasks.append(task)
        return Task(id=task.id, contextId=task.context_id, history=task.history, metadata=task.metadata,
                    status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="woke")])))


@pytest.fixture
def cabal_server(tmp_path, monkeypatch):
    from cabal.core.app import create_app
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "cabal.db"
    monkeypatch.setenv("CABAL_MASTER_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("CABAL_DB_URL", f"sqlite:///{db}")
    monkeypatch.setenv("CABAL_OPERATOR_ID", "test-operator")
    # The `[notify.commands]` entry `ergon run` writes (RunSuiteMixin.write_identity), so the ledger's
    # `command:ergon-run` subscription is accepted and runs the real notice command.
    notices = tmp_path / "run-1.notices"
    argv = [sys.executable, "-m", "ergon.run", "notice", str(notices), "{task_id}", "{state}"]
    (tmp_path / "identity.toml").write_text(
        f'[cabal]\noperator_id = "test-operator"\n\n[notify.commands]\n"ergon-run" = {json.dumps(argv)}\n')
    app = create_app(agent="all", config_path="identity.toml", db_url=f"sqlite+aiosqlite:///{db}")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "cabal did not start"
    stub = PrimusStub()
    app.state.dispatch_router.register_local(stub)
    stub.worker = WorkerStub()  # a second agent whose task stays `working` until released
    app.state.dispatch_router.register_local(stub.worker)
    stub.breaker = BreakerStub()  # an agent whose every task raises
    app.state.dispatch_router.register_local(stub.breaker)
    # cabal checks a notice's target in the bulletin as well as the router: register `primus` and `worker` as copies of `echo`.
    con = sqlite3.connect(db)
    cols = [r[1] for r in con.execute("pragma table_info(agents)")]
    for agent in ("primus", "worker", "breaker"):
        sel = ", ".join(f"'{agent}'" if c in ("name", "persona_name") else c for c in cols)
        con.execute(f"insert into agents ({', '.join(cols)}) select {sel} from agents where name = 'echo'")
    con.commit()
    con.close()
    url = f"http://127.0.0.1:{port}"
    code = sqlite3.connect(db).execute("select code from bootstrap_codes where used_at is null").fetchone()[0]
    req = urllib.request.Request(url + "/auth/bootstrap", data=json.dumps({"code": code}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    token = json.loads(urllib.request.urlopen(req, timeout=10).read())["access_token"]
    stub.root = dispatch_root(url, token, stub)
    stub.notices = notices
    yield url, token, stub, db
    server.should_exit = True


def dispatch_root(url, token, stub):
    """The run's root, as `ergon run` dispatches it: a task cabal has a row for, which every task of the
    run names as its `cabal_parent_task` (cabal 0.7.0 refuses a parent it never recorded)."""
    led = lm.Ledger(lm.Config(url=url, token=token, run_id="run-1", primus="primus", root_task="-",
                              dispatcher_sub=lm.token_subject(token) or "", poll_s=0.01))
    root = led._send("primus", "the run's root", {"ergon_run": "run-1", "cabal_root_budget": 10**9}, notify=False)["id"]
    for _ in range(200):
        if lm._state(led._get_task("primus", root)) == "completed":
            break
        time.sleep(0.05)
    stub.tasks.clear()
    return root


def ledger(url, token, stub, **kw):
    return lm.Ledger(lm.Config(url=url, token=token, run_id="run-1", primus="primus", root_task=stub.root,
                               dispatcher_sub=lm.token_subject(token) or "", poll_s=0.01, **kw))


def parent_of(db, task_id):
    return sqlite3.connect(db).execute("select parent_task_id from conversations where task_id = ?", (task_id,)).fetchone()[0]


def notices_of(stub):
    try:
        return [json.loads(line) for line in stub.notices.read_text().splitlines()]
    except FileNotFoundError:
        return []


def wait_for_notice(stub, task_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = [n for n in notices_of(stub) if n["task_id"] == task_id]
        if got:
            return got
        time.sleep(0.1)
    return []


def test_a_scheduled_task_is_delivered_when_due_and_its_settle_reaches_ergon_not_the_primus(cabal_server):
    from datetime import UTC, datetime, timedelta
    url, token, stub, db = cabal_server
    worker = stub.worker
    worker.release.set()  # it completes at once when it is handed the task
    led = ledger(url, token, stub)
    with pytest.raises(lm.ToolError, match="use wait_for"):
        led.create_task("primus", "wake me later", not_before=(datetime.now(UTC) + timedelta(seconds=3)).isoformat())
    due = (datetime.now(UTC) + timedelta(seconds=3)).isoformat()
    out = led.create_task("worker", "build window is open: run the build", not_before=due)
    assert out["state"] == "submitted"  # cabal reports a scheduled task to GetTask as submitted
    row = sqlite3.connect(db).execute("select state from conversations where task_id = ?", (out["task_id"],)).fetchone()
    assert row == ("scheduled",), "held until it is due, and listed as `scheduled`"
    assert parent_of(db, out["task_id"]) == stub.root  # under the run's root (issue 109)
    tagged = [t for t in led._run_tasks() if t["task_id"] == out["task_id"]]
    assert tagged and tagged[0]["state"] not in lm.STOPPED  # it counts as open
    assert worker.started.wait(40), "the scheduled task was not delivered"  # cabal's scheduler ticks every 15 s
    first = worker.tasks[0]
    assert first.id == out["task_id"] and time.time() >= datetime.fromisoformat(due).timestamp()
    meta = first.metadata
    assert meta["ergon_run"] == "run-1" and meta["cabal_not_before"].startswith(due[:19])
    # Its settle runs ergon's notice command; no task is started on the primus (issue 116).
    assert wait_for_notice(stub, out["task_id"]) == [
        {"task_id": out["task_id"], "state": "completed", "at": notices_of(stub)[-1]["at"]}]
    time.sleep(1.0)  # room for a primus notice task, which must not come
    assert stub.tasks == [], [t.metadata for t in stub.tasks]
    assert led.outcome(out["task_id"])["state"] == "completed"


def test_cabal_itself_refuses_a_start_after_the_tokens_expiry_and_so_does_the_ledger(cabal_server):
    from datetime import UTC, datetime, timedelta
    url, token, stub, db = cabal_server
    claims = lm._token_claims(token)
    exp = claims.get("exp")
    led = ledger(url, token, stub)
    if not isinstance(exp, (int, float)):
        pytest.skip("this cabal's operator token has no exp")
    late = datetime.fromtimestamp(exp, UTC) + timedelta(hours=1)
    with pytest.raises(lm.ToolError, match="after this run's login expires"):
        led.create_task("worker", "too late", not_before=late.isoformat())


class WorkerStub(PrimusStub):
    """A worker that stays `working` until the test lets it go."""

    name = "worker"

    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    async def handle_task(self, task):
        import asyncio
        from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
        self.tasks.append(task)
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.05)
        return Task(id=task.id, contextId=task.context_id, history=task.history, metadata=task.metadata,
                    status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="built")])))


def test_a_working_task_is_in_the_run_against_a_real_cabal(cabal_server, tmp_path):
    """Issue 97: cabal keeps a task's metadata empty until it settles, so the tag cannot say a working
    task is the run's. Issue 109: the root's tree does, with nothing kept by ergon."""
    url, token, stub, db = cabal_server
    worker = stub.worker
    led = ledger(url, token, stub, finish_file=str(tmp_path / "run-1.finish"))
    tid = led.create_task("worker", "build it", 100)["task_id"]
    assert worker.started.wait(20), "the worker never got the task"
    assert parent_of(db, tid) == stub.root
    got = led._get_task("worker", tid)
    assert lm._state(got) == "working"
    assert (got.get("metadata") or {}).get("ergon_run") is None, "cabal now returns the tag for a working task"
    assert led.outcome(tid)["state"] == "working"
    with pytest.raises(lm.ToolError, match=tid):
        led.finish("stopping")
    out = led.finish("stopping", force=True)
    assert [t["task_id"] for t in out["open_tasks"]] == [tid]
    assert not list(tmp_path.glob("*.tasks"))  # no runs/<id>.tasks
    worker.release.set()
    for _ in range(100):
        if led.outcome(tid)["state"] == "completed":
            break
        time.sleep(0.1)
    assert led.outcome(tid)["reply"] == "built"


def test_a_resumed_run_finds_its_open_tasks_from_a_real_cabals_tree(cabal_server, tmp_path):
    """Issue 109: what of the run is open is the root's tree (`GET /admin/tasks/<root>/tree`): a
    scheduled task the primus created is in it, an operator task outside the run is not, and a
    settled one has left it."""
    from datetime import UTC, datetime, timedelta

    from ergon import run, work
    from ergon.state import StateDir
    url, token, stub, db = cabal_server
    stub.worker.release.set()
    led = ledger(url, token, stub)
    settled = led.create_task("worker", "do it")["task_id"]
    for _ in range(100):
        if led.outcome(settled)["state"] == "completed":
            break
        time.sleep(0.1)
    scheduled = led.create_task("worker", "later", not_before=(datetime.now(UTC) + timedelta(minutes=30)).isoformat())["task_id"]
    stranger = led._send("primus", "an operator task of no run", {}, notify=False)["id"]

    state = StateDir("set", root=tmp_path / "home")
    state.ensure()
    (state.cabal_home / "token").write_text(token)
    (state.cabal_home / "identity.toml").write_text(f"port = {url.rsplit(':', 1)[1]}\n")
    body = work.tree(state, stub.root)
    assert body["root_id"] == stub.root and body["root_budget"] == 10**9
    opened = run.open_in_tree(body)
    assert scheduled in opened and settled not in opened and stranger not in opened


class BreakerStub(PrimusStub):
    """A worker that raises: cabal fails its task and stores no agent metadata, so no `ergon_run`."""

    name = "breaker"

    async def handle_task(self, task):
        self.tasks.append(task)
        raise RuntimeError("the worker fell over")


def test_a_failed_task_with_no_metadata_is_still_in_the_run(cabal_server):
    """Issue 109 review: cabal writes no agent metadata for a task that failed (bookkeeping's
    on_dispatch_failure) or was cut off by a restart, so its `ergon_run` label never arrives. The run
    must still see it, from the tree's descendants, or the primus is woken by a failure it can't read.
    Issue 116: the failure's settle reaches ergon's notice file, and no task starts on the primus."""
    url, token, stub, db = cabal_server
    led = ledger(url, token, stub)
    tid = led.create_task("breaker", "build it")["task_id"]
    for _ in range(200):
        state = sqlite3.connect(db).execute("select state from conversations where task_id = ?", (tid,)).fetchone()
        if state and state[0] == "failed":
            break
        time.sleep(0.05)
    assert state == ("failed",)
    assert [n["state"] for n in wait_for_notice(stub, tid)] == ["failed"]
    assert stub.tasks == [], "the failure's settle started a task on the primus"
    assert tid in [i["task_id"] for i in led.inbox()["items"]]  # the primus, woken by ergon, can read it
    assert parent_of(db, tid) == stub.root
    assert (led._get_task("breaker", tid).get("metadata") or {}).get("ergon_run") is None  # the label never came
    assert tid in [t["task_id"] for t in led._run_tasks()]
    assert led.outcome(tid)["state"] == "failed"
