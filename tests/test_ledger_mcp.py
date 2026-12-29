"""The ledger MCP server against a fake cabal (an in-process HTTP server)."""

from __future__ import annotations

import base64
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from ergon import ledger_mcp as lm

def jwt(sub):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{b({'alg': 'none'})}.{b({'sub': sub})}.sig"


OPERATOR = "operator:ergon"
TOKEN = jwt(OPERATOR)

STATE = {
    "submitted": "TASK_STATE_SUBMITTED", "working": "TASK_STATE_WORKING",
    "completed": "TASK_STATE_COMPLETED", "failed": "TASK_STATE_FAILED",
    "input-required": "TASK_STATE_INPUT_REQUIRED",
}


class FakeCabal:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.groups = {"wrights": ["wright-a", "wright-b"]}
        self.down_agents: set[str] = set()
        self.n = 0
        self.consult_state = "completed"
        self.consult_reply = "use a lock"
        self.blind = False  # cabal: a task's metadata is empty until it settles (issue 97)
        self.tree_reads: list[str] = []
        self.reviews: list[dict] = []

    def add(self, task_id, target, state, *, caller=OPERATOR, run="r1", budget=None,
            updated="2026-12-06T10:00:00", reply="", kind="task", created=None, parent=...):
        if parent is ...:  # by default, a task of this run is under its root, as create_task puts it
            parent = "root" if run == "r1" and task_id != "root" else None
        meta = {"ergon_run": run} if run else {}
        if budget is not None:
            meta["ergon_budget"] = budget
        meta["ergon_kind"] = kind
        self.tasks[task_id] = {"id": task_id, "target": target, "caller": caller,
                               "state": state, "updated": updated, "created": created, "reply": reply, "meta": meta,
                               "parent": parent}

    def under(self, task_id):
        """cabal's all_descendants: every task under `task_id`, in any state."""
        out = []
        for t in self.tasks.values():
            if t["parent"] == task_id:
                out.append(t)
                out.extend(self.under(t["id"]))
        return out

    def open_under(self, task_id):
        """cabal's open_descendants: every task under `task_id`, through ended ones, that is open."""
        out = []
        for t in self.tasks.values():
            if t["parent"] == task_id:
                if t["state"] in ("submitted", "working", "input-required", "scheduled"):
                    out.append(t)
                out.extend(self.open_under(t["id"]))
        return out

    @staticmethod
    def subject_of(headers):
        """What cabal records as the caller: the subject of the bearer token."""
        return json.loads(base64.urlsafe_b64decode(
            headers["Authorization"].split(".")[1] + "=="))["sub"]

    def wire(self, t):
        status = {"state": STATE[t["state"]]}
        if t["reply"]:
            status["message"] = {"parts": [{"text": t["reply"]}]}
        meta = {} if self.blind and t["state"] not in ("completed", "failed", "input-required") else t["meta"]
        return {"id": t["id"], "status": status, "metadata": meta}


@pytest.fixture
def cabal():
    fake = FakeCabal()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                return self._send(401, {"detail": "no"})
            if u.path == "/admin/conversations":
                rows = [t for t in fake.tasks.values()
                        if ("caller" not in q or t["caller"] == q["caller"])
                        and ("target" not in q or t["target"] == q["target"])]
                rows.sort(key=lambda t: t["updated"], reverse=True)
                return self._send(200, {"conversations": [
                    {"task_id": t["id"], "target_agent": t["target"], "caller_agent": t["caller"],
                     "state": t["state"], "updated_at": t["updated"],
                     **({"created_at": t["created"]} if t["created"] else {})} for t in rows[: int(q.get("limit", 50))]]})
            if u.path.startswith("/admin/conversations/"):
                t = fake.tasks.get(u.path.rsplit("/", 1)[1])
                if t is None:
                    return self._send(404, {"detail": "not found"})
                return self._send(200, {"conversation": {"task_id": t["id"], "target_agent": t["target"],
                                                         "caller_agent": t["caller"]}})
            if u.path.startswith("/admin/tasks/") and u.path.endswith("/tree"):
                root = u.path.split("/")[3]
                fake.tree_reads.append(root)
                entry = lambda t: {"task_id": t["id"], "agent": t["target"], "state": t["state"],  # noqa: E731
                                   "parent_task_id": t["parent"]}
                body = {"task_id": root, "root_id": root, "root_state": "completed", "root_budget": None,
                        "spend": {}, "open": [entry(t) for t in fake.open_under(root)]}
                if q.get("all") == "true":
                    body["descendants"] = [{**entry(t), "updated_at": t["updated"]} for t in fake.under(root)]
                return self._send(200, body)
            if u.path == "/reviews":
                return self._send(200, {"runs": fake.reviews[: int(q.get("limit", 100))]})
            if u.path == "/admin/groups":
                return self._send(200, {"groups": fake.groups})
            return self._send(404, {"detail": "no route"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            target = urlparse(self.path).path.split("/")[2]
            fake.requests.append({"target": target, "body": body, "headers": dict(self.headers)})
            if target in fake.down_agents:
                return self._send(200, {"jsonrpc": "2.0", "id": body["id"],
                                        "error": {"code": -32001, "message": f"no agent {target}"}})
            p = body["params"]
            if body["method"] == "SendMessage":
                msg = p["message"]
                if "taskId" in msg:
                    t = fake.tasks[msg["taskId"]]
                    t["state"] = "submitted"
                    return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": {"task": fake.wire(t)}})
                fake.n += 1
                tid = f"t{fake.n}"
                fake.add(tid, target, "submitted", caller=fake.subject_of(self.headers), run=p["metadata"].get("ergon_run"),
                         budget=p["metadata"].get("ergon_budget"), kind=p["metadata"].get("ergon_kind"),
                         parent=p["metadata"].get("cabal_parent_task"))
                if p["metadata"].get("ergon_kind") == "consult":
                    fake.tasks[tid].update(state=fake.consult_state, reply=fake.consult_reply)
                return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": {"task": fake.wire(fake.tasks[tid])}})
            if body["method"] == "GetTask":
                t = fake.tasks.get(p["id"])
                if t is None:
                    return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32001, "message": "task not found"}})
                return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": fake.wire(t)})
            return self._send(400, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield fake
    srv.shutdown()


def make(cabal, **over):
    env = {"ERGON_CABAL_URL": cabal.url, "ERGON_LEDGER_TOKEN": TOKEN, "ERGON_RUN_ID": "r1",
           "ERGON_PRIMUS": "primus", "ERGON_ROOT_TASK": "root", "ERGON_CONSULT_TIMEOUT_S": "0.2"}
    env.update(over)
    cfg = lm.Config.from_env(env)
    return lm.Ledger(lm.Config(**{**cfg.__dict__, "poll_s": 0.01}))


def test_config_needs_the_environment():
    with pytest.raises(lm.ToolError, match="ERGON_RUN_ID"):
        lm.Config.from_env({"ERGON_CABAL_URL": "u"})


def test_create_task_dispatches_detached_with_a_settle_notice_to_ergon_not_the_primus(cabal):
    out = make(cabal).create_task("wright-a", "do it", 100)
    assert out == {"task_id": "t1", "state": "submitted"}
    req = cabal.requests[0]
    assert req["target"] == "wright-a"
    assert req["headers"]["Authorization"] == f"Bearer {TOKEN}" and req["headers"]["A2A-Version"] == "1.0"
    p = req["body"]["params"]
    assert req["body"]["method"] == "SendMessage"
    assert p["configuration"]["returnImmediately"] is True
    # Issue 116: the settle goes to `ergon run` (the command target the root uses), so no model runs on it.
    assert p["configuration"]["taskPushNotificationConfig"] == {"url": "cabal:command/ergon-run", "token": "r1"}
    assert p["message"]["parts"] == [{"text": "do it"}] and p["message"]["contextId"].startswith("r1-")
    assert p["metadata"]["ergon_run"] == "r1" and p["metadata"]["ergon_budget"] == 100
    assert p["metadata"]["cabal_parent_task"] == "root"  # under the run's root in cabal's tree (issue 109)


def test_every_task_the_primus_creates_is_under_the_root_whatever_its_kind(cabal, tmp_path):
    root_file = tmp_path / "r.root"
    root_file.write_text("root-7\n")
    led = make(cabal, ERGON_ROOT_TASK="", ERGON_ROOT_TASK_FILE=str(root_file))
    led.create_task("wright-a", "a")
    led.create_task("group:wrights", "b", 10)
    led.create_task("wright-b", "later", not_before="2026-12-08T17:00:00-05:00")
    led.consult("archivist", "q")
    sends = [r["body"]["params"]["metadata"] for r in cabal.requests
             if r["body"]["method"] == "SendMessage" and "taskId" not in r["body"]["params"]["message"]]
    assert len(sends) == 4 and all(m["cabal_parent_task"] == "root-7" for m in sends)


def test_create_task_refuses_before_the_root_is_dispatched_and_sends_nothing(cabal, tmp_path):
    led = make(cabal, ERGON_ROOT_TASK="", ERGON_ROOT_TASK_FILE=str(tmp_path / "absent"))
    with pytest.raises(lm.ToolError, match="not dispatched yet"):
        led.create_task("wright-a", "x")
    assert cabal.requests == []


def test_each_task_gets_its_own_conversation(cabal):
    # cabal's delegation budget is per conversation and never refills (issue 106):
    # a context shared by the whole run would stop it after 40 tasks.
    led = make(cabal)
    led.create_task("wright-a", "one")
    led.create_task("wright-a", "two")
    a, b = (r["body"]["params"]["message"]["contextId"] for r in cabal.requests[:2])
    assert a != b and a.startswith("r1-") and b.startswith("r1-")


def test_create_task_to_a_group_goes_through_the_first_member(cabal):
    make(cabal).create_task("group:wrights", "x")
    assert cabal.requests[0]["target"] == "wright-a"
    assert cabal.requests[0]["body"]["params"]["metadata"]["cabal_group"] == "wrights"


def test_create_task_refuses_unknown_group_and_bad_names(cabal):
    with pytest.raises(lm.ToolError, match="no group"):
        make(cabal).create_task("group:nope", "x")
    with pytest.raises(lm.ToolError, match="agent name"):
        make(cabal).create_task("../admin", "x")
    assert cabal.requests == []


def test_allowances_over_the_run_budget_are_not_refused(cabal):
    """Issue 108/109: the run's budget is cabal's, by measured spend on the root's tree. Allowances
    that add up to more than the run's budget (here 1000, the old ERGON_RUN_BUDGET) are dispatched,
    and nothing of the run is read to add them up."""
    cabal.add("a", "wright-a", "completed", budget=700)
    cabal.add("b", "wright-b", "working", budget=200)
    led = make(cabal, ERGON_RUN_BUDGET="1000")  # an older ergon's variable: ignored
    assert led.create_task("wright-a", "x", 800)["task_id"]
    assert led.create_task("wright-b", "y", 800)["task_id"]
    assert [r["body"]["method"] for r in cabal.requests] == ["SendMessage", "SendMessage"]
    assert cabal.tree_reads == []
    assert not hasattr(led.cfg, "run_budget")


def test_inbox_sees_tasks_dispatched_under_the_operator_token(cabal):
    cabal.add("root", "primus", "working", run="r1", budget=5000)  # the root: same caller, same tag
    led = make(cabal)
    first = led.create_task("wright-a", "x", 800)
    assert cabal.tasks[first["task_id"]]["caller"] == OPERATOR  # cabal records the token's subject
    cabal.tasks[first["task_id"]].update(state="completed", updated="2026-12-06T10:30:00", reply="ok")
    items = led.inbox()["items"]  # the settled task is listed, the root is not
    assert [(i["task_id"], i["reply"]) for i in items] == [(first["task_id"], "ok")]


def test_other_dispatches_under_the_operator_subject_are_not_this_runs(cabal):
    # same caller as the server's own dispatches: an untagged one (plain `cbl dispatch`, another
    # Claude session) and one tagged for another run; both big, both settled
    cabal.add("plain", "wright-a", "completed", caller=OPERATOR, run=None, budget=5000,
              updated="2026-12-06T10:10:00", reply="not ours")
    cabal.add("elsewhere", "wright-b", "completed", caller=OPERATOR, run="r2", budget=5000,
              updated="2026-12-06T10:20:00", reply="not ours either")
    led = make(cabal)
    mine = led.create_task("wright-a", "x", 1000)
    assert cabal.tasks[mine["task_id"]]["caller"] == OPERATOR
    cabal.tasks[mine["task_id"]].update(state="completed", updated="2026-12-06T10:30:00", reply="ok")
    assert [i["task_id"] for i in led.inbox()["items"]] == [mine["task_id"]]


def test_the_dispatcher_is_the_tokens_subject_unless_overridden(cabal):
    assert make(cabal).cfg.dispatcher_sub == OPERATOR
    assert make(cabal, ERGON_PRIMUS_SUB="agent:x").cfg.dispatcher_sub == "agent:x"
    for bad in ("tok", "a.b.c", "a." + base64.urlsafe_b64encode(b"[]").decode() + ".c"):
        with pytest.raises(lm.ToolError, match="not a JWT with a subject"):
            make(cabal, ERGON_LEDGER_TOKEN=bad)
    assert make(cabal, ERGON_LEDGER_TOKEN="tok", ERGON_PRIMUS_SUB="agent:x")


def test_create_task_budget_must_be_a_positive_integer(cabal):
    for bad in (0, -1, True, "5"):
        with pytest.raises(lm.ToolError, match="positive integer"):
            make(cabal).create_task("wright-a", "x", bad)


def test_outcome_reads_state_and_reply(cabal):
    cabal.add("a", "wright-a", "completed", reply="all done")
    assert make(cabal).outcome("a") == {"task_id": "a", "state": "completed", "reply": "all done"}


def test_outcome_refuses_another_runs_task_and_unknown_ones(cabal):
    cabal.add("x", "wright-a", "completed", run="r2")
    with pytest.raises(lm.ToolError, match="not in this run"):
        make(cabal).outcome("x")
    with pytest.raises(lm.ToolError, match="HTTP 404"):
        make(cabal).outcome("nope")
    with pytest.raises(lm.ToolError, match="not a task id"):
        make(cabal).outcome("../x")


def test_outcome_cuts_a_huge_reply(cabal):
    cabal.add("a", "wright-a", "completed", reply="z" * 1_000_000)
    assert len(make(cabal).outcome("a")["reply"]) < lm.REPLY_MAX + 20


def test_answer_requeues_an_input_required_task(cabal):
    cabal.add("a", "wright-a", "input-required")
    assert make(cabal).answer("a", "yes") == {"task_id": "a", "state": "submitted"}
    msg = cabal.requests[-1]["body"]["params"]["message"]
    assert msg["taskId"] == "a" and msg["parts"] == [{"text": "yes"}]


def test_inbox_lists_settled_and_waiting_tasks_oldest_first(cabal):
    cabal.add("late", "wright-a", "completed", updated="2026-12-06T12:00:00")
    cabal.add("early", "wright-b", "failed", updated="2026-12-06T09:00:00")
    cabal.add("ask", "wright-a", "input-required", updated="2026-12-06T10:00:00")
    cabal.add("run", "wright-a", "working", updated="2026-12-06T11:00:00")
    cabal.add("alien", "wright-a", "completed", run="r2")
    ids = [i["task_id"] for i in make(cabal).inbox()["items"]]
    assert ids == ["early", "ask", "late"]


# --- review (issue 28) ---

def review_run(**over):
    return {"id": "r2", "repo": "o/r", "pr": 7, "sha": "a" * 40, "round": 2, "state": "stopped",
            "reason": "constance found 1 wrong", "version": 4, "updated_at": "2026-12-06T10:00:00",
            "steps": [{"seat": "constance", "state": "done", "task_id": "c1", "outcome": {"wrong": 1, "risky": 0}},
                      {"seat": "temperance", "state": "skipped", "task_id": None, "outcome": None}], **over}


def test_review_gives_the_newest_run_and_what_each_seat_found(cabal):
    cabal.add("c1", "constance", "completed", run=None, reply="WRONG: the docs say 5, the code 6. " + "x" * 5000)
    cabal.reviews = [review_run(repo="o/other"), review_run(), review_run(id="r1", round=1, reason="old")]
    got = make(cabal).review("O/R#7")
    assert (got["state"], got["reason"], got["round"], got["sha"]) == ("stopped", "constance found 1 wrong", 2, "a" * 40)
    first, second = got["seats"]
    assert first["seat"] == "constance" and first["wrong"] == 1 and first["risky"] == 0
    assert first["reply"].startswith("WRONG: the docs say 5") and first["reply"].endswith("x" * 100), "the whole reply"
    assert second == {"seat": "temperance", "state": "skipped"}


def test_review_cuts_a_very_long_reply(cabal):
    cabal.add("c1", "constance", "completed", run=None, reply="x" * (lm.REVIEW_REPLY_MAX + 1))
    cabal.reviews = [review_run()]
    assert make(cabal).review("o/r#7")["seats"][0]["reply"] == "x" * lm.REVIEW_REPLY_MAX + "...[cut]"


def test_review_says_when_cabal_has_none_and_refuses_what_is_not_a_pr(cabal):
    assert make(cabal).review("o/r#7")["state"] is None
    with pytest.raises(lm.ToolError, match="owner/repo#123"):
        make(cabal).review("7")


def test_review_hides_secrets_in_an_error_and_survives_an_unreadable_seat(cabal):
    secret = "ghp_" + "a1B2" * 9
    cabal.reviews = [review_run(state="failed", reason=f"push failed with {secret}", steps=[
        {"seat": "prudence", "state": "failed", "task_id": "gone", "outcome": {"last_error": f"token {secret}"}}])]
    got = make(cabal).review("o/r#7")
    assert secret not in json.dumps(got) and "[hidden]" in got["reason"] and "[hidden]" in got["seats"][0]["error"]
    assert got["seats"][0]["reply"].startswith("(unreadable")


def test_inbox_is_since_the_previous_wake_began(cabal):
    cabal.add("old", "wright-a", "completed", updated="2026-12-06T08:00:00")
    cabal.add("new", "wright-a", "completed", updated="2026-12-06T12:00:00")
    cabal.add("wake1", "primus", "completed", caller="agent:cabal", run=None,
              created="2026-12-06T08:30:00", updated="2026-12-06T09:00:00")
    cabal.add("wake2", "primus", "working", caller="agent:cabal", run=None,
              created="2026-12-06T10:00:00", updated="2026-12-06T11:00:00")
    cabal.add("root", "primus", "working", caller="agent:cabal", run=None,
              created="2026-12-06T07:00:00", updated="2026-12-06T13:00:00")
    assert [i["task_id"] for i in make(cabal).inbox()["items"]] == ["new"]


def test_inbox_keeps_a_result_that_settled_mid_wake_after_that_wakes_inbox_call(cabal):
    # W1 ran 10:00-11:00 and called inbox at 10:05; A settled at 10:30, during W1.
    cabal.add("wake1", "primus", "completed", caller="agent:cabal", run=None,
              created="2026-12-06T10:00:00", updated="2026-12-06T11:00:00")
    cabal.add("a", "wright-a", "completed", updated="2026-12-06T10:30:00")
    cabal.add("early", "wright-b", "completed", updated="2026-12-06T09:00:00")  # before W1 began
    # W2's inbox lists A (not the one W1 already had), where an end-of-wake mark would hide it
    assert [i["task_id"] for i in make(cabal).inbox()["items"]] == ["a"]


@pytest.mark.parametrize("state", ["failed", "canceled", "rejected"])
def test_inbox_doesnt_count_a_wake_that_failed(cabal, state):
    # Issue 39: the primus may never have read what the failed wake listed.
    cabal.add("wake1", "primus", "completed", caller="agent:cabal", run=None,
              created="2026-12-06T08:30:00", updated="2026-12-06T09:00:00")
    cabal.add("a", "wright-a", "completed", updated="2026-12-06T09:30:00")
    cabal.add("wake2", "primus", state, caller="agent:cabal", run=None,
              created="2026-12-06T10:00:00", updated="2026-12-06T10:01:00")
    assert [i["task_id"] for i in make(cabal).inbox()["items"]] == ["a"]


def test_inbox_needs_the_root_task_id_and_a_wrong_one_changes_the_result(cabal):
    cabal.add("res", "wright-a", "completed", updated="2026-12-06T09:00:00")
    cabal.add("wake1", "primus", "completed", caller="agent:cabal", run=None, created="2026-12-06T08:00:00", updated="2026-12-06T08:00:00")
    cabal.add("root", "primus", "completed", caller="agent:cabal", run=None, created="2026-12-06T13:00:00", updated="2026-12-06T13:00:00")
    # no root id set: the server will not start, so inbox is never answered with the root unexcluded
    with pytest.raises(lm.ToolError, match="ERGON_ROOT_TASK"):
        lm.Config.from_env({"ERGON_CABAL_URL": "u", "ERGON_LEDGER_TOKEN": "t", "ERGON_RUN_ID": "r1", "ERGON_PRIMUS": "primus"})
    with pytest.raises(lm.ToolError, match="ERGON_ROOT_TASK"):
        make(cabal, ERGON_ROOT_TASK="")
    assert [i["task_id"] for i in make(cabal).inbox()["items"]] == ["res"]
    # a wrong id: the settled root becomes the "since" mark and hides the earlier result
    assert make(cabal, ERGON_ROOT_TASK="not-the-root").inbox()["items"] == []


def _file_env(cabal, path, **over):
    env = {"ERGON_CABAL_URL": cabal.url, "ERGON_LEDGER_TOKEN": TOKEN, "ERGON_RUN_ID": "r1",
           "ERGON_PRIMUS": "primus", "ERGON_ROOT_TASK_FILE": str(path)}
    env.update(over)
    return lm.Ledger(lm.Config(**{**lm.Config.from_env(env).__dict__, "poll_s": 0.01}))


def test_root_task_env_wins_over_the_file(cabal, tmp_path):
    f = tmp_path / "r.root"
    f.write_text("from-file\n")
    led = _file_env(cabal, f, ERGON_ROOT_TASK="from-env")
    assert led.finish("done")["root_task"] == "from-env"


def test_root_task_file_is_read_at_call_time_not_startup(cabal, tmp_path):
    f = tmp_path / "r.root"  # absent at startup: the server still starts
    led = _file_env(cabal, f)
    with pytest.raises(lm.ToolError, match="not dispatched yet"):
        led.finish("done")
    f.write_text("  root-9 \n")
    assert led.finish("done")["root_task"] == "root-9"
    cabal.add("res", "wright-a", "completed", updated="2026-12-06T09:00:00", parent="root-9")
    cabal.add("root-9", "primus", "completed", caller="agent:cabal", run=None, created="2026-12-06T13:00:00", updated="2026-12-06T13:00:00")
    assert [i["task_id"] for i in led.inbox()["items"]] == ["res"]


def test_root_task_file_missing_or_empty_is_a_plain_refusal(cabal, tmp_path):
    f = tmp_path / "r.root"
    for setup in (lambda: None, lambda: f.write_text(""), lambda: f.write_text(" \n")):
        setup()
        led = _file_env(cabal, f)
        for call in (lambda: led.finish("x"), led.inbox):
            with pytest.raises(lm.ToolError, match="not dispatched yet"):
                call()
    assert cabal.requests == []


def test_config_needs_one_of_root_task_or_file(cabal):
    with pytest.raises(lm.ToolError, match="ERGON_ROOT_TASK"):
        lm.Config.from_env({"ERGON_CABAL_URL": "u", "ERGON_LEDGER_TOKEN": "t", "ERGON_RUN_ID": "r", "ERGON_PRIMUS": "p"})


def test_root_id_and_token_never_reach_log_output(cabal, tmp_path, caplog, capsys):
    import logging
    caplog.set_level(logging.DEBUG)
    f = tmp_path / "r.root"
    f.write_text("secret-root-id\n")
    led = _file_env(cabal, f)
    led.inbox()
    f.write_text("")
    with pytest.raises(lm.ToolError) as ei:
        led.finish("x")
    out, err = capsys.readouterr()
    seen = caplog.text + out + err + str(ei.value)
    assert "secret-root-id" not in seen and TOKEN not in seen


def test_inbox_after_a_restart_returns_the_same_items(cabal):
    cabal.add("a", "wright-a", "completed", updated="2026-12-06T09:00:00")
    cabal.add("b", "wright-b", "input-required", updated="2026-12-06T10:00:00")
    first = make(cabal).inbox()
    again = make(cabal).inbox()  # a new process: a new Ledger with nothing carried over
    assert first == again and len(first["items"]) == 2


def test_finish_without_a_file_records_nothing(cabal):
    f = make(cabal).finish("shipped")
    assert f["recorded"] is False and f["root_task"] == "root" and "no finish file" in f["next"]
    assert cabal.requests == []
    with pytest.raises(lm.ToolError):
        make(cabal).finish("")


def test_finish_writes_the_summary_atomically_at_mode_600_and_lists_open_tasks(cabal, tmp_path):
    import os
    path = tmp_path / "r1.finish"
    stale = tmp_path / "r1.finish.tmp"
    stale.write_text("old")
    os.chmod(stale, 0o666)  # a .tmp left by a crash with a wide mode
    cabal.add("w1", "wright-a", "working", updated="2026-12-06T10:00:00")
    cabal.add("w2", "wright-a", "completed", updated="2026-12-06T10:01:00")
    cabal.add("wake", "primus", "working")  # the calling wake (a tagged self-timer) is not left open
    out = make(cabal, ERGON_FINISH_FILE=str(path)).finish("all shipped", force=True)
    assert path.read_text() == "all shipped" and (path.stat().st_mode & 0o777) == 0o600
    assert not stale.exists()  # replaced, not left behind
    assert out["recorded"] is True and [t["task_id"] for t in out["open_tasks"]] == ["w1"]
    assert "drains for up to 60 seconds" in out["next"] and "cannot be undone" in out["next"]
    assert make(cabal, ERGON_FINISH_FILE=str(path)).finish("second", force=True)["recorded"] is True
    assert path.read_text() == "second"  # a second call overwrites


# --- finish while work is open (issue 35) ---

@pytest.mark.parametrize("state", ["submitted", "working", "scheduled"])
def test_finish_is_refused_and_records_nothing_while_a_task_is_open(cabal, tmp_path, state):
    path = tmp_path / "r1.finish"
    cabal.add("w1", "wright-a", state)
    cabal.add("w2", "wright-b", "completed")
    led = make(cabal, ERGON_FINISH_FILE=str(path))
    with pytest.raises(lm.ToolError) as e:
        led.finish("all shipped")
    said = str(e.value)
    assert f"w1 on wright-a ({state})" in said and "w2" not in said
    assert "Nothing was recorded" in said and "wait_for" in said and "force true" in said
    assert not path.exists()
    cabal.tasks["w1"]["state"] = "completed"
    assert led.finish("all shipped")["recorded"] is True and path.read_text() == "all shipped"


def test_finish_ignores_the_calling_wake_and_a_task_waiting_for_an_answer(cabal, tmp_path):
    cabal.add("wake", "primus", "working")
    cabal.add("q", "wright-a", "input-required")
    out = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done")
    assert out["recorded"] is True and out["open_tasks"] == []


def test_finish_counts_an_open_task_whose_own_record_cant_be_read(cabal, tmp_path):
    cabal.add("w1", "wright-a", "working")
    cabal.down_agents.add("wright-a")  # GetTask fails; the tree still has it
    with pytest.raises(lm.ToolError, match=r"w1 on wright-a \(working\)"):
        make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done")
    assert not (tmp_path / "f").exists()


def test_finish_is_refused_when_cabal_cant_say_what_is_open_unless_forced(cabal, tmp_path, monkeypatch):
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f"))

    def down(root):
        raise lm.ToolError("cabal answered 500")

    monkeypatch.setattr(led, "_members", down)
    with pytest.raises(lm.ToolError, match="could not say .*cabal answered 500.*Nothing was recorded"):
        led.finish("done")
    assert not (tmp_path / "f").exists()
    out = led.finish("done", force=True)
    assert out["recorded"] is True and "could not say" in out["next"] and (tmp_path / "f").read_text() == "done"


def test_a_refused_finish_names_at_most_twenty_open_tasks(cabal, tmp_path):
    for i in range(23):
        cabal.add(f"w{i:02}", "wright-a", "working")
    with pytest.raises(lm.ToolError) as e:
        make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done")
    assert str(e.value).startswith("23 task(s)") and "w19" in str(e.value) and "w20" not in str(e.value)
    assert "and 3 more" in str(e.value)


@pytest.mark.parametrize("force", ["true", 1, None])
def test_force_must_be_a_boolean(cabal, tmp_path, force):
    cabal.add("w1", "wright-a", "working")
    with pytest.raises(lm.ToolError, match="force must be true or false"):
        make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done", force=force)
    assert not (tmp_path / "f").exists()


BRIEF_TEXT = """+++
agent = "primus"
budget = 5000
[done]
repo = "~/work/p"
check = "make test && echo '+++ ok'"
+++
Ship the thing.

Rule: no force-push.
"""


def test_brief_returns_the_text_the_done_check_and_the_run_id(cabal, tmp_path):
    (tmp_path / "r1.brief").write_text(BRIEF_TEXT)
    out = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish")).brief()
    assert out["run_id"] == "r1"
    assert out["done"] == {"repo": "~/work/p", "check": "make test && echo '+++ ok'"}  # as written, not expanded
    assert out["brief"] == "Ship the thing.\n\nRule: no force-push."
    assert "+++" not in out["brief"].splitlines()[0] and "agent =" not in out["brief"]
    assert "wait_for" in out["next"] and "end your turn" in out["next"] and "Never create tasks to yourself" in out["next"]


def test_brief_is_read_from_the_file_each_call_by_a_fresh_ledger(cabal, tmp_path):
    f = tmp_path / "r1.brief"
    f.write_text(BRIEF_TEXT)
    env = {"ERGON_FINISH_FILE": str(tmp_path / "r1.finish")}
    assert make(cabal, **env).brief()["done"]["repo"] == "~/work/p"
    f.write_text(BRIEF_TEXT.replace("~/work/p", "~/work/q"))
    assert make(cabal, **env).brief()["done"]["repo"] == "~/work/q"  # a second wake's server


def test_brief_refuses_plainly_when_it_cannot_be_read(cabal, tmp_path):
    env = {"ERGON_FINISH_FILE": str(tmp_path / "r1.finish")}
    with pytest.raises(lm.ToolError, match="no finish file"):
        make(cabal).brief()
    with pytest.raises(lm.ToolError, match=r"brief file is missing .*run `ergon run` again"):
        make(cabal, **env).brief()
    for bad, why in (("no header\n", "no TOML header"), ("+++\nagent = 1\n", "no TOML header"),
                     ("+++\n[[[\n+++\nx", "not valid TOML"), ("+++\nagent = 'a'\n+++\nx", r"no \[done\]"),
                     ("+++\n[done]\nrepo = 'r'\ncheck = 3\n+++\nx", r"no \[done\]"), ("", "no TOML header")):
        (tmp_path / "r1.brief").write_text(bad)
        with pytest.raises(lm.ToolError, match=why):
            make(cabal, **env).brief()
    (tmp_path / "r1.brief").write_bytes(b"\xff\xfe")
    with pytest.raises(lm.ToolError, match="could not read the brief"):
        make(cabal, **env).brief()
    (tmp_path / "r1.brief").unlink()
    (tmp_path / "r1.brief").mkdir()
    with pytest.raises(lm.ToolError, match="could not read the brief"):
        make(cabal, **env).brief()


def test_brief_never_shows_the_token(cabal, tmp_path):
    (tmp_path / "r1.brief").write_text(BRIEF_TEXT)
    out = json.dumps(make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish")).brief())
    assert TOKEN not in out


def test_the_finish_description_and_reply_point_to_brief(cabal, tmp_path):
    desc = next(t for t in lm._TOOLS if t["name"] == "finish")["description"]
    assert "done-check in `brief`" in desc
    bdesc = next(t for t in lm._TOOLS if t["name"] == "brief")["description"]
    assert "Call it first in every wake" in bdesc and "done-check" in bdesc
    out = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done")
    assert "done-check, which is in the brief tool" in out["next"]


def test_finish_with_nothing_open_says_so_and_a_failed_write_is_an_error(cabal, tmp_path):
    cabal.add("w2", "wright-a", "completed")
    out = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "f")).finish("done")
    assert out["open_tasks"] == [] and "drain" not in out["next"]
    with pytest.raises(lm.ToolError, match="the run is not finished"):
        make(cabal, ERGON_FINISH_FILE=str(tmp_path / "nodir" / "f")).finish("done")


def test_finish_works_from_a_later_wake_with_no_root_in_the_environment_but_the_file(cabal, tmp_path):
    root_file = tmp_path / "r.root"
    root_file.write_text("root-7\n")
    env = {"ERGON_ROOT_TASK": "", "ERGON_ROOT_TASK_FILE": str(root_file), "ERGON_FINISH_FILE": str(tmp_path / "f")}
    assert make(cabal, **env).finish("x")["root_task"] == "root-7"


# --- run membership of a task that has not settled (issue 97), from cabal's tree (issue 109) --

def test_a_working_task_is_in_the_run_though_cabal_shows_no_tag(cabal, tmp_path):
    cabal.blind = True
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    tid = led.create_task("wright-a", "go", 300)["task_id"]
    cabal.tasks[tid]["state"] = "working"
    assert cabal.wire(cabal.tasks[tid])["metadata"] == {}  # what cabal returns for it
    assert led.outcome(tid)["state"] == "working"
    assert [t["task_id"] for t in led._run_tasks()] == [tid]
    out = led.finish("done", force=True)
    assert [t["task_id"] for t in out["open_tasks"]] == [tid]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["r1.finish"]  # no runs/<id>.tasks: the tree says it


def test_a_scheduled_task_is_in_the_run_and_open_though_cabal_shows_no_tag(cabal, tmp_path):
    cabal.blind = True
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    tid = led.create_task("wright-a", "later", not_before="2026-12-08T17:00:00-05:00")["task_id"]
    out = led.finish("done", force=True)
    assert [t["task_id"] for t in out["open_tasks"]] == [tid]  # the wake rule skips only a `working` primus task


def test_an_open_task_deeper_in_the_tree_is_in_the_run(cabal):
    cabal.blind = True
    cabal.add("leg", "wright-a", "completed", parent="root")
    cabal.add("sub", "wright-b", "working", caller="agent:wright-a", run=None, parent="leg")  # a fan-out leg's child
    assert sorted(t["task_id"] for t in make(cabal)._run_tasks()) == ["leg", "sub"]  # leg by its label, sub by the tree
    assert make(cabal).outcome("sub")["state"] == "working"


def test_a_task_outside_the_tree_is_still_not_in_the_run(cabal, tmp_path):
    cabal.blind = True
    cabal.add("theirs", "wright-a", "working", run="r2")
    cabal.add("also", "wright-a", "working", run="r1", parent=None)  # tagged, but not under the root: not the run's
    cabal.add("other-root", "wright-a", "working", run="r2", parent="elsewhere")
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    with pytest.raises(lm.ToolError, match="not in this run"):
        led.outcome("theirs")
    assert led._run_tasks() == []


def test_a_settled_task_is_in_the_run_by_the_tree_not_its_label(cabal):
    """cabal keeps no metadata for a task that failed or a restart cut off, so the label never comes;
    the tree's `descendants` still list it. A task with the label but outside the tree is not the run's."""
    cabal.add("broke", "wright-a", "failed", run=None, parent="root", reply="boom", updated="2026-12-06T11:00:00")
    cabal.add("stray", "wright-a", "completed", run="r1", parent=None, reply="not ours")
    led = make(cabal)
    assert led.outcome("broke")["state"] == "failed"
    with pytest.raises(lm.ToolError, match="not in this run"):
        led.outcome("stray")
    assert [i["task_id"] for i in led.inbox()["items"]] == ["broke"]


def test_the_primus_ended_turns_under_the_root_are_not_listed_but_an_open_timer_is(cabal):
    """cabal files each notice wake under the root, with the operator as caller (the subscriber's own
    claims), so a wake looks like a self-timer. Ended tasks on the primus are its own turns: left out."""
    cabal.add("wake1", "primus", "completed", run=None, parent="root",
              created="2026-12-06T08:00:00", updated="2026-12-06T08:30:00")
    cabal.add("timer-done", "primus", "completed", updated="2026-12-06T09:00:00")
    cabal.add("timer-later", "primus", "submitted", updated="2026-12-06T09:10:00")
    cabal.add("res", "wright-a", "completed", updated="2026-12-06T09:30:00")
    led = make(cabal)
    assert sorted(t["task_id"] for t in led._run_tasks()) == ["res", "timer-later"]
    assert led.outcome("wake1")["state"] == "completed"  # still the run's: outcome reads it


def test_an_open_task_off_the_capped_list_is_listed_from_the_tree(cabal, tmp_path, monkeypatch):
    cabal.blind = True
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    tid = led.create_task("wright-a", "go")["task_id"]
    monkeypatch.setattr(lm, "LIST_LIMIT", 0)  # the list shows nothing
    assert [t["task_id"] for t in led._run_tasks()] == [tid]


# --- not_before ---------------------------------------------------------------------------

def jwt_exp(sub, exp):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{b({'alg': 'none'})}.{b({'sub': sub, 'exp': exp})}.sig"


def test_create_task_sends_not_before_as_cabal_metadata_and_it_counts_as_open(cabal):
    out = make(cabal).create_task("wright-a", "later", not_before="2026-12-08T17:00:00-05:00")
    sent = cabal.requests[-1]["body"]["params"]
    assert sent["metadata"]["cabal_not_before"] == "2026-12-08T17:00:00-05:00"
    assert sent["configuration"]["returnImmediately"] is True
    assert out["not_before"] == "2026-12-08T17:00:00-05:00" and out["state"] == "submitted"


@pytest.mark.parametrize("bad, why", [
    ("tomorrow", "not an ISO 8601"), ("2026-12-08T17:00:00", "no UTC offset"), ("", "ISO 8601"), (5, "ISO 8601"),
])
def test_a_bad_not_before_is_refused_before_anything_is_sent(cabal, bad, why):
    with pytest.raises(lm.ToolError, match=why):
        make(cabal).create_task("wright-a", "later", not_before=bad)
    assert cabal.requests == []


def test_a_not_before_past_the_tokens_expiry_is_refused_not_clamped(cabal):
    import datetime as dt
    exp = int(dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC).timestamp())
    cabal.token = jwt_exp(OPERATOR, exp)
    led = make(cabal, ERGON_LEDGER_TOKEN=cabal.token)
    with pytest.raises(lm.ToolError, match="after this run's login expires"):
        led.create_task("wright-a", "later", not_before="2026-12-08T12:00:00Z")  # at exp: cabal refuses at or after
    with pytest.raises(lm.ToolError, match="It was not moved"):
        led.create_task("wright-a", "later", not_before="2026-12-08T17:00:00-05:00")  # 22:00Z
    assert cabal.requests == []
    assert led._check_not_before("2026-12-08T11:59:59Z") == "2026-12-08T11:59:59Z"  # just before exp is allowed


def test_consult_returns_the_curators_answer(cabal):
    assert make(cabal).consult("archivist", "how do we lock?") == "use a lock"
    req = cabal.requests[0]
    assert req["target"] == "archivist"
    assert "taskPushNotificationConfig" not in req["body"]["params"]["configuration"]
    assert req["body"]["params"]["metadata"]["cabal_parent_task"] == "root"  # its spend is the run's


def test_consult_with_no_curator_is_no_knowledge_not_an_error(cabal):
    cabal.down_agents.add("architect")
    out = make(cabal).consult("architect", "q")
    assert out.startswith("no knowledge: ") and "no agent architect" in out


def test_consult_failed_or_slow_curator_is_no_knowledge(cabal):
    cabal.consult_state = "failed"
    cabal.consult_reply = "workspace refused: this agent needs a workspace"
    assert make(cabal).consult("librarian", "q") == (
        "no knowledge: librarian ended failed: workspace refused: this agent needs a workspace")  # issue 32
    cabal.consult_reply = "x" * 5000
    out = make(cabal).consult("librarian", "q")
    assert out.endswith("...[cut]") and len(out) < 1200
    cabal.consult_reply = ""
    assert make(cabal).consult("librarian", "q") == "no knowledge: librarian ended failed"
    cabal.consult_state = "working"
    assert "did not answer in time" in make(cabal).consult("librarian", "q")
    assert make(cabal).consult("../x", "q").startswith("no knowledge: ")


def test_consult_when_cabal_is_down_is_no_knowledge():
    led = make(type("C", (), {"url": "http://127.0.0.1:9"})())
    assert led.consult("archivist", "q").startswith("no knowledge: cabal unreachable")


def test_bad_token_is_a_tool_error(cabal):
    led = make(cabal, ERGON_LEDGER_TOKEN=jwt("operator:other"))
    with pytest.raises(lm.ToolError, match="HTTP 401"):
        led.inbox()


# -- the stdio wire ----------------------------------------------------------------

def rpc(cabal, *msgs):
    out = io.StringIO()
    lm.serve(make(cabal), io.StringIO("".join(json.dumps(m) + "\n" for m in msgs)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_wire_lists_exactly_the_contract_tools(cabal):
    got = rpc(cabal, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
              {"jsonrpc": "2.0", "method": "notifications/initialized"},
              {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert len(got) == 2  # the notification gets no reply
    assert got[0]["result"]["capabilities"] == {"tools": {}}
    assert {t["name"] for t in got[1]["result"]["tools"]} == {
        "create_task", "wait_for", "outcome", "review", "inbox", "answer", "ask", "brief", "finish", "consult",
        "propose_plan", "plan", "record_pr", "run_check", "block_issue"}


def test_tools_list_names_the_primus_its_own_agent_name_in_create_task(cabal):
    got = rpc(cabal, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in got[0]["result"]["tools"]}
    assert "Your own agent name is primus; a task to it is refused. Use wait_for" in tools["create_task"]["description"]
    assert "wake yourself" not in tools["create_task"]["description"]
    assert "Your own agent name" not in tools["finish"]["description"]


def test_wire_call_returns_text_and_errors_as_is_error(cabal):
    cabal.add("a", "wright-a", "completed", reply="ok")
    got = rpc(
        cabal,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "outcome", "arguments": {"task_id": "a"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "outcome", "arguments": {"task_id": "zz"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "outcome", "arguments": {"extra": 1}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "rm", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 5, "method": "nope"},
    )
    assert json.loads(got[0]["result"]["content"][0]["text"])["reply"] == "ok" and not got[0]["result"]["isError"]
    assert got[1]["result"]["isError"] and got[2]["result"]["isError"] and got[3]["result"]["isError"]
    assert got[4]["error"]["code"] == -32601


def test_wire_survives_garbage_lines(cabal):
    out = io.StringIO()
    lm.serve(make(cabal), io.StringIO("not json\n[1]\n\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"), out)
    got = [json.loads(x) for x in out.getvalue().splitlines()]
    assert got[0]["error"]["code"] == -32700 and got[1]["error"]["code"] == -32600 and got[2]["result"] == {}


def test_main_without_environment_exits_2(monkeypatch, capsys):
    for k in ("ERGON_CABAL_URL", "ERGON_LEDGER_TOKEN", "ERGON_RUN_ID", "ERGON_PRIMUS", "ERGON_ROOT_TASK"):
        monkeypatch.delenv(k, raising=False)
    assert lm.main() == 2
    assert "missing environment" in capsys.readouterr().err


# --- waiting is code, not model (issue 116) ---------------------------------------------------

def sends(cabal):
    return [r for r in cabal.requests if r["body"]["method"] == "SendMessage"]


def test_a_task_to_the_primus_itself_is_refused_with_or_without_not_before(cabal):
    led = make(cabal)
    with pytest.raises(lm.ToolError, match="with not_before is refused: use wait_for"):
        led.create_task("primus", "wake me at five", not_before="2026-12-08T17:00:00-05:00")
    with pytest.raises(lm.ToolError, match="wake you with no reason; use wait_for"):
        led.create_task("primus", "check on things")
    assert sends(cabal) == []
    assert led.create_task("wright-a", "work")["task_id"]  # another agent is still fine


def test_a_group_led_by_the_primus_is_refused_too(cabal):
    cabal.groups = {"selfish": ["primus", "wright-a"]}
    led = make(cabal)
    for nb in (None, future()):
        with pytest.raises(lm.ToolError, match="sends through you .primus., so it is refused: use wait_for"):
            led.create_task("group:selfish", "wake me", not_before=nb)
    assert sends(cabal) == []


def future(hours=1):
    import datetime as dt
    return (dt.datetime.now(dt.UTC) + dt.timedelta(hours=hours)).isoformat()


def waits_of(tmp_path):
    return [json.loads(line) for line in (tmp_path / "r1.waits").read_text().splitlines()]


def test_wait_for_writes_one_wait_atomically_at_mode_600_and_a_new_one_replaces_it(cabal, tmp_path):
    cabal.add("w1", "wright-a", "working")
    cabal.add("w2", "wright-b", "working")
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    until = future()
    out = led.wait_for(until, tasks=["w1", "w2"], mode="all", prs=["tenishai/ergon#116"], note="building; then review")
    (w,) = waits_of(tmp_path)
    assert w["id"] == out["wait_id"] and w["tasks"] == ["w1", "w2"] and w["mode"] == "all"
    assert w["prs"] == ["tenishai/ergon#116"] and w["until"] == until and w["note"] == "building; then review"
    assert w["settled"] == [] and isinstance(w["until_ts"], float) and isinstance(w["set_at"], float)
    assert ((tmp_path / "r1.waits").stat().st_mode & 0o777) == 0o600
    assert not (tmp_path / "r1.waits.tmp").exists()
    assert "End your turn now" in out["next"]
    led.wait_for(future(2), note="only the clock")
    (w2,) = waits_of(tmp_path)
    assert w2["id"] != w["id"] and w2["tasks"] == [] and w2["note"] == "only the clock"
    assert sends(cabal) == []  # nothing is dispatched: no self-timer


def test_wait_for_counts_a_task_already_settled_and_refuses_a_wait_already_met(cabal, tmp_path):
    cabal.add("done1", "wright-a", "completed", reply="ok")
    cabal.add("w2", "wright-b", "working")
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    out = led.wait_for(future(), tasks=["done1", "w2"], mode="all")
    assert out["already_settled"] == ["done1"] and waits_of(tmp_path)[0]["settled"] == ["done1"]
    with pytest.raises(lm.ToolError, match="already settled: done1 completed"):
        led.wait_for(future(), tasks=["done1", "w2"], mode="any")
    assert waits_of(tmp_path)[0]["mode"] == "all"  # the refused call left the earlier wait as it was


@pytest.mark.parametrize("kw, why", [
    ({"until": "tomorrow"}, "until is not an ISO 8601"),
    ({"until": "2030-01-01T00:00:00"}, "until has no UTC offset"),
    ({"until": "2020-01-01T00:00:00Z"}, "already past"),
    ({"mode": "most"}, "mode must be"),
    ({"prs": ["ergon#116"]}, "owner/repo#123"),
    ({"tasks": ["../x"]}, "not a task id"),
    ({"tasks": ["stray"]}, "not in this run"),
    ({"note": "x" * (lm.NOTE_MAX + 1)}, "note is longer"),
])
def test_a_bad_wait_is_refused_and_writes_nothing(cabal, tmp_path, kw, why):
    cabal.add("stray", "wright-a", "working", run="r1", parent=None)
    led = make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    with pytest.raises(lm.ToolError, match=why):
        led.wait_for(**{"until": future(), **kw})
    assert not (tmp_path / "r1.waits").exists()


def test_wait_for_until_is_capped_by_the_login_expiry_like_not_before(cabal, tmp_path):
    import datetime as dt
    exp = int((dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)).timestamp())
    led = make(cabal, ERGON_LEDGER_TOKEN=jwt_exp(OPERATOR, exp), ERGON_FINISH_FILE=str(tmp_path / "r1.finish"))
    with pytest.raises(lm.ToolError, match="until .* is after this run's login expires"):
        led.wait_for(future(3))
    assert led.wait_for(future(1))["wait_id"]


def test_wait_for_needs_the_run_directory(cabal):
    with pytest.raises(lm.ToolError, match="no finish file"):
        make(cabal).wait_for(future())


def test_wait_for_on_the_wire_takes_its_arguments(cabal, tmp_path):
    out = io.StringIO()
    lm.serve(make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish")), io.StringIO(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "wait_for", "arguments": {"until": future(), "note": "n"}}}) + "\n"), out)
    got = json.loads(out.getvalue())
    assert not got["result"]["isError"], got
    assert waits_of(tmp_path)[0]["note"] == "n"


# --- ask (issue 116, part 2) -----------------------------------------------------------------------

def asks_of(tmp_path):
    return [json.loads(line) for line in (tmp_path / "r1.asks").read_text().splitlines()]


def ask_ledger(cabal, tmp_path, **env):
    return make(cabal, ERGON_FINISH_FILE=str(tmp_path / "r1.finish"), **env)


def test_ask_appends_a_question_with_a_deadline_and_sends_nothing(cabal, tmp_path):
    led = ask_ledger(cabal, tmp_path)
    out = led.ask("which db?", "operator")
    (row,) = asks_of(tmp_path)
    assert out["question_id"] == row["id"] and row["id"].startswith("q-") and len(row["id"]) == 10
    assert row["event"] == "asked" and row["text"] == "which db?" and row["for_whom"] == "operator"
    assert row["deadline"] - row["at"] == pytest.approx(24 * 3600, abs=1)  # a day without an askconf
    assert out["deadline"].startswith("20") and "Carry on" in out["next"] and "wait_for" in out["next"]
    assert ((tmp_path / "r1.asks").stat().st_mode & 0o777) == 0o600
    assert cabal.requests == []


def test_ask_deadline_is_the_runs_askconf(cabal, tmp_path):
    (tmp_path / "r1.askconf").write_text('{"deadline_s": 600}')
    ask_ledger(cabal, tmp_path).ask("q?", "operator")
    (row,) = asks_of(tmp_path)
    assert row["deadline"] - row["at"] == pytest.approx(600, abs=1)


def test_ask_deadline_is_capped_at_the_login_expiry(cabal, tmp_path):
    import time
    exp = int(time.time()) + 7200
    led = ask_ledger(cabal, tmp_path, ERGON_LEDGER_TOKEN=jwt_exp(OPERATOR, exp))
    led.ask("q?", "operator")
    assert asks_of(tmp_path)[0]["deadline"] == exp
    expired = ask_ledger(cabal, tmp_path, ERGON_LEDGER_TOKEN=jwt_exp(OPERATOR, int(time.time()) - 5))
    with pytest.raises(lm.ToolError, match="login has expired"):
        expired.ask("another?", "operator")


def test_ask_dedupes_an_identical_open_question_and_asks_a_closed_one_again(cabal, tmp_path):
    led = ask_ledger(cabal, tmp_path)
    first = led.ask("which db?", "operator")
    again = led.ask("  which db?  ", "someone else")
    assert again["question_id"] == first["question_id"] and again["already_asked"] is True
    assert len(asks_of(tmp_path)) == 1
    with open(tmp_path / "r1.asks", "a") as f:
        f.write(json.dumps({"id": first["question_id"], "event": "answered", "at": 1}) + "\n")
    assert led.ask("which db?", "operator")["question_id"] != first["question_id"]


def test_ask_refuses_empty_and_long_questions_and_a_run_with_no_directory(cabal, tmp_path):
    led = ask_ledger(cabal, tmp_path)
    for q, who in ((" ", "x"), ("q", " "), ("x" * 4001, "x")):
        with pytest.raises(lm.ToolError):
            led.ask(q, who)
    assert led.ask("x" * 4000, "x")["question_id"]
    with pytest.raises(lm.ToolError, match="no finish file"):
        make(cabal).ask("q?", "x")


# --- inbox and outcome (issues 115 and 114) ----------------------------------------------------------

def test_inbox_cuts_each_reply_and_says_how_long_it_was(cabal):
    cabal.add("a", "wright-a", "completed", reply="r" * 1000)
    (item,) = make(cabal).inbox()["items"]
    assert item["reply"] == "r" * 300 and item["reply_chars"] == 1000
    assert set(item) == {"task_id", "target", "state", "reply", "reply_chars", "updated_at"}


def test_inbox_returns_at_most_50_oldest_first_and_counts_the_rest(cabal):
    for i in range(53):
        cabal.add(f"t{i:02d}", "wright-a", "completed", updated=f"2026-12-06T10:{i:02d}:00")
    out = make(cabal).inbox()
    assert [t["task_id"] for t in out["items"]] == [f"t{i:02d}" for i in range(50)]
    assert out["more"] == 3
    cabal.tasks.pop("t52"), cabal.tasks.pop("t51"), cabal.tasks.pop("t50")
    assert "more" not in make(cabal).inbox()


def test_outcome_takes_a_unique_prefix_and_returns_the_full_id(cabal):
    cabal.add("build-0001-aaa", "wright-a", "completed", reply="one")
    cabal.add("build-0002-bbb", "wright-a", "failed", reply="two")
    led = make(cabal)
    assert led.outcome("build-0001") == {"task_id": "build-0001-aaa", "state": "completed", "reply": "one"}
    assert led.outcome("build-0002-bbb")["reply"] == "two"


def test_outcome_refuses_an_ambiguous_prefix_listing_the_candidates(cabal):
    for i in range(12):
        cabal.add(f"build-{i:02d}", "wright-a", "completed")
    with pytest.raises(lm.ToolError, match=r"start of 12 tasks.*build-00.*build-09.* and 2 more"):
        make(cabal).outcome("build-")


def test_outcome_refuses_a_prefix_under_six_characters_and_an_unknown_one(cabal):
    cabal.add("build-0001", "wright-a", "completed")
    with pytest.raises(lm.ToolError, match="at least 6 characters"):
        make(cabal).outcome("build")
    with pytest.raises(lm.ToolError, match="HTTP 404"):
        make(cabal).outcome("zzzzzzzz")


def test_ask_dedupe_ignores_case_and_inner_whitespace(cabal, tmp_path):
    led = ask_ledger(cabal, tmp_path)
    first = led.ask("Which DB\nshould we use?", "operator")
    again = led.ask("which db   should we use?", "operator")
    assert again["question_id"] == first["question_id"] and again["already_asked"] is True
    assert len(asks_of(tmp_path)) == 1


def test_ask_is_refused_past_the_runs_open_question_cap(cabal, tmp_path):
    (tmp_path / "r1.askconf").write_text('{"deadline_s": 600, "max_open": 2}')
    led = ask_ledger(cabal, tmp_path)
    a = led.ask("one?", "operator")["question_id"]
    b = led.ask("two?", "operator")["question_id"]
    with pytest.raises(lm.ToolError, match=rf"2 questions are already open \(the cap is 2\): {a}, {b}"):
        led.ask("three?", "operator")
    assert len(asks_of(tmp_path)) == 2
    assert led.ask("TWO?", "operator")["already_asked"] is True, "a repeat of an open one is still answered with its id"
    with open(tmp_path / "r1.asks", "a") as f:
        f.write(json.dumps({"id": a, "event": "answered", "at": 1}) + "\n")
    assert led.ask("three?", "operator")["question_id"] not in (a, b)


def test_the_open_question_cap_defaults_to_five(cabal, tmp_path):
    led = ask_ledger(cabal, tmp_path)
    for i in range(5):
        led.ask(f"q{i}?", "operator")
    with pytest.raises(lm.ToolError, match="the cap is 5"):
        led.ask("q5?", "operator")
