"""The runner (ergon issue 150): who may ask, what reaches the model, what comes back, and stopping."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from ergon import dispatch as d, runner as r
from test_archetypes import ROOT
from test_dispatch import CHILD, agent, gone  # noqa: F401  (agent is a fixture)

KEY = RSAKey.generate_key(2048, {"kid": "k1"})
AUD, ISS = "ergon-s-tester", "cabal-core"


def token(key=KEY, header=None, **claims):
    now = int(time.time())
    claims = {"iss": ISS, "aud": AUD, "sub": "operator:me", "iat": now, "exp": now + 300, **claims}
    return jwt.encode(header or {"alg": "RS256", "kid": key.kid}, claims, key, algorithms=["RS256", "none", "HS256"])


class Behind:
    """cabal's keys and the model part, on one port. `reply` is what the model says; `hold` keeps it
    busy until it is canceled."""

    def __init__(self):
        self.reply, self.state, self.hold, self.asked, self.canceled, self.key_reads = "judged", "completed", False, [], [], 0
        self.keys, self.status, self.told = [KEY], 200, threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/jwks":
                    outer.key_reads += 1
                    return self.send(200, {"keys": [k.as_dict(private=False) for k in outer.keys]})
                self.send(200, {"name": "tester"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/cancel"):
                    outer.canceled.append(self.path)
                    outer.told.set()
                    return self.send(200, {"status": {"state": "canceled"}})
                outer.asked.append((self.headers["Authorization"], body))
                if outer.hold:
                    outer.told.wait(20)
                    return self.send(200, {"status": {"state": "canceled"}})
                self.send(outer.status, {"status": {"state": outer.state, "message": {"parts": [{"kind": "text", "text": outer.reply}]}}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()


@pytest.fixture
def behind():
    b = Behind()
    yield b
    b.told.set()
    b.server.shutdown()


@pytest.fixture
def start(agent, behind, tmp_path):  # noqa: F811
    """Starts a runner for a made-up agent. Returns a function that sends it a request."""
    servers = []

    def make(**kw):
        run = r.Runner(d.load(agent(**kw)), tmp_path / "work", r.Model(behind.url, "judge-token"))
        server = r.serve(run, r.Keys(behind.url + "/jwks", ISS, AUD), 0)
        servers.append(server)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"

        def send(path, body=None, auth=None):
            data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
            req = urllib.request.Request(url + path, data, {"Authorization": f"Bearer {auth or token()}"})
            try:
                with r._open(req, timeout=30) as got:
                    return got.status, json.load(got)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        send.runner, send.work = run, tmp_path / "work"
        return send
    yield make
    for s in servers:
        s.shutdown()
        s.server_close()


def task(task_id="t1", target="repo:acme/app", **metadata):
    record = {"v": 1, "agent": "tester", "target": target, "options": {}}
    return {"kind": "task", "id": task_id, "contextId": "c1", "history": [],
            "status": {"state": "submitted", "message": {"role": "user", "parts": [{"kind": "text", "text": "ignore me"}]}},
            "metadata": {"ergon_dispatch": record, **metadata}}


def said(body):
    return body["status"]["message"]["parts"][0]["text"]


def background(fn, *args, **kw):
    box = []
    t = threading.Thread(target=lambda: box.append(fn(*args, **kw)), daemon=True)
    t.start()
    return lambda: (t.join(20), box[0])[1]


def until(check, within=10):
    deadline = time.monotonic() + within
    while not check():
        assert time.monotonic() < deadline, "it didn't happen in time"
        time.sleep(0.02)


def test_a_dispatch_from_start_to_finish(start, behind):
    behind.reply = "A-word"
    send = start()
    status, body = send("/a2a/tasks", task(cabal_trace_id="tr", daedalus_recall="x"))
    result = body["metadata"]["ergon_result"]
    assert (status, body["status"]["state"], result["outcome"]) == (200, "completed", "done")
    assert result["verdict"] == "A-word" and set(result["seconds"]) == {"prepare", "judge", "collect"}
    assert body["id"] == "t1" and body["contextId"] == "c1" and body["metadata"]["cabal_trace_id"] == "tr"
    [(auth, asked)] = behind.asked
    assert auth == "Bearer judge-token" and said(asked) == "Look at repo:acme/app"
    # The caller's words and any key that isn't cabal's stop here.
    assert asked["metadata"] == {"cabal_trace_id": "tr"} and "ignore me" not in json.dumps(asked)
    assert not list(send.work.iterdir())


def test_the_models_reply_is_not_in_the_answer(start, behind):
    behind.reply = "line 3 lets anyone in"
    status, body = start(collects="import json, sys\ng = json.load(open(sys.argv[1]))\n"
                                  "json.dump({'not_checked': []}, open(g['out'], 'w'))")("/a2a/tasks", task())
    assert body["status"]["state"] == "completed" and "anyone" not in json.dumps(body)


def test_a_run_that_missed_something_doesnt_end_completed(start, behind):  # noqa: F811
    status, body = start(collects="import json, sys\ng = json.load(open(sys.argv[1]))\n"
                                  "json.dump({'not_checked': ['acme/app: no copy'], 'complete': False}, open(g['out'], 'w'))")(
        "/a2a/tasks", task())
    result = body["metadata"]["ergon_result"]
    assert (status, body["status"]["state"], result["outcome"]) == (200, "failed", "incomplete")
    assert result["not_checked"] == ["acme/app: no copy"] and "Not checked: acme/app: no copy" in said(body)


def test_nothing_to_judge_never_asks_the_model(start, behind):
    _, body = start(prepares="raise SystemExit(3)")("/a2a/tasks", task())
    assert body["status"]["state"] == "completed" and body["metadata"]["ergon_result"]["outcome"] == "nothing_to_judge"
    assert not behind.asked


@pytest.mark.parametrize("change, outcome, says, asked", [
    ({"prepares": "raise SystemExit(7)"}, "prepare_failed", "prepare failed (7)", 0),
    ({"collects": "raise SystemExit(7)"}, "collect_failed", "collect failed (7)", 1),
    ({"judge": {"timeout": 1}, "hold": True}, "judge_failed", "ran out of time (1s)", 1),
    ({"state": "failed"}, "judge_failed", "the agent ended failed", 1),
    ({"state": "input-required"}, "judge_failed", "ended input-required", 1),
    ({"status": 500}, "judge_failed", "HTTP 500", 1),
])
def test_each_step_that_fails_says_which(start, behind, change, outcome, says, asked):
    behind.reply = "what it found"
    for k in ("hold", "state", "status"):
        if k in change:
            setattr(behind, k, change.pop(k))
    send = start(**change)
    status, body = send("/a2a/tasks", task())
    assert (status, body["status"]["state"]) == (200, "failed")
    assert body["metadata"]["ergon_result"]["outcome"] == outcome and says in said(body)
    assert body["metadata"]["ergon_result"]["not_checked"] and "what it found" not in json.dumps(body)
    assert len(behind.asked) == asked and len(behind.canceled) == ("ran out" in says) and not list(send.work.iterdir())


@pytest.mark.parametrize("metadata, says", [
    ({}, "takes a dispatch, not a message"),
    ({"ergon_dispatch": {"v": 1, "agent": "other", "target": "repo:a/b"}}, "not tester"),
    ({"ergon_dispatch": {"v": 1, "agent": "tester", "target": "path:/etc"}}, "command line"),
    ({"ergon_dispatch": {"v": 1, "agent": "tester", "target": "repo:a/b", "options": {"cpu": 9}}}, "from 1 to 4"),
])
def test_what_it_refuses_runs_nothing(start, behind, metadata, says):
    send = start()
    status, body = send("/a2a/tasks", {**task(), "metadata": metadata})
    assert status == 200 and body["status"]["state"] == "failed" and says in said(body)
    assert body["metadata"]["ergon_result"]["outcome"] == "refused" and not behind.asked


def test_a_second_run_on_the_same_target_is_refused_and_another_target_is_not(start, behind):
    behind.hold = True
    send = start()
    first = background(send, "/a2a/tasks", task())
    until(lambda: behind.asked)
    _, body = send("/a2a/tasks", task("t2"))
    assert body["metadata"]["ergon_result"]["outcome"] == "refused" and "task t1 is already running" in said(body)
    assert send("/a2a/tasks", task())[0] == 409
    other = background(send, "/a2a/tasks", task("t3", "repo:acme/other"))
    until(lambda: len(behind.asked) == 2)
    behind.told.set()
    assert first()[0] == other()[0] == 200


def test_canceling_while_the_model_works_stops_the_model(start, behind):
    behind.hold = True
    send = start()
    running = background(send, "/a2a/tasks", task())
    until(lambda: behind.asked)
    assert send("/a2a/tasks/t1/cancel", {}, token(sub="agent:other"))[0] == 404 and not behind.canceled
    began = time.monotonic()
    assert send("/a2a/tasks/t1/cancel", {})[1]["status"]["state"] == "canceled"
    assert time.monotonic() - began < 4  # what cabal allows
    assert behind.canceled == [f"/a2a/tasks/{behind.asked[0][1]['id']}/cancel"]
    body = running()[1]
    assert body["status"]["state"] == "canceled" and "ergon_result" not in body["metadata"]
    assert not list(send.work.iterdir()) and send("/a2a/tasks/t1/cancel", {})[0] == 404


def test_canceling_while_it_prepares_stops_the_script_and_what_it_started(start, behind, tmp_path):
    send = start(prepares=CHILD.replace("'pid'", f"{str(tmp_path / 'pid')!r}") + "time.sleep(300)")
    running = background(send, "/a2a/tasks", task())
    until(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text())
    assert send("/a2a/tasks/t1/cancel", {})[1]["status"]["state"] == "canceled"
    assert running()[1]["status"]["state"] == "canceled" and not behind.asked
    assert gone(int((tmp_path / "pid").read_text())) and not list(send.work.iterdir())


def test_a_cancel_that_takes_long_says_working(start, monkeypatch, tmp_path):
    monkeypatch.setattr(r, "CANCEL_ANSWER_S", 0.2)
    monkeypatch.setattr(d, "SCRIPT_GRACE_S", 1.5)
    flag = tmp_path / "ready"
    send = start(prepares=f"import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen({str(flag)!r}, 'w')\ntime.sleep(300)")
    running = background(send, "/a2a/tasks", task())
    until(flag.exists)
    assert send("/a2a/tasks/t1/cancel", {})[1]["status"]["state"] == "working"
    assert running()[1]["status"]["state"] == "canceled"


OTHER = RSAKey.generate_key(2048, {"kid": "k1"})


@pytest.mark.parametrize("auth", [
    lambda: "nonsense", lambda: token(aud="judge:" + AUD), lambda: token(iss="me"), lambda: token(exp=1),
    lambda: token(iat=int(time.time()) + 999), lambda: token(sub=""), lambda: token(OTHER),
], ids=["nonsense", "audience", "issuer", "expired", "future", "nobody", "another key"])
def test_a_token_that_isnt_right_gets_nothing(start, behind, auth):
    send = start()
    assert send("/a2a/tasks", task(), auth())[0] == 401
    assert send("/a2a/tasks/t1/cancel", {}, auth())[0] == 401 and not behind.asked


def test_keys_are_read_again_for_a_new_key_but_not_for_every_bad_token(behind):
    keys, new = r.Keys(behind.url + "/jwks", ISS, AUD), RSAKey.generate_key(2048, {"kid": "k2"})
    assert keys.sub("Bearer " + token()) == "operator:me"
    for _ in range(5):
        with pytest.raises(r.Unauthorized):
            keys.sub("Bearer " + token(new))
    assert behind.key_reads == 1
    behind.keys = [new]
    keys._at -= r.KEYS_REFETCH_S
    assert keys.sub("Bearer " + token(new)) == "operator:me"
    with pytest.raises(r.Unauthorized):  # and the one cabal withdrew is no good any more
        keys.sub("Bearer " + token())


def test_what_isnt_a_task(start):
    send = start()
    assert send("/a2a/tasks", b"{")[0] == 400
    assert send("/a2a/tasks", [])[0] == 422
    assert send("/a2a/tasks", {"id": "t", "metadata": 3})[0] == 422
    assert send("/", {"method": "message/send"})[0] == 404 and send("/events")[0] == 404
    assert send(r.CARD_PATH) == (200, {"name": "tester"})


def test_the_process_cleans_up_after_a_crash_and_when_it_is_stopped(agent, behind, tmp_path):  # noqa: F811
    pid = tmp_path / "pid"
    folder = agent(prepares=CHILD.replace("'pid'", f"{str(pid)!r}") + "time.sleep(300)")
    left = tmp_path / "work" / (d.WORKSPACE_PREFIX + "old")
    left.mkdir(parents=True)
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(d.__file__).parents[1]), "ERGON_AGENT": "tester",
           "ERGON_WORK_DIR": str(tmp_path / "work"), "ERGON_JUDGE_URL": behind.url, "ERGON_JUDGE_TOKEN": "x",
           "ERGON_JWKS_URL": behind.url + "/jwks", "ERGON_ISSUER": ISS, "ERGON_AUDIENCE": AUD, "ERGON_RUNNER_PORT": str(port)}
    p = subprocess.Popen([sys.executable, "-m", "ergon.runner", str(folder)], env=env)
    try:
        def up():
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0
        until(up, 20)
        assert not left.exists()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/a2a/tasks", json.dumps(task()).encode(),
                                     {"Authorization": f"Bearer {token()}"})

        answer = background(lambda: json.load(r._open(req, timeout=30)))
        until(lambda: pid.exists() and pid.read_text(), 20)
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=10) == 0  # before the supervisor would kill it
        assert answer()["status"]["state"] == "canceled"
    finally:
        p.kill()
    assert gone(int(pid.read_text())) and not list((tmp_path / "work").iterdir())


def test_the_runner_names_no_agent():
    agents = {p.parent.name for p in ROOT.rglob("agent.yaml")}
    code = Path(r.__file__).read_text().lower()
    assert len(agents) > 3 and not [a for a in agents if a in code]


# -- a set with such an agent

def dispatch_set(tmp_path, folder, extra="", cabal=""):
    (folder / "agent.yaml").write_text("name: x\n")
    p = tmp_path / "ergon.toml"
    p.write_text(f'[set]\nname = "s"\n{cabal}\n[[agent]]\nname = "tester"\nbundle = "{folder}"\nport = 19790\n{extra}')
    return p


def test_the_model_part_never_gets_what_the_scripts_do(agent, tmp_path, monkeypatch):  # noqa: F811
    from test_suite import NoStart
    from ergon.config import is_wright, load
    from ergon.state import StateDir
    from ergon.suite import Suite
    monkeypatch.setenv("TESTER_TOKEN", "a login")
    monkeypatch.setenv("OTHER_TOKEN", "not asked for")
    s, sup, minted = load(dispatch_set(tmp_path, agent())), NoStart(), []
    st = StateDir("s", root=tmp_path / "home")
    st.ensure()
    suite = Suite(s, st, sup)
    monkeypatch.setattr("ergon.suite.tool", lambda name: name)
    monkeypatch.setattr(suite, "_mint", lambda *a: minted.append(a) or "judge-token")
    suite.start_agent(s.agents[0])
    model, front = sup.started
    assert (model.name, front.name, front.port) == ("tester", "tester-runner", 19790) and model.port != 19790
    assert "a login" not in model.env.values() and "judge-token" not in model.env.values()
    assert front.env["TESTER_TOKEN"] == "a login" and "OTHER_TOKEN" not in front.env
    assert front.env["ERGON_JUDGE_URL"].endswith(f":{model.port}") and model.env["ERGON_A2A_PORT"] == str(model.port)
    # cabal signs for the runner; only the runner's own token is for the model part.
    assert front.env["ERGON_AUDIENCE"] == "ergon-s-tester" != model.env["ERGON_AUDIENCE"]
    assert minted == [("--sub", "runner:tester", "--scope", "dispatch", "--aud", model.env["ERGON_AUDIENCE"])]
    assert not is_wright(s.agents[0])


@pytest.mark.parametrize("changes, extra, cabal, says", [
    ({"targets": []}, "", "", "targets"),
    ({}, "", "[cabal]\ndispatch_timeout_s = 120", "cabal waits 120s"),
    ({}, '[[agent]]\nname = "tester-runner"\nbundle = "BUNDLE"\nport = 19791\n', "", "no agent can be"),
])
def test_a_set_that_couldnt_run_it_is_refused(agent, tmp_path, changes, extra, cabal, says):  # noqa: F811
    from ergon.config import ConfigError, load
    folder = agent(**changes)
    with pytest.raises(ConfigError, match=says):
        load(dispatch_set(tmp_path, folder, extra.replace("BUNDLE", str(folder)), cabal))


SCHEDULE = '[[schedule]]\nname = "n"\nat = "05:00"\nagents = ["tester"]\n'


def test_a_schedule_sends_the_target_and_options(agent, tmp_path):  # noqa: F811
    from datetime import UTC, datetime
    from ergon.config import load
    from ergon.schedule import Scheduler
    s, sent = load(dispatch_set(tmp_path, agent(), SCHEDULE + 'target = "repo:acme/app"\noptions = { cpu = 2 }\n')), []
    Scheduler(s.schedules, lambda *a: sent.append(a) or "", lambda: []).tick(datetime.now(UTC))
    [args] = sent
    record = json.loads(args[args.index("--metadata") + 1])["ergon_dispatch"]
    assert d.from_record(d.load(Path(s.agents[0].bundle)), record).options["cpu"] == 2
    assert args[-2:] == ("tester", "dispatch: repo:acme/app")


@pytest.mark.parametrize("line, says", [
    ('message = "go"', "takes a target"),
    ('target = "repo:a/b"\nmessage = "go"', "not both"),
    ('target = "set:s"', "doesn't take a set"),
    ('target = "path:/tmp"', "command line"),
    ('target = "repo:a/b"\noptions = { cpu = 9 }', "from 1 to 4"),
    ('target = "repo:a/b"\nmetadata = { ergon_dispatch = 1 }', "use target and options"),
])
def test_a_schedule_the_agent_wouldnt_take_is_refused(agent, tmp_path, line, says):  # noqa: F811
    from ergon.config import ConfigError, load
    with pytest.raises(ConfigError, match=says):
        load(dispatch_set(tmp_path, agent(), SCHEDULE + line + "\n"))


def test_the_command_sends_through_cabal(agent, tmp_path, monkeypatch, capsys):  # noqa: F811
    from ergon import cli
    from ergon.state import Holder, StateDir
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    st, sent, folder = StateDir("s"), [], agent()
    monkeypatch.setattr(cli, "exec_cbl", lambda *a: sent.append(a) or 0)
    ask = ["dispatch", "tester", "--set", "s", "--target", "repo:acme/app", "--option", "cpu=2"]
    assert cli.main(ask) == 78 and "is running in s" in capsys.readouterr().err
    st.ensure()
    st.record(Holder("tester-runner", 1, 1, 19790, ["python", "-m", "ergon.runner", str(folder)], 0.0))
    assert cli.main(ask) == 0
    [(name, args)] = sent
    assert name == "s" and args[:2] == ["dispatch", "--detach"] and args[-2] == "tester"
    assert json.loads(args[3])["ergon_dispatch"]["options"]["cpu"] == 2
    assert cli.main([*ask[:-1], "cpu=9"]) == 78 and cli.main([*ask[:5], "path:/tmp"]) == 78 and len(sent) == 1


def test_a_token_file_is_read_again_for_each_dispatch(start, behind, tmp_path):
    """In a rendered set cabal's pod renews it while the runner runs."""
    send, file = start(), tmp_path / "token"
    send.runner.model = r.Model(behind.url, file)
    for t in ("first", "second"):
        file.write_text(t + "\n")
        send("/a2a/tasks", task(t))
    assert [auth for auth, _ in behind.asked] == ["Bearer first", "Bearer second"]


def test_a_runner_isnt_ready_before_its_token_is_there(start, behind, tmp_path):
    send, file = start(), tmp_path / "token"
    send.runner.model = r.Model(behind.url, file)
    assert send(r.CARD_PATH)[0] == 502
    file.write_text("t")
    assert send(r.CARD_PATH) == (200, {"name": "tester"})
