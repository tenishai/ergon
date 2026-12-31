"""ergon serve: GET /work and the read-only MCP tools (issues 48, 49), against a fake cabal and a
fake GitHub on loopback ports, with seats from recorded sidecars or recorded pod lists."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from ergon import serve
from ergon.config import ServeConfig
from ergon.state import Holder, StateDir

NOW = datetime.now(UTC).replace(microsecond=0)
TODAY = NOW.replace(hour=0, minute=0, second=0)


def iso(d: datetime) -> str:
    return d.isoformat()


def step(idx, seat, state, task_id, **outcome):
    return {"idx": idx, "seat": seat, "sha": "a" * 40, "task_id": task_id, "state": state, "outcome": outcome}


def run(rid, pr, state, updated, steps=(), rnd=1, repo="o/r"):
    return {"id": rid, "repo": repo, "pr": pr, "sha": "a" * 40, "round": rnd, "state": state,
            "updated_at": iso(updated), "steps": list(steps)}


def a2a(text):
    return {"id": "x", "status": {"state": "completed", "message": {"role": "agent", "parts": [{"kind": "text", "text": text}]}}}


class Fake:
    """A loopback HTTP server answering from `routes` (path without query -> body or callable)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []
        self.status: dict[str, int] = {}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):  # noqa: N802
                url = urlsplit(self.path)
                fake.calls.append((url.path, url.query))
                code = fake.status.get(url.path, 200)
                body = fake.routes.get(url.path)
                if callable(body):
                    body = body(parse_qs(url.query))
                if body is None and code == 200:
                    code = 404
                data = json.dumps(body if code == 200 else {"detail": "no"}).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


RUNS = [
    run("r-new", 7, "running", NOW, [step(0, "temperance", "passed", "t-7a", wrong=0, risky=2),
                                     step(1, "prudence", "running", "t-7b")], rnd=2),
    run("r-appr", 8, "approved", NOW - timedelta(hours=2),
        [step(0, "prudence", "passed", "t-8", verdict="APPROVED")]),
    run("r-old7", 7, "changes", NOW - timedelta(days=1)),  # older run of PR 7: the newest wins
    run("r-merged", 9, "merged", NOW),
    run("r-stale", 10, "approved", NOW - timedelta(days=8)),  # ended outside the window
    run("r-fail", 11, "failed", NOW - timedelta(hours=1)),
]
RUNNING = {"tasks": [
    {"task_id": "t-7b", "target_agent": "prudence", "caller_agent": "cabal:reviews", "state": "working",
     "started_at": iso(NOW - timedelta(minutes=4))},
    {"task_id": "t-code", "target_agent": "wright-a", "caller_agent": "operator:ergon", "state": "working",
     "started_at": iso(NOW - timedelta(minutes=12))},
]}
QUESTIONS = {"conversations": [{"task_id": "t-ask", "target_agent": "wright-b", "state": "input-required",
                                "updated_at": iso(NOW), "result_snippet": "Which branch should I use?"}]}


def cabal_routes():
    return {
        "/reviews": lambda q: {"runs": RUNS},
        "/admin/tasks/running": RUNNING,
        "/admin/conversations": lambda q: QUESTIONS if q.get("state") == ["input-required"] else {"conversations": []},
        "/admin/groups": {"groups": {"wright": ["wright-a", "wright-b"], "fates": ["temperance", "prudence"]}},
        "/reviews/r-appr": {"run": RUNS[1]},
        "/admin/conversations/t-8": {"conversation": {"state": "completed", "target_agent": "prudence",
                                                      "result": a2a("APPROVED: looks right")}},
        "/admin/conversations/t-gone": {"conversation": {"state": "completed", "target_agent": "wright-a",
                                                         "result": a2a("done, PR o/r#12")}},
    }


def pr_body(n, title, state="open", merged=False, closed_at=None):
    return {"title": title, "html_url": f"https://github.com/o/r/pull/{n}", "state": state, "merged": merged,
            "merged_at": closed_at if merged else None, "closed_at": closed_at, "head": {"sha": f"{n:040d}"}}


def gh_routes():
    return {
        "/repos/o/r/pulls/7": pr_body(7, "seven"),
        "/repos/o/r/pulls/8": pr_body(8, "eight"),
        "/repos/o/r/pulls/9": pr_body(9, "nine", "closed", True, iso(NOW)),
        "/repos/o/r/pulls/11": pr_body(11, "eleven"),
        **{f"/repos/o/r/commits/{n:040d}/check-runs": {"check_runs": []} for n in (7, 9, 11)},
        f"/repos/o/r/commits/{8:040d}/check-runs": {"check_runs": [
            {"status": "completed", "conclusion": "success"}, {"status": "completed", "conclusion": "failure"},
            {"status": "in_progress", "conclusion": None}]},
    }


AGENTS = ("temperance", "prudence", "wright-a", "wright-b")


def make_set(name="wright", deploy=None):
    return SimpleNamespace(name=name, agents=tuple(SimpleNamespace(name=a) for a in AGENTS),
                           deploy=deploy, cabal_port=7400, serve=ServeConfig())


def make_state(tmp_path, name, cabal_url, token="op-token"):
    st = StateDir(name, root=tmp_path)
    st.ensure()
    (st.cabal_home / "identity.toml").write_text(f"port = {cabal_url.rsplit(':', 1)[1]}\n")
    (st.cabal_home / "token").write_text(token)
    return st


@pytest.fixture
def world(tmp_path):
    cabal, gh = Fake(cabal_routes()), Fake(gh_routes())
    st = make_state(tmp_path, "wright", cabal.url)
    st.record(Holder("prudence", os.getpid(), 0, 9001, [], time.time() - 60))
    st.record(Holder("wright-a", 2 ** 22 + 12345, 0, 9002, [], time.time() - 60))  # a pid that isn't running
    st.record(Holder("cabal", os.getpid(), 0, 7400, [], time.time()))  # not a seat
    h = serve.Housed(make_set(), st)
    yield SimpleNamespace(cabal=cabal, gh=gh, housed=[h], github=serve.GitHub(api=gh.url), state=st)
    cabal.close()
    gh.close()


def keys(block, group):
    return [i["key"] for i in block["items"][group]]


def test_items_are_grouped_and_a_prs_newest_run_wins(world):
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert b["errors"] == []
    assert keys(b, "needs_you") == ["o/r#8", "o/r#11", "t-ask"]
    assert keys(b, "in_progress") == ["o/r#7", "t-code"]
    assert keys(b, "done_today") == ["o/r#9"]
    seven = b["items"]["in_progress"][0]
    assert seven["state"] == "in review" and seven["review"]["id"] == "r-new"
    assert seven["who"] == "prudence (round 2)"
    assert seven["review"]["seats"]["temperance"] == {"state": "passed", "wrong": 0, "risky": 2}
    eight = b["items"]["needs_you"][0]
    assert eight["waiting_on"] == ["your merge"] and eight["title"] == "eight"
    assert eight["github"]["checks"] == {"passed": 1, "failed": 1, "pending": 1}
    ask = b["items"]["needs_you"][2]
    assert ask["question"] == "Which branch should I use?" and ask["who"] == "wright-b"


def test_a_review_seats_task_is_not_its_own_item_but_shows_on_the_seat(world):
    b = serve.build_set(world.housed[0], world.github, NOW)
    all_keys = [k for g in serve.GROUPS for k in keys(b, g)]
    assert "t-7b" not in all_keys
    seats = {s["seat"]: s for s in b["seats"]}
    assert seats["prudence"]["working_on"] == "o/r#7"
    assert seats["prudence"]["status"] == "Running" and seats["prudence"]["restarts"] is None
    assert seats["wright-a"]["status"] == "Gone" and seats["wright-a"]["working_on"] == "t-code"
    assert "cabal" not in seats


def test_a_pr_merged_on_github_is_done_today_or_gone(world):
    world.gh.routes["/repos/o/r/pulls/8"] = pr_body(8, "eight", "closed", True, iso(NOW))
    world.gh.routes["/repos/o/r/pulls/11"] = pr_body(11, "eleven", "closed", False, iso(TODAY - timedelta(hours=1)))
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert "o/r#8" in keys(b, "done_today")
    assert "o/r#11" not in [k for g in serve.GROUPS for k in keys(b, g)]


def test_cabal_down_empties_the_items_and_says_so(world, tmp_path):
    (world.state.cabal_home / "token").write_text("")
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert [e["source"] for e in b["errors"]] == ["cabal"]
    assert all(not b["items"][g] for g in serve.GROUPS)
    assert {s["seat"] for s in b["seats"]} == {"prudence", "wright-a"}
    world.cabal.close()
    (world.state.cabal_home / "token").write_text("op-token")
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert b["errors"][0]["source"] == "cabal" and "unreachable" in b["errors"][0]["detail"]
    assert "op-token" not in json.dumps(b)


def test_a_cabal_failure_on_its_last_call_drops_what_the_earlier_calls_read(world):
    world.cabal.status["/admin/conversations"] = 500
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert [e["source"] for e in b["errors"]] == ["cabal"]
    assert all(not b["items"][g] for g in serve.GROUPS)
    assert all(s["working_on"] is None for s in b["seats"])


def plan_routes(old_done=False):
    issue = {"id": "i1", "position": 1, "title": "Parse", "state": "blocked", "repo": "o/r", "pr": 7, "failed_tries": 1,
             "next": {"who": "operator", "why": "which grammar?"}, "brief": "not on the page"}
    rows = {"approved": {"id": "p1", "title": "Parser", "state": "approved", "paused_reason": None, "updated_at": iso(NOW)},
            "done": {"id": "p0", "title": "Old", "state": "done", "paused_reason": None, "updated_at": iso(NOW - timedelta(days=2))}}
    return {"/work/plans": lambda q: {"plans": [rows[s] for s in q["state"] if s in rows]},
            "/work/plans/p1": {"plan": {**rows["approved"], "issues": [issue]}}}


def test_open_plans_are_listed_with_who_acts_next(world):
    housed, github, cabal = world.housed, world.github, world.cabal
    cabal.routes.update(plan_routes())
    [block] = serve.build(housed, github)["sets"]
    assert block["plans"] == [{"id": "p1", "title": "Parser", "state": "approved", "paused": "", "issues": [
        {"position": 1, "title": "Parse", "state": "blocked", "who": "operator", "why": "which grammar?", "pr": "o/r#7",
         "failed_tries": 1}]}]
    assert "/work/plans/p0" not in [path for path, _ in cabal.calls]  # done before today
    text, err = serve.call_tool(housed, github, "list_work", {})
    assert not err and json.loads(text)["sets"][0]["plans"] == block["plans"]  # the tool shows what the page does


def test_a_cabal_without_plans_is_no_error_but_a_failure_is_and_costs_nothing_else(world):
    housed, github, cabal = world.housed, world.github, world.cabal
    [block] = serve.build(housed, github)["sets"]
    assert block["plans"] == [] and "plans" not in [e["source"] for e in block["errors"]]
    items = block["items"]
    cabal.status["/work/plans"] = 500
    [block] = serve.build(housed, github)["sets"]
    assert [e["source"] for e in block["errors"] if e["source"] == "plans"] == ["plans"] and block["items"] == items


def test_a_missing_pr_is_its_own_error_but_a_github_failure_stops_the_rest(world):
    del world.gh.routes["/repos/o/r/pulls/7"]
    b = serve.build_set(world.housed[0], world.github, NOW)
    assert [e["source"] for e in b["errors"]] == ["github"]
    assert b["items"]["needs_you"][0]["title"] == "eight"  # looked up after the 404
    world.gh.routes["/repos/o/r/pulls/7"] = pr_body(7, "seven")
    world.gh.status["/repos/o/r/pulls/7"] = 500
    b = serve.build_set(world.housed[0], serve.GitHub(api=world.gh.url), NOW)
    assert len(b["errors"]) == 1
    assert b["items"]["needs_you"][0]["github"] is None and b["items"]["needs_you"][0]["title"] == ""


def test_github_is_asked_about_prs_side_by_side(world):
    together = threading.Barrier(4, timeout=5)  # the four PRs: broken unless all are being asked at once

    class Slow(serve.GitHub):
        def pr(self, repo, number):
            together.wait()
            return super().pr(repo, number)

    b = serve.build_set(world.housed[0], Slow(api=world.gh.url), NOW)
    assert b["errors"] == [] and b["items"]["needs_you"][0]["title"] == "eight"


def test_github_answers_are_cached_for_the_ttl(world):
    t = [0.0]
    gh = serve.GitHub(api=world.gh.url, ttl=60, clock=lambda: t[0])
    serve.build_set(world.housed[0], gh, NOW)
    n = len(world.gh.calls)
    serve.build_set(world.housed[0], gh, NOW)
    assert len(world.gh.calls) == n
    t[0] = 61
    serve.build_set(world.housed[0], gh, NOW)
    assert len(world.gh.calls) > n


def pod(app, phase="Running", waiting=None, restarts=0, ready=True, age=timedelta(hours=2)):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"metadata": {"labels": {"app": app}, "creationTimestamp": iso(NOW - age)},
            "status": {"phase": phase, "containerStatuses": [{"ready": ready, "restartCount": restarts, "state": state}]}}


def test_pod_rows_show_the_waiting_reason_restarts_and_age():
    rows = serve.pod_seats(make_set(), [pod("temperance", waiting="CrashLoopBackOff", restarts=7, ready=False),
                                        pod("prudence", restarts=1), pod("cabal")], NOW)
    assert rows == [
        {"seat": "temperance", "status": "CrashLoopBackOff", "ready": False, "restarts": 7, "age_s": 7200},
        {"seat": "prudence", "status": "Running", "ready": True, "restarts": 1, "age_s": 7200},
    ]


def test_in_the_cluster_a_rendered_set_reads_its_pods_and_its_cabal_service(world):
    asked = []

    class FakePods:
        def list(self, ns, selector):
            asked.append((ns, selector))
            return [pod("prudence")]

    h = serve.Housed(make_set(deploy=SimpleNamespace(namespace="fates")), world.state, in_cluster=True, pods=FakePods())
    assert h.cabal().url == "http://cabal.fates.svc.cluster.local:7400"
    assert [s["seat"] for s in h.seats(NOW)] == ["prudence"]
    assert asked == [("fates", "ergon.tenishai/set=wright")]


def test_pods_outside_a_cluster_is_a_source_error(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(serve.SourceError, match="not running in a cluster"):
        serve.Pods().list("fates", "x=y")


# -- the HTTP server ------------------------------------------------------------------------

def start(world, token=None):
    srv = serve.make_server(world.housed, world.github, "127.0.0.1", 0, token)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_parse_listen_strips_the_brackets_of_an_ipv6_host():
    assert serve.parse_listen("[::1]:8090") == ("::1", 8090)


def _ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not _ipv6_loopback(), reason="IPv6 loopback is off here")
def test_serves_on_ipv6_loopback(world):
    srv = serve.make_server(world.housed, world.github, "::1", 0, None)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert srv.address_family == socket.AF_INET6
        assert http(f"http://[::1]:{srv.server_address[1]}/healthz")[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_with_a_token_every_route_but_healthz_needs_it(world):
    srv, base = start(world, token="s3cret-token")
    try:
        assert http(base + "/healthz")[0] == 200
        assert http(base + "/work")[0] == 401
        assert http(base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 401
        assert http(base + "/work", headers={"Authorization": "Bearer wrong"})[0] == 401
        code, body = http(base + "/work?set=wright", headers={"Authorization": "Bearer s3cret-token"})
        assert code == 200 and [s["set"] for s in body["sets"]] == ["wright"]
        code, body = http(base + "/work?set=other", headers={"Authorization": "Bearer s3cret-token"})
        assert code == 200 and body["sets"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_off_loopback_it_refuses_to_start_without_a_token():
    with pytest.raises(ValueError, match="off loopback"):
        serve.check_listen("0.0.0.0", None)
    serve.check_listen("0.0.0.0", "t")
    serve.check_listen("127.0.0.1", None)


def test_without_a_token_a_foreign_browser_origin_is_refused(world):
    srv, base = start(world)
    try:
        assert http(base + "/work", headers={"Origin": "http://evil.example"})[0] == 403
        assert http(base + "/work", headers={"Origin": "http://localhost:3000"})[0] == 200
        assert http(base + "/work")[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_without_a_token_a_rebound_host_is_refused_even_with_no_origin(world):
    # After DNS rebinding the page is same-origin with the server, so its GET carries no Origin.
    srv, base = start(world)
    port = srv.server_address[1]
    try:
        assert http(base + "/work", headers={"Host": f"evil.example:{port}"})[0] == 403
        assert http(base + "/work", headers={"Host": f"localhost:{port}"})[0] == 200
        assert http(base + "/work", headers={"Host": f"[::1]:{port}"})[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_bad_content_length_or_params_gets_an_answer_not_a_dropped_connection(world):
    from http.client import HTTPConnection
    srv, base = start(world)
    try:
        c = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.putrequest("POST", "/mcp")
        c.putheader("Content-Length", "abc")
        c.endheaders()
        assert c.getresponse().status == 400
        c.close()
        code, body = http(base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]})
        assert code == 200 and body["error"]["code"] == -32602
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_initialize_list_and_call(world):
    srv, base = start(world, token="tok")
    auth = {"Authorization": "Bearer tok"}
    try:
        code, body = http(base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                          "params": {"protocolVersion": "2025-03-26"}}, auth)
        assert code == 200 and body["result"]["protocolVersion"] == "2025-03-26"
        assert http(base + "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, auth) == (202, None)
        code, body = http(base + "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, auth)
        assert [t["name"] for t in body["result"]["tools"]] == ["list_work", "get_work", "list_workers",
                                                             "request_review", "cancel", "start_work", "answer",
                                                             "setup_status"]
        code, body = http(base + "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                          "params": {"name": "list_work", "arguments": {}}}, auth)
        res = body["result"]
        assert res["isError"] is False
        work = json.loads(res["content"][0]["text"])["sets"][0]
        assert [i["key"] for i in work["needs_you"]] == ["o/r#8", "o/r#11", "t-ask"]
        assert set(work["needs_you"][0]) == {"key", "title", "state", "who", "waiting_on", "since"}
        code, body = http(base + "/mcp", {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                          "params": {"name": "list_work", "arguments": {"set": 3}}}, auth)
        assert body["result"]["isError"] is True
        assert http(base + "/mcp", headers=auth)[0] == 405
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_tool_list_stays_small():
    # The design's target is 1,500 tokens for the list; at about four characters a token that is
    # 6,000 characters. kobo's 49 tools (18,000 tokens) didn't fit a small local model.
    assert len(json.dumps(serve.TOOLS)) < 6000


def test_get_work_gives_each_reviewers_reply_and_finds_an_ended_task(world):
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#8"})
    assert not err
    item = json.loads(text)
    assert item["group"] == "needs_you" and item["replies"] == {"prudence": "APPROVED: looks right"}
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "t-gone"})
    assert not err and json.loads(text)["reply"] == "done, PR o/r#12"
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#404"})
    assert err and "no work item" in text
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#8", "set": "nope"})
    assert err and "no set 'nope'" in text


def test_list_workers_has_groups_and_seats(world):
    text, err = serve.call_tool(world.housed, world.github, "list_workers", {})
    body = json.loads(text)["sets"][0]
    assert not err and body["groups"]["wright"] == ["wright-a", "wright-b"]
    assert {s["seat"] for s in body["seats"]} == {"prudence", "wright-a"}


def test_pods_never_go_through_the_proxy(tmp_path, monkeypatch):
    # In a rendered set HTTPS_PROXY is the egress proxy, which refuses cluster addresses; the API
    # server's address is an IP that NO_PROXY doesn't name (found live in bento).
    api = Fake({"/api/v1/namespaces/fates/pods": {"items": [{"metadata": {"name": "p"}}]}})
    try:
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            monkeypatch.setenv(var, "http://127.0.0.1:9")  # nothing listens there
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        (tmp_path / "token").write_text("sa-token")
        assert serve.Pods(sa_dir=tmp_path, api=api.url).list("fates", "x=y") == [{"metadata": {"name": "p"}}]
    finally:
        api.close()


KEY = "ghp_" + "LEAKYtoken0123456789abcdefLEAKY01234"


def test_get_work_says_why_a_review_failed_without_the_secret_in_it(world):
    failed = dict(RUNS[-1], reason=f"prudence: clone failed: https://x-access-token:{KEY}@github.com/o/r", steps=[
        step(0, "temperance", "passed", "t-11a", attempts=1, last_error="timed out once"),
        step(1, "prudence", "failed", "t-11b", attempts=3, last_error=f"clone failed with {KEY}")])
    world.cabal.routes.update({
        "/reviews/r-fail": {"run": failed},
        "/admin/conversations/t-11a": {"conversation": {"state": "completed", "result": a2a("0 WRONG")}},
        "/admin/conversations/t-11b": {"conversation": {"state": "failed", "result": None}, "events": []}})
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#11"})
    out = json.loads(text)
    assert not err and KEY not in text
    assert out["reason"].startswith("prudence: clone failed: https://[hidden]@github.com")
    assert out["errors_by_seat"] == {"prudence": "clone failed with [hidden]"}  # not the seat that passed


def test_get_work_names_a_failed_reviewer_without_an_error_but_not_one_that_passed(world):
    failed = dict(RUNS[-1], steps=[step(0, "temperance", "passed", "t-11a"), step(1, "prudence", "failed", "t-11b")])
    gone = {"conversation": {"state": "failed", "result": None}, "events": []}
    world.cabal.routes.update({"/reviews/r-fail": {"run": failed}, "/admin/conversations/t-11a": gone,
                               "/admin/conversations/t-11b": gone})
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#11"})
    assert not err and json.loads(text)["errors_by_seat"] == {"prudence": "cabal recorded no reason"}


def test_get_work_gives_a_reviewers_error_while_the_review_runs(world):
    live = dict(RUNS[-1], state="running", steps=[
        step(0, "temperance", "running", "t-11a", attempts=2, last_error="timed out once")])
    world.cabal.routes.update({
        "/reviews/r-fail": {"run": live},
        "/admin/conversations/t-11a": {"conversation": {"state": "working", "result": None}, "events": []}})
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "o/r#11"})
    out = json.loads(text)
    assert not err and out["errors_by_seat"] == {"temperance": "timed out once"} and "reason" not in out


@pytest.mark.parametrize("body, why", [
    ({"events": [{"event_type": "dispatch_failure", "payload": {"error": "old"}},
                 {"event_type": "dispatch_failure", "payload": {"error": "remote dispatch: connection refused"}},
                 {"event_type": "trace", "payload": {"error": "not this"}}]}, "remote dispatch: connection refused"),
    ({"events": [{"event_type": "dispatch_interrupted", "payload": {}}]}, "interrupted by a restart"),
    ({"result": {"metadata": {"cabal_reason_message": "out of budget"}},
      "events": [{"event_type": "dispatch_failure", "payload": {"error": "403"}}]}, "out of budget"),
    ({"events": []}, "cabal recorded no reason"),
    ({"result": a2a("I couldn't build it")}, None),  # its reply says it
    ({"result": a2a("half done"), "events": [{"event_type": "dispatch_failure", "payload": {"error": "reset"}}]}, "reset"),
    ({"result": dict(a2a("half done"), metadata={"cabal_reason_message": "out of budget"})}, "out of budget"),
    ({"state": "completed", "events": [{"event_type": "dispatch_failure", "payload": {"error": "x"}}]}, None),
])
def test_get_work_says_why_a_task_failed(world, body, why):
    world.cabal.routes["/admin/conversations/t-bad"] = {
        "conversation": {"state": body.get("state", "failed"), "target_agent": "wright-a", "result": body.get("result")},
        "events": body.get("events", [])}
    text, err = serve.call_tool(world.housed, world.github, "get_work", {"key": "t-bad"})
    assert not err and json.loads(text).get("reason") == why
