"""ergon serve's start_work, answer and setup_status (issue 51), against a fake cabal that keeps its
tasks. Each limit has a test that fails when the limit is removed."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from ergon import serve
from ergon.config import ConfigError, ServeConfig, _serve_table, load
from ergon.state import StateDir


class FakeCabal:
    """Tasks in memory: an A2A SendMessage makes one (or answers one), GET reads it."""

    def __init__(self, groups=None, refuse=None):
        self.tasks: dict[str, dict] = {}
        self.sends: list[tuple[str, dict]] = []
        self.groups = groups or {"devs": ["wright-a", "wright-b"]}
        self.refuse = refuse  # (status, body) to answer every send with
        self.conv_gets: list[str] = []
        self.lists: list[tuple[str, str]] = []  # (agent, contextId) of each ListTasks
        self.create_then_fail = False  # make the task, then answer the send with a 500
        self.list_fails = False  # answer ListTasks with a 503
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/admin/groups":
                    return self._send(200, {"groups": fake.groups})
                if path.startswith("/admin/conversations/"):
                    fake.conv_gets.append(unquote(path.rsplit("/", 1)[1]))
                    t = fake.tasks.get(unquote(path.rsplit("/", 1)[1]))
                    return self._send(200, {"conversation": t}) if t else self._send(404, {"detail": "no task"})
                if path == "/admin/tasks/running":
                    return self._send(200, {"tasks": [t for t in fake.tasks.values() if t["state"] == "working"]})
                if path == "/admin/conversations":
                    want = parse_qs(urlsplit(self.path).query).get("state", [None])[0]
                    return self._send(200, {"conversations": [t for t in fake.tasks.values()
                                                              if want is None or t["state"] == want]})
                if path == "/reviews":
                    return self._send(200, {"runs": []})
                return self._send(404, {"detail": "no"})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                path = urlsplit(self.path).path
                if not (path.startswith("/agents/") and path.endswith("/a2a")):
                    return self._send(404, {"detail": "no"})
                agent = unquote(path.split("/")[2])
                if body.get("method") == "ListTasks":
                    ctx = body["params"]["contextId"]
                    fake.lists.append((agent, ctx))
                    if fake.list_fails:
                        return self._send(503, {"detail": "down"})
                    # As cabal 0.7.1: a task's contextId is stored only once it has ended.
                    found = [{"id": t["task_id"], "contextId": ctx} for t in fake.tasks.values()
                             if t.get("context") == ctx and t["target_agent"] == agent
                             and t["state"] in ("completed", "failed", "canceled", "rejected")]
                    return self._send(200, {"result": {"tasks": found}})
                fake.sends.append((agent, body))
                if fake.refuse:
                    return self._send(*fake.refuse)
                msg = body["params"]["message"]
                if msg.get("taskId"):
                    t = fake.tasks[msg["taskId"]]
                    t["state"] = "scheduled"
                    return self._send(200, {"result": {"task": {"id": t["task_id"],
                                                                "status": {"state": "TASK_STATE_SUBMITTED"}}}})
                tid = f"task-{len(fake.tasks) + 1}"
                fake.tasks[tid] = {"task_id": tid, "target_agent": agent, "state": "working",
                                   "context": msg.get("contextId")}
                if fake.create_then_fail:
                    return self._send(500, {"detail": "lost"})
                return self._send(200, {"result": {"task": {"id": tid, "status": {"state": "TASK_STATE_SUBMITTED"}}}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


AGENTS = (("temperance", None, "temperance"), ("wright-a", "devs", None), ("wright-b", "devs", None))


def make_housed(tmp_path, cabal_url, *, meter=True, serve_cfg=None, name="dev"):
    st = StateDir(name, root=tmp_path)
    st.ensure()
    (st.cabal_home / "identity.toml").write_text(f"port = {cabal_url.rsplit(':', 1)[1]}\n")
    (st.cabal_home / "token").write_text("op-token")
    agents = tuple(SimpleNamespace(name=n, group=g, fate=f, model=None, engine="litellm", bundle=Path("/nowhere/b"))
                   for n, g, f in AGENTS)
    s = SimpleNamespace(
        name=name, path=Path(f"/sets/{name}.toml"), agents=agents, deploy=None, cabal_port=7400, meter=meter,
        models={}, github_token_secret=None, cabal_review=None,
        serve=serve_cfg or ServeConfig(work_targets=("group:devs", "wright-a"), max_work_budget=50_000,
                                       max_open_work=2))
    return serve.Housed(s, st)


@pytest.fixture
def w(tmp_path):
    cabal = FakeCabal()
    h = make_housed(tmp_path, cabal.url)
    yield SimpleNamespace(cabal=cabal, housed=[h], h=h, tmp=tmp_path)
    cabal.close()


def call(w, name, **args):
    text, err = serve.call_tool(w.housed, None, name, args, by="ana@example.com")
    return (text if err else json.loads(text)), err


def start(w, request_id="req-0001", worker="wright-a", budget=10_000, brief="fix issue 3"):
    return call(w, "start_work", worker=worker, brief=brief, budget=budget, request_id=request_id)


# -- start_work --------------------------------------------------------------------------------

def test_start_work_sends_one_detached_task_with_its_budget_and_records_it(w):
    out, err = start(w)
    assert not err and out["key"] == "task-1" and out["worker"] == "wright-a"
    agent, body = w.cabal.sends[0]
    params = body["params"]
    assert agent == "wright-a" and params["configuration"] == {"returnImmediately": True}
    assert params["metadata"]["cabal_root_budget"] == 10_000
    assert params["metadata"]["ergon_serve_by"] == "ana@example.com"
    assert params["message"]["contextId"] == "ergon-serve-req-0001"
    assert params["message"]["parts"] == [{"text": "fix issue 3"}]
    rows = [json.loads(x) for x in w.h.work_log.read_text().splitlines()]
    assert rows[-1]["task_id"] == "task-1" and rows[-1]["by"] == "ana@example.com"


def test_start_work_is_refused_while_the_meter_is_off(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url, meter=False)
        out, err = start(SimpleNamespace(housed=[h]))
        assert err and "meter" in out
        assert cabal.sends == []
    finally:
        cabal.close()


@pytest.mark.parametrize("worker", ["wright-b", "temperance", "group:fates", "nobody"])
def test_only_a_worker_in_work_targets_gets_a_task(w, worker):
    out, err = start(w, worker=worker)
    assert err and "work_targets" in out
    assert w.cabal.sends == []


def test_an_empty_work_targets_allows_none(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url, serve_cfg=ServeConfig(max_work_budget=50_000))
        out, err = start(SimpleNamespace(housed=[h]))
        assert err and "work_targets" in out and cabal.sends == []
    finally:
        cabal.close()


@pytest.mark.parametrize("budget", [0, -5, 50_001, True, "10000", 1.5])
def test_a_budget_outside_one_to_the_cap_is_refused(w, budget):
    _, err = start(w, budget=budget)
    assert err
    assert w.cabal.sends == []


def test_the_budget_cap_itself_is_allowed(w):
    out, err = start(w, budget=50_000)
    assert not err and out["budget"] == 50_000


def test_the_open_cap_counts_this_servers_tasks_until_they_end(w):
    assert not start(w, "req-0001")[1] and not start(w, "req-0002")[1]
    out, err = start(w, "req-0003")
    assert err and "max_open_work" in out and len(w.cabal.sends) == 2
    w.cabal.tasks["task-1"]["state"] = "completed"
    out, err = start(w, "req-0003")
    assert not err and out["key"] == "task-3"


def test_a_question_still_counts_as_open(w):
    start(w, "req-0001")
    start(w, "req-0002")
    w.cabal.tasks["task-1"]["state"] = "input-required"
    assert start(w, "req-0003")[1]


def test_a_retry_with_the_same_request_id_returns_the_first_task(w):
    first, _ = start(w, "req-0001")
    again, err = start(w, "req-0001")
    assert not err and again["key"] == first["key"] and "nothing new" in again["note"]
    assert len(w.cabal.sends) == 1


def test_a_lost_reply_is_not_sent_again_under_the_same_id(w):
    w.h.work_log.parent.mkdir(parents=True, exist_ok=True)
    w.h.work_log.write_text(json.dumps({"request_id": "req-0001", "worker": "wright-a"}) + "\n")
    out, err = start(w, "req-0001")
    assert err and "lost" in out and w.cabal.sends == []


def test_a_send_cabal_refused_can_be_retried_under_the_same_id(w):
    w.cabal.refuse = (403, {"detail": "no"})
    assert start(w, "req-0001")[1]
    w.cabal.refuse = None
    out, err = start(w, "req-0001")
    assert not err and out["key"] == "task-1"


@pytest.mark.parametrize("request_id", ["short", "has space 123", "x" * 65, "a/b/c/d/e"])
def test_a_bad_request_id_is_refused(w, request_id):
    assert start(w, request_id)[1]
    assert w.cabal.sends == []


def test_a_group_goes_through_its_first_member_with_cabal_group(w):
    _, err = start(w, worker="group:devs")
    agent, body = w.cabal.sends[0]
    assert not err and agent == "wright-a" and body["params"]["metadata"]["cabal_group"] == "devs"


def test_an_empty_or_huge_brief_is_refused(w):
    assert start(w, brief="  ")[1]
    assert start(w, brief="x" * (serve.BRIEF_MAX + 1))[1]
    assert w.cabal.sends == []


# -- answer --------------------------------------------------------------------------------

def test_answer_sends_the_text_to_the_task_that_asked(w):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "wright-b", "state": "input-required"}
    out, err = call(w, "answer", key="t-9", text="use the second option")
    assert not err and out["who"] == "wright-b" and out["state"] == "submitted"
    agent, body = w.cabal.sends[0]
    assert agent == "wright-b"
    assert body["params"]["message"]["taskId"] == "t-9"
    assert body["params"]["message"]["parts"] == [{"text": "use the second option"}]


def test_answer_refuses_a_task_that_isnt_waiting(w):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "wright-b", "state": "working"}
    out, err = call(w, "answer", key="t-9", text="yes")
    assert err and "not waiting" in out and w.cabal.sends == []


def test_answer_refuses_another_agents_task(w):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "outsider", "state": "input-required"}
    out, err = call(w, "answer", key="t-9", text="yes")
    assert err and "isn't one of" in out and w.cabal.sends == []


@pytest.mark.parametrize("key,text", [("t-9", " "), ("t-9", "x" * (serve.ANSWER_MAX + 1)), ("o/r#1", "yes"),
                                      ("../admin", "yes"), ("..", "yes"), (".x", "yes"), ("missing", "yes")])
def test_answer_refuses_bad_input(w, key, text):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "wright-b", "state": "input-required"}
    assert call(w, "answer", key=key, text=text)[1]
    assert w.cabal.sends == []


# -- setup_status --------------------------------------------------------------------------

class GH:
    def __init__(self, token=None, limit=5000):
        self.token, self.limit = token, limit

    def _get(self, path):
        assert path == "/rate_limit"
        return {"resources": {"core": {"limit": self.limit}}}


def test_setup_status_answers_with_half_the_setup_missing_and_names_a_next_step(tmp_path):
    st = StateDir("dev", root=tmp_path)  # never up: no cabal, no token
    h = make_housed(tmp_path / "x", "http://127.0.0.1:9", meter=False,
                    serve_cfg=ServeConfig(max_work_budget=10))
    h = serve.Housed(h.set, st)
    out = serve.setup_status([h], GH())["sets"][0]
    by = {c["check"]: c for c in out["checks"]}
    assert by["cabal"]["ok"] is False and "ergon up" in by["cabal"]["next"]
    assert by["github"]["ok"] is False and "GH_TOKEN" in by["github"]["next"]
    assert by["start_work"]["ok"] is False and "meter" in by["start_work"]["next"]
    assert out["next"] == by["github"]["next"]


def test_setup_status_never_returns_a_secret_value(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url)
        h.set.github_token_secret = "review-token"
        h.state.write_secret("review-token", "ghp_SECRETVALUE123")
        out = json.dumps(serve.setup_status([h], GH(token="ghp_SERVETOKEN456")))
        assert "SECRETVALUE" not in out and "SERVETOKEN" not in out
        by = {c["check"]: c for c in json.loads(out)["sets"][0]["checks"]}
        assert by["review_token"]["ok"] is True and by["github"]["ok"] is True and by["cabal"]["ok"] is True
    finally:
        cabal.close()


class GH401(GH):
    def _get(self, path):
        raise serve.SourceError("GitHub answered 401 to /rate_limit", 401)


class GHDown(GH):
    def _get(self, path):
        raise serve.SourceError("GitHub unreachable: URLError")


def test_setup_status_says_when_github_refuses_the_token(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url)
        by = {c["check"]: c for c in serve.setup_status([h], GH401(token="x"))["sets"][0]["checks"]}
        assert by["github"]["ok"] is False and "refused" in by["github"]["detail"]
        assert "replace the token" in by["github"]["next"]
        by = {c["check"]: c for c in serve.setup_status([h], GHDown(token="x"))["sets"][0]["checks"]}
        assert "didn't answer" in by["github"]["detail"] and "URLError" not in json.dumps(by)
    finally:
        cabal.close()


def test_setup_status_tells_an_ended_login_from_a_cabal_that_is_down(tmp_path, monkeypatch):
    for status, detail, step in ((401, "the set's login to its cabal has ended", "restart"),
                                 (None, "the set's cabal doesn't answer", "ergon up")):
        def refuse(*_a, _s=status, **_k):
            raise serve.CabalError("no", _s)
        h = make_housed(tmp_path / str(status), "http://127.0.0.1:9")
        monkeypatch.setattr(serve.Cabal, "get", refuse)
        by = {c["check"]: c for c in serve.setup_status([h], GH())["sets"][0]["checks"]}
        assert by["cabal"]["ok"] is False and by["cabal"]["detail"] == detail and step in by["cabal"]["next"]


def test_setup_status_names_no_absolute_path_and_no_raw_error(tmp_path):
    h = make_housed(tmp_path, "http://127.0.0.1:9", meter=False)
    h.set.github_token_secret = "review-token"
    (h.state.cabal_home / "token").unlink()
    out = json.dumps(serve.setup_status([h], GH()))
    assert str(tmp_path) not in out and "/sets/" not in out
    assert "operator token" not in out  # the cabal client's own error text
    by = {c["check"]: c for c in json.loads(out)["sets"][0]["checks"]}
    assert "secrets/review-token" in by["review_token"]["next"] and "dev.toml" in by["cabal"]["next"]


def test_setup_status_says_which_model_keys_it_checked(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url)
        key = tmp_path / "gw.key"
        h.set.agents = (SimpleNamespace(name="wright-a", group=None, fate=None, model="gw/m", engine="pi", bundle=Path("/nowhere/b")),
                        SimpleNamespace(name="wright-b", group=None, fate=None, model="local/m", engine="pi", bundle=Path("/nowhere/b")))
        h.set.models = {"gw": SimpleNamespace(key_file=key), "local": SimpleNamespace(key_file=None)}
        by = {c["check"]: c for c in serve.setup_status([h], GH())["sets"][0]["checks"]}
        assert by["model"]["ok"] is False and "gw: key missing" in by["model"]["detail"]
        key.write_text("k")
        by = {c["check"]: c for c in serve.setup_status([h], GH())["sets"][0]["checks"]}
        assert by["model"]["ok"] is True and by["model"]["detail"] == "gw: key there; local: no key needed"
    finally:
        cabal.close()


def test_tools_list_has_the_new_tools_and_each_takes_only_its_own_arguments(w):
    names = {t["name"] for t in serve.TOOLS}
    assert {"start_work", "answer", "setup_status"} <= names
    out, err = call(w, "setup_status", set="dev", extra="x")
    assert err and "takes" in out


# -- the [serve] table -----------------------------------------------------------------------

def test_the_serve_table_checks_the_work_keys():
    got = _serve_table({"serve": {"work_targets": ["group:devs", "wright-a", "wright-a"], "max_open_work": 1}})
    assert got.work_targets == ("group:devs", "wright-a") and got.max_open_work == 1
    assert got.max_work_budget == 200_000
    for bad in ({"work_targets": "wright-a"}, {"work_targets": ["a b"]}, {"max_work_budget": -1},
                {"max_open_work": True}):
        with pytest.raises(ConfigError):
            _serve_table({"serve": bad})


def test_a_work_target_must_be_one_of_the_sets_agents_or_groups(tmp_path):
    bundle = tmp_path / "b"
    bundle.mkdir()
    (bundle / "agent.yaml").write_text("name: w\n")
    base = ("[set]\nname = \"dev\"\n[cabal]\nport = 7400\n"
            "[[agent]]\nname = \"wright-a\"\nbundle = \"b\"\nport = 9301\ngroup = \"devs\"\n")
    for target, ok in (("wright-a", True), ("group:devs", True), ("wright-z", False), ("group:nope", False)):
        f = tmp_path / "set.toml"
        f.write_text(base + f"[serve]\nwork_targets = [\"{target}\"]\n")
        if ok:
            assert load(f).serve.work_targets == (target,)
        else:
            with pytest.raises(ConfigError):
                load(f)


def primus_set(tmp_path, target):
    f = tmp_path / "set.toml"
    f.write_text('[set]\nname = "dev"\n[cabal]\nport = 7400\n'
                 '[[agent]]\nname = "wright-a"\narchetype = "wright"\nport = 9301\ngroup = "devs"\n'
                 '[[agent]]\nname = "lead"\narchetype = "primus"\nport = 9302\ngroup = "leads"\n'
                 f'[serve]\nwork_targets = ["{target}"]\n')
    return f


@pytest.mark.parametrize("target,ok", [("wright-a", True), ("group:devs", True), ("lead", False),
                                       ("group:leads", False)])
def test_a_real_primus_cant_be_a_work_target(tmp_path, target, ok):
    if ok:
        assert load(primus_set(tmp_path, target)).serve.work_targets == (target,)
    else:
        with pytest.raises(ConfigError, match="primus"):
            load(primus_set(tmp_path, target))


def test_setup_status_and_a_groups_members_use_the_same_wright_test(w, tmp_path):
    agents = load(primus_set(tmp_path, "group:devs")).agents
    w.h.set.agents = agents
    workers = next(c for c in serve.setup_status(w.housed, GH())["sets"][0]["checks"] if c["check"] == "workers")
    assert "wright-a" in workers["detail"] and "lead" not in workers["detail"]
    w.cabal.groups = {"devs": ["wright-a", "lead"]}  # cabal's live group differs from the set file
    out, err = start(w, worker="group:devs")
    assert err and "lead" in out and not w.cabal.sends


def test_an_answer_whose_reply_is_lost_says_it_may_have_landed(w):
    w.cabal.create_then_fail = False
    tid = start(w)[0]["key"]
    w.cabal.tasks[tid]["state"] = "input-required"
    w.cabal.refuse = (503, {"detail": "busy"})
    out, err = call(w, "answer", key=tid, text="use main")
    assert err and "may have reached" in out and "can't send it twice" in out
    rows = [json.loads(x) for x in w.h.answer_log.read_text().splitlines()]
    assert rows[-1]["reply_lost"] is True and rows[-1]["by"] == "ana@example.com"


def test_list_workers_shows_who_start_work_may_send_to(w):
    out, err = call(w, "list_workers", set="dev")
    assert not err and out["sets"][0]["work_targets"] == ["group:devs", "wright-a"]


@pytest.mark.parametrize("reply", [(500, {"detail": "boom"}), (200, {"result": {}})])
def test_a_lost_send_says_it_may_have_started_and_to_retry_with_the_same_id(w, reply):
    w.cabal.refuse = reply
    out, err = start(w, "req-0001")
    assert err and "may have started" in out and "same request_id req-0001" in out and "not with a new one" in out


def test_setup_status_refuses_an_unknown_set_before_asking_github(w):
    class Counting(GH):
        calls = 0

        def _get(self, path):
            Counting.calls += 1
            return super()._get(path)
    out, err = serve.call_tool(w.housed, Counting(token="x"), "setup_status", {"set": "nope"}, by="ana@example.com")
    assert err and Counting.calls == 0


@pytest.mark.parametrize("answer,shown,step", [(True, "there", False), (False, "missing", True),
                                               (ConfigError("no claude"), "can't be checked", False)])
def test_setup_status_asks_claude_for_the_login_as_ergon_up_does(w, monkeypatch, answer, shown, step):
    def logged_in(cfg):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(serve, "claude_logged_in", logged_in)
    w.h.set.agents = (SimpleNamespace(name="wright-a", group=None, fate=None, model=None, engine="claude-code",
                                      bundle=Path("/nowhere/b")),)
    model = next(c for c in serve.setup_status(w.housed, GH())["sets"][0]["checks"] if c["check"] == "model")
    assert f"Claude Code login: {shown}" in model["detail"] and ("ergon login" in model.get("next", "")) is step


# -- findings from the full reads ---------------------------------------------------------------

def test_a_reply_with_no_task_keeps_the_pending_line(w):
    w.cabal.refuse = (200, {"result": {}})
    assert start(w, "req-0001")[1]
    w.cabal.refuse = None
    out, err = start(w, "req-0001")
    assert err and "lost" in out and len(w.cabal.sends) == 1


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_refusal_that_may_have_acted_keeps_the_pending_line(w, status):
    w.cabal.refuse = (status, {"detail": "busy"})
    assert start(w, "req-0001")[1]
    w.cabal.refuse = None
    out, err = start(w, "req-0001")
    assert err and "lost" in out


def test_a_json_rpc_error_can_be_retried_under_the_same_id(w):
    w.cabal.refuse = (200, {"error": {"code": -32602, "message": "bad params"}})
    out, err = start(w, "req-0001")
    assert err and "bad params" in out
    w.cabal.refuse = None
    assert not start(w, "req-0001")[1]


def test_a_lost_reply_counts_against_the_open_cap(w):
    w.cabal.refuse = (500, {"detail": "x"})
    start(w, "req-0001")
    w.cabal.refuse = None
    assert not start(w, "req-0002")[1]
    out, err = start(w, "req-0003")
    assert err and "max_open_work" in out


def test_a_lost_send_that_never_started_holds_its_place_until_cancelled(w):
    w.cabal.refuse = (500, {"detail": "x"})  # no task made
    start(w, "req-0001")
    w.cabal.refuse = None
    start(w, "req-0002")
    out, err = start(w, "req-0003")
    assert err and "request:req-0001" in out and "cancel" in out
    assert ("wright-a", "ergon-serve-req-0001") in w.cabal.lists
    out, err = call(w, "cancel", key="request:req-0001")
    assert not err and out["abandoned"] is True
    out, err = start(w, "req-0003")
    assert not err, out
    out, err = call(w, "cancel", key="request:req-0001")
    assert err and "isn't a lost send" in out


def test_a_retry_of_a_lost_send_asks_cabal_first(w):
    w.cabal.create_then_fail = True  # task-1 made, the reply lost
    start(w, "req-0001")
    w.cabal.create_then_fail = False
    n = len(w.cabal.sends)
    out, err = start(w, "req-0001")  # still running: not found, refused, nothing sent
    assert err and "request:req-0001" in out and len(w.cabal.sends) == n
    w.cabal.list_fails = True
    out, err = start(w, "req-0001")
    assert err and "didn't answer" in out and len(w.cabal.sends) == n
    w.cabal.list_fails = False
    w.cabal.tasks["task-1"]["state"] = "completed"
    out, err = start(w, "req-0001")  # ended: found, returned
    assert not err and out["key"] == "task-1" and len(w.cabal.sends) == n


def test_an_abandoned_request_id_is_used_up(w):
    w.cabal.create_then_fail = True  # task-1 made and still running, the reply lost
    start(w, "req-0001")
    w.cabal.create_then_fail = False
    out, err = call(w, "cancel", key="request:req-0001")
    assert not err and out["abandoned"] is True
    n = len(w.cabal.sends)
    out, err = start(w, "req-0001")
    assert err and "new request_id" in out and len(w.cabal.sends) == n


def test_a_lost_send_that_started_is_found_by_its_context_id_once_it_ends(w):
    w.cabal.create_then_fail = True  # task-1 made, the reply lost
    start(w, "req-0001")
    w.cabal.create_then_fail = False
    start(w, "req-0002")
    out, err = start(w, "req-0003")
    assert err and "request:req-0001" in out  # still running: it can't be told from never started
    w.cabal.tasks["task-1"]["state"] = "completed"
    out, err = start(w, "req-0003")
    assert not err, out
    rows = [json.loads(line) for line in (w.h.state.root / "serve" / "work.jsonl").read_text().splitlines()]
    assert {"request_id": "req-0001", "task_id": "task-1", "found": "contextId"}.items() <= \
        next(r for r in rows if r.get("found")).items()
    out, err = start(w, "req-0001")  # a retry now finds the first task
    assert not err and out["key"] == "task-1"


def test_a_lost_send_counts_open_when_cabal_cant_be_asked(w):
    w.cabal.refuse = (500, {"detail": "x"})
    start(w, "req-0001")
    w.cabal.refuse, w.cabal.list_fails = None, True
    n = len(w.cabal.sends)
    out, err = start(w, "req-0002")
    assert err and "didn't answer" in out and len(w.cabal.sends) == n
    out, err = call(w, "cancel", key="request:req-0001")
    assert err and "didn't answer" in out
    assert not any(json.loads(line).get("abandoned")
                   for line in (w.h.state.root / "serve" / "work.jsonl").read_text().splitlines())


@pytest.mark.parametrize("change", [{"brief": "other"}, {"worker": "group:devs"}, {"budget": 9_999}])
def test_reusing_a_request_id_for_different_work_is_refused(w, change):
    start(w, "req-0001")
    out, err = start(w, "req-0001", **change)
    assert err and "different" in out and len(w.cabal.sends) == 1


def test_an_ended_task_is_not_asked_about_again(w):
    start(w, "req-0001")
    w.cabal.tasks["task-1"]["state"] = "completed"
    start(w, "req-0002")
    w.cabal.conv_gets.clear()
    start(w, "req-0003")
    assert "task-1" not in w.cabal.conv_gets and "task-2" in w.cabal.conv_gets


def test_answer_refuses_a_review_seats_task(w):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "temperance", "state": "input-required",
                            "caller_agent": "cabal:reviews"}
    out, err = call(w, "answer", key="t-9", text="yes")
    assert err and "review seat" in out and w.cabal.sends == []


def test_answer_records_who_answered(w):
    w.cabal.tasks["t-9"] = {"task_id": "t-9", "target_agent": "wright-b", "state": "input-required"}
    call(w, "answer", key="t-9", text="yes")
    (row,) = [json.loads(x) for x in w.h.answer_log.read_text().splitlines()]
    assert row["task_id"] == "t-9" and row["by"] == "ana@example.com" and "yes" not in json.dumps(row)


@pytest.mark.parametrize("target,ok", [("wright-a", True), ("group:devs", True), ("temperance", False),
                                       ("group:mixed", False), ("group:fates", False), ("lead", False),
                                       ("group:leads", False)])
def test_a_fate_or_the_primus_or_a_group_holding_one_cant_be_a_work_target(target, ok):
    from ergon.config import check_work_targets
    from ergon.fates import archetype_dir
    bundle = Path("/nowhere/wright")
    agents = (SimpleNamespace(name="wright-a", fate=None, group="devs", bundle=bundle),
              SimpleNamespace(name="wright-b", fate=None, group="mixed", bundle=bundle),
              SimpleNamespace(name="wright-c", fate=None, group="leads", bundle=bundle),
              SimpleNamespace(name="lead", fate=None, group="leads", bundle=archetype_dir("primus")),
              SimpleNamespace(name="temperance", fate="temperance", group="mixed", bundle=bundle),
              SimpleNamespace(name="prudence", fate="prudence", group="fates", bundle=bundle))
    if ok:
        check_work_targets((target,), agents)
    else:
        with pytest.raises(ConfigError, match="Fate seat"):
            check_work_targets((target,), agents)


# -- what list_work and get_work show of start_work's tasks ---------------------------------------

def _groups(w):
    out, err = call(w, "list_work")
    assert not err
    return {g: [(i["key"], i["title"], i["state"]) for i in out["sets"][0][g]] for g in serve.GROUPS}


@pytest.mark.parametrize("end", ["completed", "failed"])
def test_a_task_from_start_work_shows_with_its_title_while_working_and_after_it_ends(w, end):
    from datetime import UTC, datetime
    start(w, brief="fix issue 3\n\nThe test in tests/test_a.py fails on main.")
    assert _groups(w)["in_progress"] == [("task-1", "fix issue 3", "working")]
    w.cabal.tasks["task-1"].update(state=end, updated_at=datetime.now(UTC).isoformat())
    assert _groups(w) == {"needs_you": [], "in_progress": [], "done_today": [("task-1", "fix issue 3", end)]}


def test_a_task_given_this_week_that_ended_before_today_is_left_out(w):
    from datetime import UTC, datetime, timedelta
    start(w)  # given now, so cabal is asked about it; it ended yesterday
    w.cabal.tasks["task-1"].update(state="completed", updated_at=(datetime.now(UTC) - timedelta(days=1)).isoformat())
    assert _groups(w)["done_today"] == []
    assert "task-1" in w.cabal.conv_gets


def test_a_task_seen_ended_by_a_later_start_work_keeps_its_title_and_shows_once(w):
    from datetime import UTC, datetime
    start(w, request_id="req-0001", brief="first task")
    w.cabal.tasks["task-1"].update(state="completed", updated_at=datetime.now(UTC).isoformat())
    start(w, request_id="req-0002", brief="second task")  # it records task-1's end, a row with no title
    assert any(json.loads(x).get("ended") for x in w.h.work_log.read_text().splitlines())
    g = _groups(w)
    assert g["done_today"] == [("task-1", "first task", "completed")]
    assert g["in_progress"] == [("task-2", "second task", "working")]


def test_a_task_started_before_today_that_ended_today_is_done_today(w):
    from datetime import UTC, datetime, timedelta
    start(w)
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    rows = [json.loads(x) for x in w.h.work_log.read_text().splitlines()]
    w.h.work_log.write_text("".join(json.dumps({**r, "at": yesterday}) + "\n" for r in rows))
    w.cabal.tasks["task-1"].update(state="completed", updated_at=datetime.now(UTC).isoformat())
    assert _groups(w)["done_today"] == [("task-1", "fix issue 3", "completed")]


@pytest.mark.parametrize("role", ["user", "ROLE_USER"])  # cabal stores "user"; A2A v1 says ROLE_USER
def test_get_work_on_a_task_not_yet_started_gives_no_reply_not_its_brief(w, role):
    start(w, brief="the secret plan")
    w.cabal.tasks["task-1"].update(state="scheduled", result={"status": {"state": "submitted", "message": {
        "role": role, "parts": [{"text": "the secret plan"}]}}})
    out, err = call(w, "get_work", key="task-1")
    assert not err and out["reply"] == ""
    w.cabal.tasks["task-1"].update(state="completed", result={"status": {"state": "TASK_STATE_COMPLETED", "message": {
        "role": "ROLE_AGENT", "parts": [{"text": "done"}]}}})
    assert call(w, "get_work", key="task-1")[0]["reply"] == "done"


def test_start_works_schema_gives_request_ids_rule():
    tool = next(t for t in serve.TOOLS if t["name"] == "start_work")
    rid = tool["inputSchema"]["properties"]["request_id"]
    assert (rid["minLength"], rid["maxLength"]) == (8, 64) and serve.REQUEST_ID_RE.pattern == rid["pattern"]


def test_a_task_waiting_for_a_free_developer_shows_in_progress_once(w):
    # One developer, two jobs: cabal holds the second `scheduled` until the first ends.
    start(w, brief="fix issue 3")
    start(w, request_id="req-0002", brief="fix issue 4")
    w.cabal.tasks["task-2"]["state"] = "scheduled"
    assert _groups(w)["in_progress"] == [("task-1", "fix issue 3", "working"), ("task-2", "fix issue 4", "waiting")]
    out, _ = call(w, "list_work")
    (waiting,) = [i for i in out["sets"][0]["in_progress"] if i["key"] == "task-2"]
    assert waiting["waiting_on"] == ["a free developer"]
    w.cabal.tasks["task-2"]["state"] = "submitted"
    assert [k for k, _, _ in _groups(w)["in_progress"]] == ["task-1", "task-2"]


def test_a_waiting_task_older_than_the_lookback_still_shows(w, monkeypatch):
    start(w, brief="fix issue 3")
    w.cabal.tasks["task-1"]["state"] = "scheduled"
    monkeypatch.setattr(serve, "CHAT_LOOKBACK", 0)  # the lookback asks about no task at all
    assert _groups(w)["in_progress"] == [("task-1", "fix issue 3", "waiting")]


def test_a_waiting_task_start_work_didnt_give_isnt_shown_as_waiting_for_a_developer(w):
    # A [[schedule]]'s task waits for its start time, not for a developer.
    w.cabal.tasks["sched-1"] = {"task_id": "sched-1", "state": "scheduled", "target_agent": "wright-a"}
    assert _groups(w)["in_progress"] == []


def test_a_failed_task_from_chat_says_why(w):
    start(w)
    w.cabal.tasks["task-1"].update(state="failed", result={"metadata": {"cabal_reason_message": "the budget is spent"}})
    out, err = call(w, "get_work", key="task-1")
    assert not err and out["reason"] == "the budget is spent"


def test_the_tool_list_and_a_refusal_name_who_takes_work(w):
    got = serve.handle_rpc(w.housed, None, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, by="ana@example.com")
    tool = next(t for t in got["result"]["tools"] if t["name"] == "start_work")
    assert tool["inputSchema"]["properties"]["worker"]["description"] == "exactly one of: group:devs, wright-a"
    assert "description" not in next(t for t in serve.TOOLS if t["name"] == "start_work")["inputSchema"]["properties"]["worker"]
    out, err = start(w, worker="wright-b")
    assert err and "Use worker: group:devs or wright-a" in out and w.cabal.sends == []
