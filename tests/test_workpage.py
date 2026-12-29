"""The Work page (issue 48): what a browser gets at /work, and that nothing in it can run."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest

from ergon import serve, workpage

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
EVIL = """</p><script>alert(1)</script><img src=x onerror=alert(1)>"' onmouseover='x'"""
BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def ago(**kw):
    return (NOW - timedelta(**kw)).isoformat()


def pr(key="o/r#7", **over):
    return {"key": key, "kind": "pr", "title": "Add a thing", "state": "in review", "who": "prudence (round 2)",
            "waiting_on": [], "since": ago(minutes=5),
            "github": {"checks": {"passed": 3, "failed": 1, "pending": 0}},
            "review": {"seats": {"temperance": {"state": "passed", "wrong": 0, "risky": 2},
                                 "constance": {"state": "running"},
                                 "prudence": {"state": "passed", "verdict": "CHANGES_REQUESTED"}}}, **over}


def block(needs=(), doing=(), done=(), seats=(), errors=(), name="fates"):
    return {"set": name, "seats": list(seats), "errors": list(errors),
            "items": {"needs_you": list(needs), "in_progress": list(doing), "done_today": list(done)}}


def seat(**over):
    return {"seat": "prudence", "status": "Running", "ready": True, "restarts": 1, "age_s": 7200,
            "working_on": "o/r#7", "since": ago(minutes=4), **over}


def page(*blocks, email=None):
    return workpage.render({"generated_at": NOW.isoformat(), "sets": list(blocks)}, email).decode()


class Tags(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.words: list[str] = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.words.append(data)

    @property
    def text(self):
        return "".join(self.words)


def test_it_says_what_needs_you_in_plain_words():
    got = Tags(page(block(needs=[pr(state="approved", waiting_on=["your merge"])], seats=[seat()]))).text
    assert "Needs you (1)" in got and "Waiting on your merge" in got and "Add a thing" in got
    assert "temperance: 0 wrong, 2 to check · constance: reading now · prudence: changes requested" in got
    assert "Checks: 1 failed, 3 passed" in got
    assert "for 5 minutes" in got and "for 4 minutes" in got and "2 hours" in got
    assert "Nothing is in progress." in got


def test_a_pr_merged_since_its_review_says_merged_and_waits_on_nobody():
    done = pr(state="approved", waiting_on=["your merge"], github={"state": "merged", "checks": {}})
    got = Tags(page(block(done=[done]))).text
    assert "o/r#7 · merged" in got and "Waiting on" not in got and "approved" not in got


def test_a_question_is_shown_with_its_text():
    ask = {"key": "0123456789abcdef", "kind": "task", "title": "", "state": "question", "who": "wright-a",
           "waiting_on": ["your answer"], "since": ago(hours=1), "question": "Which branch?\nmain or dev",
           "github": None, "review": None}
    got = Tags(page(block(needs=[ask])))
    assert "A question for you" in got.text and "Which branch?\nmain or dev" in got.text
    assert "task 01234567" in got.text and "Waiting on your answer" in got.text


def an_issue(n, state, who=None, why="", **over):
    return {"position": n, "title": f"Issue {n}", "state": state, "who": who, "why": why, "pr": None, "failed_tries": 0, **over}


def test_a_plan_shows_what_needs_you_first_and_who_acts_next():
    plan = {"id": "p1", "title": "Parser", "state": "approved", "paused": None, "issues": [
        an_issue(1, "done"), an_issue(2, "claimed", "wright-a", "working on it in task t"),
        an_issue(3, "in_review", "review", "decide", pr="o/r#7"), an_issue(4, "open", "nobody", "waits for issue 2"),
        an_issue(5, "blocked", "operator", "which grammar?", failed_tries=3), an_issue(6, "open", "lead", "start it")]}
    got = Tags(page({**block(), "plans": [plan]}))
    order = [int(w[-1]) for w in got.words if w.startswith("Issue ")]
    assert order == [5, 3, 2, 6, 4, 1]
    for said in ("1 of 6 issues finished", "Waiting on you: which grammar? · 3 failed so far", "wright-a is working on it",
                 "Not started: waits for issue 2", "a review, or your merge · o/r#7", "Next for the lead agent: start it"):
        assert said in got.text, said
    assert ("a", "https://github.com/o/r/pull/7") in [(t, a.get("href")) for t, a in got.tags]


def test_plans_that_wait_on_you_come_before_the_others():
    def plan(title, state="approved", paused=None, *issues):
        return {"id": title, "title": title, "state": state, "paused": paused, "issues": list(issues)}
    got = Tags(page({**block(), "plans": [plan("P-done", "done"), plan("P-going"), plan("P-new", "proposed", None, an_issue(1, "open")),
                                          plan("P-paused", paused="over budget")]}))
    assert [w for w in got.words if w.startswith("P-")] == ["P-new", "P-paused", "P-going", "P-done"]
    assert "Waiting on your approval" in got.text and "waiting on you: over budget" in got.text


def test_the_page_does_not_say_nothing_needs_you_above_a_plan_that_does():
    def text(state, *issues):
        plan = {"id": "p1", "title": "T", "state": state, "paused": "", "issues": list(issues)}
        return page({**block(), "items": {}, "plans": [plan]})

    going = an_issue(1, "claimed")
    assert "Nothing apart from the plans above." in text("proposed", an_issue(1, "open"))
    assert "Nothing needs you right now." in text("approved", going) and "apart from" not in text("done", going)


def test_a_set_without_plans_has_no_section_for_them():
    assert "Plans" not in Tags(page(block())).text


def test_nothing_a_plan_says_can_run():
    plan = {"id": EVIL, "title": EVIL, "state": "approved", "paused": EVIL,
            "issues": [an_issue(EVIL, s, EVIL, EVIL, title=EVIL, pr=EVIL, failed_tries=EVIL)
                       for s in ("blocked", "claimed", "open", "in_review", "done")]}
    text = page({**block(), "plans": [plan]})
    assert not {"script", "img"} & {t for t, _ in Tags(text).tags} and "onmouseover='x'" not in text


def test_every_value_from_outside_is_escaped():
    hostile = pr(key=EVIL, title=EVIL, state=EVIL, who=EVIL, waiting_on=[EVIL], since=EVIL, question=EVIL,
                 github={"checks": {"passed": EVIL}, "url": "javascript:alert(1)"},
                 review={"seats": {EVIL: {"state": EVIL}, "b": {"state": "passed", "verdict": EVIL},
                                   "c": {"state": "passed", "wrong": EVIL}}})
    got = page(block(needs=[hostile], doing=[pr(key="o/r#7" + EVIL)], done=[hostile], name=EVIL,
                     seats=[seat(seat=EVIL, status=EVIL, restarts=EVIL, working_on=EVIL, since=EVIL)],
                     errors=[{"source": EVIL, "detail": EVIL}]), email=EVIL)
    plain = page(block(needs=[pr()], doing=[pr()], seats=[seat()], errors=[{"source": "x", "detail": "y"}]), email="a")
    assert {t for t, _ in Tags(got).tags} <= {t for t, _ in Tags(plain).tags} | {"blockquote"}
    assert "javascript:" not in got
    for tag, attrs in Tags(got).tags:
        assert not [a for a in attrs if a.startswith("on") or a == "src"], (tag, attrs)
        assert tag != "a" or attrs["href"] == workpage.LOGOUT, attrs


@pytest.mark.parametrize("key", ["o/r#7", "my-org/a.b_c#123"])
def test_a_pr_links_to_github(key):
    repo, n = key.split("#")
    links = [a["href"] for t, a in Tags(page(block(doing=[pr(key=key)]))).tags if t == "a"]
    assert links == [f"https://github.com/{repo}/pull/{n}"]


@pytest.mark.parametrize("key", ["o/r#7/../../x", "o/r#x", "//evil.example#1", "o/r/x#1", "o/r#7\n", "o/r?a#1", "o/..#1", "o/.#1"])
def test_a_key_that_isnt_a_pr_is_never_a_link(key):
    assert not [t for t, _ in Tags(page(block(doing=[pr(key=key)]))).tags if t == "a"]


def test_characters_that_reorder_or_hide_text_are_dropped():
    got = page(block(doing=[pr(title="safe\u202eevil\x00\x1b[0m\u2066x")]))
    assert "safeevil[0mx" in got


@pytest.mark.parametrize("code", [
    0xAD, 0x61C, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202E, 0x2060, 0x2064, 0x2066, 0x2069, 0xFEFF,
    0xE0000, 0xE0041, 0xE007F])
def test_an_invisible_character_never_reaches_the_page(code):
    got = page(block(doing=[pr(title=f"appro{chr(code)}ved")]))
    assert "approved" in got and chr(code) not in got


@pytest.mark.parametrize(("accept", "wanted"), [
    (BROWSER["Accept"], True), ("Text/HTML", True), ("text/html, application/json", True),
    ("application/json, text/html;q=0.1", False), ("text/html;q=0", False), ("text/html; q=0.5, */*", False),
    ("text/html;q=nonsense", False), ("*/*", False), ("", False), (None, False)])
def test_the_page_is_for_whoever_prefers_html(accept, wanted):
    assert workpage.wants_page(accept) is wanted


@pytest.mark.parametrize(("age", "said"), [(None, "Starting"), (119, "Starting"), (120, "Not answering")])
def test_an_agent_that_never_comes_up_stops_reading_as_starting(age, said):
    got = page(block(seats=[seat(ready=False, age_s=age)]))
    assert f">{said}</td>" in got and ('class="bad"' in got) is (said == "Not answering")


def test_a_failed_source_is_named_and_its_empty_lists_arent_called_empty():
    got = Tags(page(block(errors=[{"source": "cabal", "detail": "unreachable"},
                                  {"source": "seats", "detail": "403"}]))).text
    assert "Couldn't read the list of work" in got and "unreachable" in got
    assert got.count("Not known right now.") == 4
    assert "Nothing needs you" not in got and "No agents are running" not in got


@pytest.mark.parametrize(("status", "ready", "said"), [
    ("Running", True, "Running"), ("Pending", False, "Starting"), ("Gone", False, "Stopped"),
    ("CrashLoopBackOff", False, "Keeps crashing"), ("Evicted", False, "Evicted")])
def test_an_agents_status_is_in_plain_words(status, ready, said):
    row = re.search(r"<tbody>(.*)</tbody>", page(block(seats=[seat(status=status, ready=ready)])))[1]
    assert Tags(row).text.startswith("prudence" + said)


def test_no_script_and_a_policy_that_allows_only_the_pages_own_style():
    got = page(block(doing=[pr()], seats=[seat()]))
    tags = Tags(got).tags
    assert not [t for t, _ in tags if t in ("script", "iframe", "object", "form", "link", "img")]
    assert not [a for _, a in tags if "style" in a]  # a style attribute would be refused by the policy
    policy = dict(workpage.HEADERS)["Content-Security-Policy"]
    style = re.search(r"<style>(.*?)</style>", got, re.S)[1]
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert policy.startswith("default-src 'none';") and f"style-src 'sha256-{digest}'" in policy
    assert "unsafe" not in policy and "script-src" not in policy
    for rule in ("base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"):
        assert rule in policy


# -- through the server ---------------------------------------------------------------------

def get(url, headers=None, method="GET"):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}, method=method), timeout=10) as r:
            return r.status, r.read().decode(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


@pytest.fixture
def served(monkeypatch):
    monkeypatch.setattr(serve, "build", lambda housed, github, only=None: {
        "generated_at": NOW.isoformat(), "sets": [block(name=only or "all")]})
    running = []

    def go(token=None):
        srv = serve.make_server([], None, "127.0.0.1", 0, token)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        running.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    yield go
    for srv in running:
        srv.shutdown()
        srv.server_close()


def test_a_browser_gets_the_page_and_a_program_gets_the_json(served):
    base = served()
    code, body, headers = get(base + "/work?set=fates", BROWSER)
    assert code == 200 and "<h2>fates</h2>" in body
    for k, v in workpage.HEADERS:
        assert headers[k] == v
    for accept in ({}, {"Accept": "*/*"}, {"Accept": "application/json"}):
        code, body, headers = get(base + "/work", accept)
        assert code == 200 and headers["Content-Type"] == "application/json"
        assert json.loads(body)["sets"][0]["set"] == "all"
        for k, v in workpage.OTHER_HEADERS:
            assert headers.get_all(k) == [v]
    code, body, headers = get(base + "/work/api", BROWSER)  # the JSON door stays JSON
    assert code == 200 and headers["Content-Type"] == "application/json" and json.loads(body)["sets"]


def test_a_browser_at_a_token_only_server_is_told_why_and_shown_nothing(served):
    base = served(token="s3cret-token")
    code, body, headers = get(base + "/work", BROWSER)
    assert code == 401 and "needs a sign-in" in body and "<h2>" not in body
    assert headers["Content-Security-Policy"] and 'http-equiv="refresh"' not in body
    assert headers["WWW-Authenticate"] == "Bearer"
    code, body, _ = get(base + "/work", {**BROWSER, "Authorization": "Bearer wrong"})
    assert code == 401 and "<h2>" not in body
    code, body, _ = get(base + "/work", {**BROWSER, "Authorization": "Bearer s3cret-token"})
    assert code == 200 and "<h2>all</h2>" in body and "Signed in as" not in body


def test_loopback_without_a_token_still_refuses_another_host(served):
    code, body, _ = get(served() + "/work", {**BROWSER, "Host": "evil.example"})
    assert code == 403 and "<h2>" not in body


@pytest.mark.parametrize(("method", "path", "code"), [
    ("GET", "/healthz", 200), ("GET", "/nope", 404), ("GET", "/mcp", 405), ("DELETE", "/mcp", 405),
    ("PUT", "/work", 501), ("HEAD", "/work", 501)])
def test_every_other_answer_is_json_under_a_policy_that_allows_nothing(served, method, path, code):
    got, _, headers = get(served() + path, BROWSER, method)
    assert got == code and headers["Content-Type"] == "application/json"
    for k, v in workpage.OTHER_HEADERS:
        assert headers.get_all(k) == [v]


def test_someone_signed_in_sees_who_they_are_and_a_way_out(monkeypatch):
    monkeypatch.setattr(serve, "build", lambda housed, github, only=None: {
        "generated_at": NOW.isoformat(), "sets": [block()]})
    signin = SimpleNamespace(session_email=lambda cookie: "ana@example.com" if cookie == "ok" else None)
    srv = serve.make_server([], None, "127.0.0.1", 0, "s3cret-token", signin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, body, _ = get(f"http://127.0.0.1:{srv.server_address[1]}/work", {**BROWSER, "Cookie": "ok"})
        assert code == 200 and "Signed in as ana@example.com" in body and f'href="{workpage.LOGOUT}"' in body
    finally:
        srv.shutdown()
        srv.server_close()
