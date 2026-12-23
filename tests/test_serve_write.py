"""ergon serve's write tools, request_review and cancel (issue 50), against a fake cabal that keeps
its runs and a fake GitHub. Each limit has a test that fails when the limit is removed."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from ergon import serve
from ergon.config import ConfigError, ServeConfig, _serve_table
from ergon.state import StateDir

SHA = "c" * 40


class FakeCabal:
    """Runs and running tasks in memory. POST /reviews returns the existing run for a head it has
    seen, as cabal does."""

    def __init__(self):
        self.runs: list[dict] = []
        self.running: list[dict] = []
        self.posts: list[tuple[str, dict]] = []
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
                url = urlsplit(self.path)
                q = parse_qs(url.query)
                if url.path == "/reviews":
                    st = q.get("state", [None])[0]
                    return self._send(200, {"runs": [r for r in fake.runs if st in (None, r["state"])]})
                if url.path == "/admin/tasks/running":
                    return self._send(200, {"tasks": fake.running})
                return self._send(404, {"detail": "no"})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                path = urlsplit(self.path).path
                fake.posts.append((path, body))
                if path == "/reviews":
                    for r in fake.runs:
                        if (r["repo"], r["pr"], r["sha"]) == (body["repo"], body["pr"], body["sha"]):
                            return self._send(200, {"created": False, "run": r})
                    r = {"id": f"run-{len(fake.runs) + 1}", "repo": body["repo"], "pr": body["pr"],
                         "sha": body["sha"], "state": "queued", "steps": [{"seat": "temperance"}, {"seat": "prudence"}]}
                    fake.runs.append(r)
                    return self._send(200, {"created": True, "run": r})
                if path.startswith("/reviews/") and path.endswith("/cancel"):
                    rid = path.split("/")[2]
                    r = next(x for x in fake.runs if x["id"] == rid)
                    r["state"] = "canceled"
                    return self._send(200, {"run": r, "aborted": 1})
                if path.startswith("/admin/tasks/") and path.endswith("/abort"):
                    return self._send(200, {"task_id": path.split("/")[3], "signalled": 2})
                return self._send(404, {"detail": "no"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeGitHub:
    def __init__(self, states=None):
        self.states = states or {}

    def head(self, repo, number):
        state = self.states.get(f"{repo}#{number}", "open")
        return state, f"{number:040d}" if state == "open" else SHA


def make_housed(tmp_path, cabal_url, name="fates", serve_cfg=None):
    st = StateDir(name, root=tmp_path)
    st.ensure()
    (st.cabal_home / "identity.toml").write_text(f"port = {cabal_url.rsplit(':', 1)[1]}\n")
    (st.cabal_home / "token").write_text("op-token")
    s = SimpleNamespace(name=name, agents=tuple(SimpleNamespace(name=a) for a in ("temperance", "prudence", "wright-a")),
                        deploy=None, cabal_port=7400,
                        serve=serve_cfg or ServeConfig(review_repos=("o/r",), max_open_reviews=2, max_reviews_per_day=3))
    return serve.Housed(s, st)


@pytest.fixture
def w(tmp_path):
    cabal = FakeCabal()
    h = make_housed(tmp_path, cabal.url)
    yield SimpleNamespace(cabal=cabal, housed=[h], h=h, gh=FakeGitHub(), tmp=tmp_path)
    cabal.close()


def call(w, name, **args):
    text, err = serve.call_tool(w.housed, w.gh, name, args)
    return (text if err else json.loads(text)), err


def test_request_review_queues_the_prs_current_head_and_records_it(w):
    out, err = call(w, "request_review", pr="o/r#5")
    assert not err, out
    assert out["run_id"] == "run-1" and out["seats"] == ["temperance", "prudence"]
    assert w.cabal.posts == [("/reviews", {"repo": "o/r", "pr": 5, "sha": f"{5:040d}"})]
    assert [r["run_id"] for r in serve._started(w.h)] == ["run-1"]
    assert serve._started(w.h)[0]["by"] == "operator"


def test_a_review_records_who_asked_in_its_row_and_the_log(w, caplog):
    caplog.set_level("INFO", logger="ergon.serve")
    text, err = serve.call_tool(w.housed, w.gh, "request_review", {"pr": "o/r#5"}, by="admin@example.com")
    assert not err, text
    assert serve._started(w.h)[-1]["by"] == "admin@example.com"
    assert any("by admin@example.com" in r.getMessage() for r in caplog.records)


def test_a_repo_outside_review_repos_is_refused(w):
    out, err = call(w, "request_review", pr="other/repo#1")
    assert err and "review_repos" in out
    assert w.cabal.posts == []


def test_an_empty_review_repos_allows_none(tmp_path):
    cabal = FakeCabal()
    try:
        h = make_housed(tmp_path, cabal.url, serve_cfg=ServeConfig())
        _, err = serve.call_tool([h], FakeGitHub(), "request_review", {"pr": "o/r#1"})
        assert err and cabal.posts == []
    finally:
        cabal.close()


def test_the_open_cap_counts_this_servers_open_runs(w):
    call(w, "request_review", pr="o/r#1")
    call(w, "request_review", pr="o/r#2")
    # A run cabal has that this server didn't start doesn't count.
    w.cabal.runs.append({"id": "by-label", "repo": "o/r", "pr": 9, "sha": SHA, "state": "running", "steps": []})
    out, err = call(w, "request_review", pr="o/r#3")
    assert err and "max_open_reviews" in out
    assert len([p for p in w.cabal.posts if p[0] == "/reviews"]) == 2
    w.cabal.runs[0]["state"] = "approved"  # one ended: room again
    out, err = call(w, "request_review", pr="o/r#3")
    assert not err, out


def test_the_daily_cap_counts_todays_starts_even_once_they_end(w):
    for n in (1, 2, 3):
        call(w, "request_review", pr=f"o/r#{n}")
        w.cabal.runs[-1]["state"] = "approved"
    out, err = call(w, "request_review", pr="o/r#4")
    assert err and "max_reviews_per_day" in out
    assert len(w.cabal.posts) == 3


def test_a_head_already_reviewed_returns_its_run_and_spends_no_cap(w):
    w.h.set.serve = ServeConfig(review_repos=("o/r",), max_open_reviews=1, max_reviews_per_day=10)
    call(w, "request_review", pr="o/r#1")
    # The open cap is full, but a repeat of the same head is answered with its run, not refused.
    out, err = call(w, "request_review", pr="o/r#1")
    assert not err and out["run_id"] == "run-1" and "already" in out["note"]
    assert len(serve._started(w.h)) == 1
    assert len(w.cabal.posts) == 1


def test_a_failed_runs_head_that_cabal_doesnt_start_again_is_not_counted(w):
    # A failed run goes through the caps to POST /reviews; if cabal answers created: false,
    # nothing was started, so nothing is recorded (issue 63).
    w.cabal.runs.append({"id": "run-old", "repo": "o/r", "pr": 5, "sha": f"{5:040d}", "state": "failed", "steps": []})
    out, err = call(w, "request_review", pr="o/r#5")
    assert not err and out["run_id"] == "run-old" and "already" in out["note"]
    assert w.cabal.posts == [("/reviews", {"repo": "o/r", "pr": 5, "sha": f"{5:040d}"})]
    assert serve._started(w.h) == []


def test_cancel_without_a_set_skips_a_set_it_cant_read(w):
    never_up = make_housed(w.tmp / "other", w.cabal.url, name="other")
    (never_up.state.cabal_home / "token").unlink()  # its cabal can't be asked
    w.housed.insert(0, never_up)
    call(w, "request_review", pr="o/r#1", set="fates")
    out, err = call(w, "cancel", key="o/r#1")
    assert not err and out["set"] == "fates" and out["run_id"] == "run-1"
    w.cabal.running = [{"task_id": "t-1", "target_agent": "wright-a", "caller_agent": "operator"}]
    out, err = call(w, "cancel", key="t-1")
    assert not err and out["set"] == "fates"
    out, err = call(w, "cancel", key="t-1", set="other")  # named, it's an error
    assert err and "token" in out


def test_a_closed_pr_is_refused(w):
    w.gh.states["o/r#7"] = "merged"
    out, err = call(w, "request_review", pr="o/r#7")
    assert err and "merged" in out and w.cabal.posts == []


def test_two_requests_at_once_cant_both_take_the_last_place(w, monkeypatch):
    w.h.set.serve = ServeConfig(review_repos=("o/r",), max_open_reviews=1, max_reviews_per_day=10)
    barrier = threading.Barrier(2)
    real = serve._started

    def slow(h):
        rows = real(h)
        try:
            barrier.wait(timeout=0.5)  # both threads read the log before either writes, unless locked
        except threading.BrokenBarrierError:
            pass
        return rows

    monkeypatch.setattr(serve, "_started", slow)
    results = []
    threads = [threading.Thread(target=lambda n=n: results.append(call(w, "request_review", pr=f"o/r#{n}")))
               for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(err for _, err in results) == [False, True]


def test_cancel_stops_a_prs_open_review(w):
    call(w, "request_review", pr="o/r#2")  # another PR's open run, listed first, is left alone
    call(w, "request_review", pr="o/r#1")
    out, err = call(w, "cancel", key="o/r#1")
    assert not err and out["run_id"] == "run-2" and out["state"] == "canceled"
    assert w.cabal.posts[-1] == ("/reviews/run-2/cancel", {"reason": serve.CANCEL_REASON})
    assert w.cabal.runs[0]["state"] == "queued"
    out, err = call(w, "cancel", key="o/r#1")
    assert err and "no open review" in out


def test_cancel_aborts_a_task_of_one_of_the_sets_agents(w):
    w.cabal.running = [{"task_id": "t-1", "target_agent": "wright-a", "caller_agent": "operator"}]
    out, err = call(w, "cancel", key="t-1")
    assert not err and out["signalled"] == 2
    assert w.cabal.posts == [("/admin/tasks/t-1/abort", {})]


def test_cancel_refuses_another_agents_task_and_a_review_seats_task(w):
    w.cabal.running = [{"task_id": "t-x", "target_agent": "kobo-helper", "caller_agent": "operator"},
                       {"task_id": "t-r", "target_agent": "prudence", "caller_agent": serve.REVIEW_CALLER}]
    out, err = call(w, "cancel", key="t-x")
    assert err and "isn't one of" in out
    out, err = call(w, "cancel", key="t-r")
    assert err and "PR key" in out
    out, err = call(w, "cancel", key="t-none")
    assert err and "no running task" in out
    assert w.cabal.posts == []


def test_the_serve_table_is_checked():
    assert _serve_table({}) == ServeConfig()
    got = _serve_table({"serve": {"review_repos": ["o/r", "o/r"], "max_open_reviews": 1}})
    assert got.review_repos == ("o/r",) and got.max_open_reviews == 1 and got.max_reviews_per_day == 10
    for bad in ({"review_repos": "o/r"}, {"review_repos": ["nope"]}, {"max_open_reviews": -1},
                {"max_reviews_per_day": True}, {"listen": "x"}):
        with pytest.raises(ConfigError):
            _serve_table({"serve": bad})
