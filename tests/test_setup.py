"""bento's setup helper (setup.py, setup_serve.py): plans, approval on the page only, and the set it writes."""
from __future__ import annotations

import base64
import http.server
import json
import sys
from pathlib import Path
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from ergon import setup, setup_serve
from ergon.config import load
from ergon.k8s import Render, secret_names

ORIGIN = "https://box.example"  # the public URL's origin, which a form must come from
TOKEN = "ghp_" + "TESTtoken0123456789abcdefTEST012345"


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


class Runner:
    """Records each command; every one succeeds."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], bytes | None, dict | None]] = []

    def __call__(self, argv, stdin, env=None):
        self.calls.append((argv, stdin, env))
        out = f"{argv[4]}\n".encode() if argv[:1] == ["kubectl"] and "get" in argv else b""
        return subprocess.CompletedProcess(argv, 0, out, b"")


def settings(tmp_path, **kw):
    key = tmp_path / "model.key"
    key.write_text("box-model-key\n")
    base = dict(state=tmp_path / "state", public_url="https://box.example/work/setup", image="ergon:v0.3.0",
                api_server="10.43.0.1:443", model_base="http://192.0.2.15:8000/v1", model_id="mimo-9b",
                model_key_file=str(key))
    base.update(kw)
    return setup.Settings(**base)


@pytest.fixture
def helper(tmp_path):
    runner = Runner()
    h = setup.Helper(settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token: {"login": "reviewer-bot"}, background=False,
                     probe=lambda url: "ready")
    h.runner_calls = runner.calls
    return h


def test_a_plan_changes_nothing_in_the_cluster_and_says_what_it_will_do(helper):
    got = helper.propose("install_ergon", ["acme/shop"], 2, by="chat")
    assert got["state"] == setup.WAITING
    assert got["approve_at"] == f"https://box.example/work/setup/plans/{got['plan_id']}"
    assert "acme/shop" in got["this_plan"] and "2 developers" in got["this_plan"]
    assert helper.runner_calls == []
    assert helper.status()["ergon_installed"] is False
    assert helper.status()["open_plan"] == got["plan_id"]


def test_a_new_plan_replaces_the_open_one(helper):
    first = helper.propose("install_ergon")["plan_id"]
    second = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
    assert helper.plan_status(first)["state"] == setup.REPLACED
    with pytest.raises(setup.SetupError, match="can't be approved"):
        helper.approve(first, "a@b", github_token=TOKEN, engine="box")
    assert helper.plan_status(second)["state"] == setup.WAITING


def test_a_plan_expires_after_an_hour(helper):
    pid = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
    helper.store.clock.t += setup.PLAN_TTL_S + 1
    assert helper.plan_status(pid)["state"] == setup.EXPIRED
    with pytest.raises(setup.SetupError):
        helper.approve(pid, "a@b", github_token=TOKEN, engine="box")


@pytest.mark.parametrize("args, why", [
    (("add_developers",), "not installed"),
    (("install_ergon", ["acme/shop"], 9), "at most 4"),
    (("install_ergon", ["not a repo"]), "owner/name"),
    (("delete_everything",), "action must be"),
    (("install_ergon", None, None, "gpt"), "engine must be"),
])
def test_refused_plans(helper, args, why):
    with pytest.raises(setup.SetupError, match=why):
        helper.propose(*args)


def test_plan_status_of_an_unknown_or_malformed_id(helper):
    for pid in ("p00000000", "../setup", 7):
        with pytest.raises(setup.SetupError, match="no such plan"):
            helper.plan_status(pid)


def test_approving_installs_with_namespaced_rights_and_keeps_no_token(helper):
    pid = helper.propose("install_ergon", by="chat")["plan_id"]
    with pytest.raises(setup.SetupError, match="GitHub token"):
        helper.approve(pid, "rich@example", repos="acme/shop", developers="1", engine="box")
    got = helper.approve(pid, "rich@example", repos="acme/shop", developers="1", engine="box", github_token=TOKEN)
    assert got["state"] == setup.DONE, got
    argvs = [c[0] for c in helper.runner_calls]
    secret = [c for c in helper.runner_calls if c[0] == ["kubectl", "apply", "-f", "-"]]
    assert secret and all(TOKEN not in " ".join(a) for a in argvs)  # the token went on stdin only
    doc = json.loads(secret[0][1])
    assert doc["metadata"] == {"name": "ergon-github", "namespace": "ergon"}
    apply = next(c for c in helper.runner_calls if "apply" in c[0] and "--namespaced-only" in c[0])
    assert apply[2] == {"ERGON_HOME": str(setup.ergon_home(helper.s))}
    on_disk = "".join(p.read_text(errors="replace") for p in helper.s.state.rglob("*") if p.is_file())
    assert TOKEN not in on_disk
    st = helper.status()
    assert st["ergon_installed"] and st["repos"] == ["acme/shop"] and st["developers"] == 1


def test_a_plan_with_developers_shows_a_push_key_and_keeps_its_private_half(helper):
    got = helper.propose("install_ergon", ["acme/shop"], 2)
    plan = helper.store.read()["plans"][got["plan_id"]]
    assert plan["push_key"].startswith("ssh-ed25519 ")
    private = setup.set_secrets(helper.s) / setup.DEPLOY_KEY
    assert private.stat().st_mode & 0o077 == 0
    assert "PRIVATE KEY" in private.read_text() and "PRIVATE" not in json.dumps(plan)


@pytest.mark.parametrize("engine", ["box", "claude"])
def test_the_set_file_loads_and_renders(tmp_path, engine):
    s = settings(tmp_path)
    path = tmp_path / "ergon.toml"
    path.write_text(setup.set_text(s, {"repos": ["acme/shop"], "developers": 2, "engine": engine}, "reviewer-bot"))
    loaded = load(path)
    r = Render(loaded, "all")
    names = sorted(a.name for a in r.chosen)
    assert names == ["constance", "developer-1", "developer-2", "prudence", "temperance"]
    assert {a.engine for a in r.chosen if not a.fate} == {"pi" if engine == "box" else "claude-code"}
    assert loaded.serve.declared and loaded.serve.review_repos == ("acme/shop",)
    assert "40-serve.yaml" in r.files()
    # Developers are given work from Chat: start_work needs the meter on and the developers as targets.
    assert loaded.meter and loaded.serve.work_targets == ("group:developers",)
    assert {a.name for a in r.metered_seats()} == set(names)
    assert loaded.serve.oidc_issuer is None  # this box has no sign-in


@pytest.mark.parametrize("engine", ["box", "claude"])
def test_with_no_developers_the_set_file_has_no_meter_or_targets(tmp_path, engine):
    path = tmp_path / "ergon.toml"
    path.write_text(setup.set_text(settings(tmp_path), {"repos": ["acme/shop"], "developers": 0, "engine": engine}, None))
    loaded = load(path)
    assert not loaded.meter and loaded.serve.work_targets == ()


def oidc_settings(tmp_path):
    secret = tmp_path / "client-secret"
    secret.write_text("dex-client-secret\n")
    return settings(tmp_path, oidc_issuer="https://box.example/dex", oidc_client_id="ergon",
                    oidc_internal_url="http://dex.kobo.svc.cluster.local:5556/dex",
                    oidc_audiences="ergon,open-webui", oidc_secret_file=str(secret))


def test_with_a_sign_in_the_set_file_gives_ergon_serve_the_box_sign_in(tmp_path):
    path = tmp_path / "ergon.toml"
    path.write_text(setup.set_text(oidc_settings(tmp_path), {"repos": ["acme/shop"], "developers": 1, "engine": "box"}, None))
    sv = load(path).serve
    assert (sv.oidc_issuer, sv.oidc_client_id, sv.oidc_audiences) == \
        ("https://box.example/dex", "ergon", ("ergon", "open-webui"))
    assert sv.oidc_internal_url == "http://dex.kobo.svc.cluster.local:5556/dex"
    assert sv.public_url == "https://box.example/work" and sv.oidc_secret == setup.SERVE_OIDC
    r = Render(load(path), "all")
    assert "ergon-serve-oidc" in secret_names(load(path), r.chosen)


def test_settings_read_the_sign_in_from_the_page_variables(tmp_path):
    s = setup.settings_from({"ERGON_SETUP_STATE": str(tmp_path), "ERGON_SETUP_PUBLIC_URL": "https://box.example/work/setup",
                             "ERGON_SETUP_OIDC_ISSUER": "https://box.example/dex", "ERGON_SETUP_OIDC_AUDIENCES": "ergon,open-webui",
                             "ERGON_SETUP_OIDC_SECRET_FILE": "/oidc/client-secret"})
    assert (s.oidc_issuer, s.oidc_client_id, s.oidc_audiences, s.work_url) == \
        ("https://box.example/dex", "ergon", "ergon,open-webui", "https://box.example/work")
    with pytest.raises(ValueError, match="ERGON_SETUP_OIDC_SECRET_FILE is needed too"):
        setup.settings_from({"ERGON_SETUP_STATE": str(tmp_path), "ERGON_SETUP_PUBLIC_URL": "https://box.example/work/setup",
                             "ERGON_SETUP_OIDC_ISSUER": "https://box.example/dex"})


class RenderingRunner(Runner):
    """Runs `ergon render` for real (in process) and records the rest; `fail` names a step to fail."""

    LEAK = "ghp_" + "LEAKYtoken0123456789abcdefLEAKY01234"

    def __init__(self, fail: str = "", code: int = 1, existing: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.fail, self.code, self.existing = fail, code, existing

    def __call__(self, argv, stdin, env=None):
        from ergon import k8s
        if argv[:2] == [sys.executable, "-c"] and argv[3:4] == [self.fail]:
            self.calls.append((argv, stdin, env))
            err = f"Error from server: secret {self.LEAK} in a kubectl line; token {TOKEN}".encode()
            return subprocess.CompletedProcess(argv, self.code, b"", err)
        if argv[-4:] == ["get", "secrets", "-o", "name"]:
            self.calls.append((argv, stdin, env))
            return subprocess.CompletedProcess(argv, 0, "".join(f"secret/{n}\n" for n in self.existing).encode(), b"")
        if argv[:2] == [sys.executable, "-c"] and argv[3:4] == ["render"]:
            self.calls.append((argv, stdin, env))
            k8s.write(load(argv[4]), "all", Path(argv[-1]))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return super().__call__(argv, stdin, env)


def rendering_helper(tmp_path, fail="", code=1, existing=()):
    runner = RenderingRunner(fail, code, existing)
    h = setup.Helper(settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    return h, runner


def deleted(runner):
    """(kind, name) of everything sent to kubectl delete since the calls were last cleared."""
    out = set()
    for argv, stdin, _ in runner.calls:
        if argv[:2] == ["kubectl", "delete"]:
            out |= {(d["kind"], d["metadata"]["name"]) for d in map(json.loads, stdin.decode().split("\n---\n"))}
    return out


def test_removing_developers_deletes_theirs_and_a_later_removal_forgets_none(tmp_path):
    h, runner = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    runner.calls.clear()
    assert h.approve(h.propose("remove_developers", None, 1)["plan_id"], "a@b")["state"] == setup.DONE
    gone = deleted(runner)
    assert ("Deployment", "developer-2") in gone and ("Service", "developer-2") in gone
    assert ("Secret", "ergon-ssh-developer-2") in gone
    assert not any(name == "developer-1" or name == "ergon-ssh-developer-1" for _, name in gone)
    assert h.status()["developers"] == 1
    runner.calls.clear()
    h.approve(h.propose("remove_ergon")["plan_id"], "a@b")
    gone = deleted(runner)
    assert ("Deployment", "developer-1") in gone and ("Deployment", "cabal") in gone
    assert ("Deployment", "developer-2") not in gone  # already removed, and not forgotten either


@pytest.mark.parametrize("delete_data", [False, True])
def test_removing_deletes_what_was_made_and_never_the_helpers_own_rights(tmp_path, delete_data):
    h, runner = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    runner.calls.clear()
    pid = h.propose("remove_ergon")["plan_id"]
    assert h.approve(pid, "a@b", delete_data=delete_data)["state"] == setup.DONE
    gone = deleted(runner)
    assert ("Deployment", "cabal") in gone and ("Deployment", "developer-1") in gone
    assert ("Role", "runner-prudence") in gone and ("Deployment", "ergon-serve") in gone
    assert not any(k == "Namespace" for k, _ in gone)
    assert not any(n == "ergon-setup" for _, n in gone)  # bento's binding for the helper stays
    assert ("Secret", "ergon-serve") not in gone  # bento's
    secrets = {n for k, n in gone if k == "Secret"}
    assert (("PersistentVolumeClaim", "ergon-data") in gone) is delete_data
    # Only the Secrets it recorded making, by name, never by prefix.
    # With developers the set is metered, so apply made each seat's meter key too.
    meter = {f"ergon-meter-{n}" for n in ("constance", "temperance", "prudence", "developer-1")}
    assert secrets == ({"ergon-github", "ergon-cabal", "ergon-ssh-developer-1", *meter} if delete_data else set())
    assert h.status()["ergon_installed"] is False


def test_a_failed_install_can_still_be_removed_and_the_model_never_sees_the_raw_output(tmp_path):
    h, runner = rendering_helper(tmp_path, fail="apply")
    pid = h.propose("install_ergon", ["acme/shop"], 1)["plan_id"]
    got = h.approve(pid, "a@b", github_token=TOKEN, engine="claude")
    assert got["state"] == setup.FAILED
    assert "ergon apply failed (exit 1)" in got["steps"][-1]
    assert not any("Error from server" in s for s in got["steps"])  # the model's view: no raw output
    stored = json.dumps(h.store.read())
    assert "Error from server" in stored  # kept for the page and the log...
    assert RenderingRunner.LEAK not in stored and TOKEN not in stored and "[hidden]" in stored  # ...scrubbed
    assert h.status()["ergon_installed"] is True  # the set file and part of the cluster moved on
    runner.fail = ""
    runner.calls.clear()
    assert h.approve(h.propose("remove_ergon")["plan_id"], "a@b")["state"] == setup.DONE
    assert ("Deployment", "cabal") in deleted(runner)


def test_a_failure_before_apply_still_leaves_the_token_removable(tmp_path):
    h, runner = rendering_helper(tmp_path, fail="render")
    got = h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert got["state"] == setup.FAILED and h.status()["ergon_installed"] is False  # nothing reached the cluster
    runner.fail = ""
    runner.calls.clear()
    h.approve(h.propose("remove_ergon")["plan_id"], "a@b", delete_data=True)
    assert ("Secret", "ergon-github") in deleted(runner)


def test_removal_with_nothing_made_is_refused(helper):
    with pytest.raises(setup.SetupError, match="nothing of it is left"):
        helper.propose("remove_ergon")


@pytest.mark.parametrize("bad", ["acme/shop\n", "a/..", "a/.", "-a/b", "a/b/c", "acme/"])
def test_repo_names_must_be_exactly_owner_slash_name(helper, bad):
    with pytest.raises(setup.SetupError, match="owner/name"):
        helper.propose("install_ergon", [bad])


# -- the server ------------------------------------------------------------------------------

@pytest.fixture
def served(helper):
    server = setup_serve.make_server(helper, "127.0.0.1", 0, token="chat-token")
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield helper, base, server
    server.shutdown()
    server.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def call(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def rpc(base, method, params=None, token: str | None = "chat-token"):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
    return call(f"{base}/work/setup/mcp", body, headers)


def test_the_mcp_tools_need_the_token_and_cant_approve(served):
    helper, base, _ = served
    assert rpc(base, "tools/list", token=None)[0] == 401
    status, _, body = rpc(base, "tools/list")
    names = [t["name"] for t in json.loads(body)["result"]["tools"]]
    assert names == ["setup_status", "propose_plan", "plan_status"]
    status, _, body = rpc(base, "tools/call", {"name": "propose_plan", "arguments": {"action": "install_ergon"}})
    got = json.loads(json.loads(body)["result"]["content"][0]["text"])
    assert got["state"] == setup.WAITING and helper.store.read()["plans"][got["plan_id"]]["by"] == "chat"


def test_approving_needs_the_one_time_code_and_this_origin(served):
    helper, base, server = served
    pid = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
    url = f"{base}/work/setup/plans/{pid}/approve"
    form = urllib.parse.urlencode({"engine": "box", "github_token": TOKEN, "code": "wrong"}).encode()
    status, _, body = call(url, form, {"Origin": ORIGIN})
    assert status == 403 and b"one-time code is wrong" in body
    assert call(url, form, {"Origin": "https://evil.example"})[0] == 403
    assert call(url, form, {"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert call(url, form)[0] == 403  # neither header: not a browser on this page
    assert helper.plan_status(pid)["state"] == setup.WAITING


def test_the_code_from_the_log_approves_once(helper, caplog):
    caplog.set_level("WARNING")
    server = setup_serve.make_server(helper, "127.0.0.1", 0, token="chat-token")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        code = caplog.records[-1].args[0]
        pid = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
        form = urllib.parse.urlencode({"engine": "box", "github_token": TOKEN, "code": code}).encode()
        status, headers, _ = call(f"{base}/work/setup/plans/{pid}/approve", form, {"Origin": ORIGIN})
        assert status == 302 and headers["Location"] == f"/work/setup/plans/{pid}"
        assert helper.plan_status(pid)["state"] == setup.DONE
        pid2 = helper.propose("add_developers", None, 1)["plan_id"]
        form = urllib.parse.urlencode({"code": code}).encode()
        assert call(f"{base}/work/setup/plans/{pid2}/approve", form, {"Origin": ORIGIN})[0] == 403
    finally:
        server.shutdown()
        server.server_close()


def test_pages_escape_and_send_a_strict_csp(served):
    helper, base, _ = served
    helper.store.write({"installed": None, "plans": {"pabcdefgh": {
        "id": "pabcdefgh", "action": "install_ergon", "repos": ["<script>x</script>/a"], "developers": 0,
        "engine": None, "state": setup.WAITING, "created": 0, "expires": 9e12, "by": "chat", "steps": []}}})
    status, headers, body = call(f"{base}/work/setup/plans/pabcdefgh")
    assert status == 200 and b"<script>" not in body and b"&lt;script&gt;" in body
    assert "script-src" not in headers["Content-Security-Policy"]
    assert headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert b"github_token" in body and b"name=code" in body


def test_work_redirects_to_setup_and_health_answers(served):
    _, base, _ = served
    status, headers, _ = call(f"{base}/work")
    assert status == 302 and headers["Location"] == "/work/setup"
    assert call(f"{base}/work/setup/healthz")[0] == 200


def test_with_sero_the_token_and_push_key_go_through_its_lane(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("sero-id-token\n")
    sent: list[tuple[str, dict, str]] = []
    methods: list[str] = []
    runner = Runner()
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon", sero_person="rich@example"),
                     setup.Store(tmp_path / "state", Clock()), runner=runner, background=False,
                     github=lambda token: {"login": "reviewer-bot"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: sent.append((url, body, tok)) or methods.append(method) or 200)
    pid = h.propose("install_ergon", ["acme/shop"], 2)["plan_id"]
    assert h.approve(pid, "operator", engine="box", github_token=TOKEN)["state"] == setup.DONE
    routes = [(u.rsplit("/", 1)[1], b["path"], b.get("name")) for u, b, _ in sent]
    assert routes == [("secrets", "apps/ergon/ergon-github", None), ("sync", "apps/ergon/ergon-github", "ergon-github"),
                      ("secrets", "apps/ergon/deploy-key", None),
                      ("sync", "apps/ergon/deploy-key", "ergon-ssh-developer-1"),
                      ("sync", "apps/ergon/deploy-key", "ergon-ssh-developer-2")]
    assert all(b["apply"] is True and b["acting_email"] == "rich@example" and tok == "sero-id-token"
               for _, b, tok in sent)
    assert sent[0][1]["values"] == {"token": TOKEN}
    assert sent[2][1]["values"]["key"].endswith("\n") and "PRIVATE KEY" in sent[2][1]["values"]["key"]
    # Nothing was written to a Secret directly, and the private key left the disk.
    assert not [c for c in runner.calls if c[0] == ["kubectl", "apply", "-f", "-"]]
    assert not (setup.set_secrets(h.s) / setup.DEPLOY_KEY).exists()
    # A later plan for more developers keeps the same key and syncs it into the new Secret only.
    first_key = h.store.read()["plans"][pid]["push_key"]
    sent.clear()
    pid2 = h.propose("add_developers", None, 1)["plan_id"]
    assert h.store.read()["plans"][pid2]["push_key"] == first_key
    assert h.approve(pid2, "operator")["state"] == setup.DONE
    assert [(u.rsplit("/", 1)[1], b.get("name")) for u, b, _ in sent] == [
        ("sync", "ergon-ssh-developer-1"), ("sync", "ergon-ssh-developer-2"), ("sync", "ergon-ssh-developer-3")]
    # Dropping a developer removes its ExternalSecret through sero (its Secret goes with it).
    sent.clear()
    methods.clear()
    assert h.approve(h.propose("remove_developers", None, 1)["plan_id"], "operator")["state"] == setup.DONE
    assert [(m, b["name"]) for m, (_, b, _) in zip(methods, sent) if m == "DELETE"] == [("DELETE", "ergon-ssh-developer-3")]
    assert not [c for c in runner.calls if c[0][:2] == ["kubectl", "delete"] and b"ssh-developer" in (c[1] or b"")]


def test_a_refusal_from_sero_stops_the_plan_without_the_value(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                     background=False, github=lambda token: {"login": "x"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: 403)
    pid = h.propose("install_ergon", ["acme/shop"])["plan_id"]
    got = h.approve(pid, "a@b", engine="box", github_token=TOKEN)
    assert got["state"] == setup.FAILED and any("HTTP 403" in s for s in got["steps"])
    assert TOKEN not in json.dumps(h.store.read())


def test_the_page_says_when_the_room_has_no_model_yet(served):
    helper, base, _ = served
    helper.probe = lambda url: "no model yet"
    assert helper.status()["box_model"] == "no model yet"
    pid = helper.propose("install_ergon")["plan_id"]
    body = call(f"{base}/work/setup/plans/{pid}")[2]
    assert b"no model yet" in body


def test_the_helpers_sign_in_comes_back_under_its_own_path_and_keeps_a_proxy_prefix():
    from ergon.signin import SignIn
    base = dict(issuer="https://dex.box", client_id="ergon", client_secret="s", session_key=b"k" * 32,
                audiences=("ergon",), callback_path="/work/setup/auth/callback", cookie_part="ergon-setup",
                session_aud="ergon-setup")
    assert SignIn(public_url="https://box/work/setup", **base).redirect_uri == "https://box/work/setup/auth/callback"
    assert SignIn(public_url="https://box/p/work/setup", **base).redirect_uri == "https://box/p/work/setup/auth/callback"


def test_every_plan_writes_the_api_server_bento_passes_now_never_the_one_from_install(tmp_path):
    """A box's address can change between starts (Docker gives it a new one); the network rules
    that name the API server must follow ERGON_SETUP_API_SERVER, not what install saw."""
    store = setup.Store(tmp_path / "state", Clock())
    first = setup.Helper(settings(tmp_path, api_server="10.43.0.1:443"), store, runner=Runner(),
                         github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    first.approve(first.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert 'api_server = "10.43.0.1:443"' in first.set_file().read_text()
    later = setup.Helper(settings(tmp_path, api_server="10.43.9.9:6443"), store, runner=Runner(),
                         github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    later.approve(later.propose("change_repos", ["acme/other"])["plan_id"], "a@b")
    text = later.set_file().read_text()
    assert 'api_server = "10.43.9.9:6443"' in text and "10.43.0.1" not in text


@pytest.mark.parametrize("peer, host, ok", [
    ("127.0.0.1", "127.0.0.1:8090", True),
    ("::ffff:127.0.0.1", "localhost:8090", True),
    ("10.0.0.7", "127.0.0.1:8090", False),  # a far caller through a forward, claiming a loopback Host
    ("127.0.0.1", "box.example", False),
])
def test_the_no_token_door_needs_a_loopback_peer_and_host(helper, peer, host, ok):
    import email.message
    server = setup_serve.make_server(helper, "127.0.0.1", 0, token=None)
    try:
        h = object.__new__(server.RequestHandlerClass)
        h.client_address = (peer, 50000)
        h.headers = email.message.Message()
        h.headers["Host"] = host
        sent = []
        h._send = lambda status, *a, **k: sent.append(status)
        assert (h._bearer() == "operator") is ok
        assert sent == ([] if ok else [401])
    finally:
        server.server_close()


def test_scrub_hides_token_and_key_shaped_text_and_known_values():
    raw = ("token ghp_abcdefghij0123456789 and github_pat_11ABCDEFG0123456789_xyz, "
           "Authorization: Bearer abc.def.ghi, -----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\n"
           "-----END OPENSSH PRIVATE KEY----- and the value sekrit-value-99")
    out = setup.scrub(raw, ("sekrit-value-99",))
    for gone in ("ghp_abcdefghij", "github_pat_11", "abc.def.ghi", "b3Blbn", "sekrit-value-99"):
        assert gone not in out
    assert out.count("[hidden]") == 5


def test_a_busy_cabal_changes_nothing_and_the_record_stays(tmp_path):
    h, runner = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    runner.fail, runner.code = "apply", setup.EX_BUSY
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b")
    assert got["state"] == setup.FAILED and "tasks running" in got["steps"][-1]
    assert h.status()["repos"] == ["acme/shop"]  # what the cluster still runs


def test_sero_without_a_persons_email_stops_before_anything_is_sent(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    sent = []
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                     background=False, github=lambda token: {"login": "x"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: sent.append(body) or 200)
    got = h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "operator", engine="box", github_token=TOKEN)
    assert got["state"] == setup.FAILED and "ERGON_SETUP_SERO_PERSON" in got["steps"][-1]
    assert sent == []


def test_every_sero_call_including_an_unsync_names_the_approver(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    calls = []
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                     background=False, github=lambda token: {"login": "x"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: calls.append((method, body["acting_email"])) or 200)
    h.approve(h.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "pat@example", engine="box", github_token=TOKEN)
    h.approve(h.propose("remove_developers", None, 1)["plan_id"], "sam@example")
    assert ("DELETE", "sam@example") in calls
    assert {a for _, a in calls} == {"pat@example", "sam@example"}


def test_a_secret_that_was_already_there_is_never_recorded_or_deleted(tmp_path):
    h, runner = rendering_helper(tmp_path, existing=("ergon-cabal",))
    h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert "ergon-cabal" not in h.store.read()["made"]["secrets"]
    runner.calls.clear()
    h.approve(h.propose("remove_ergon")["plan_id"], "a@b", delete_data=True)
    assert ("Secret", "ergon-cabal") not in deleted(runner) and ("Secret", "ergon-github") in deleted(runner)


def test_the_code_stops_working_after_five_wrong_tries():
    c = setup_serve.Code()
    first = c.value
    for _ in range(setup_serve.Code.MAX_WRONG):
        assert c.take("0000-0000-0000") is False
    assert c.value != first and c.take(first) is False
    assert c.take(c.value) is True


def test_pages_send_a_same_origin_referrer_policy(served):
    _, base, _ = served
    status, headers, _ = call(f"{base}/work/setup")
    assert status == 200 and headers.get("Referrer-Policy") == "same-origin"


def test_without_an_api_server_nothing_is_stored_or_run(tmp_path):
    runner = Runner()
    h = setup.Helper(settings(tmp_path, api_server=""), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    pid = h.propose("install_ergon", ["acme/shop"])["plan_id"]
    with pytest.raises(setup.SetupError, match="API server's address"):
        h.approve(pid, "a@b", github_token=TOKEN, engine="claude")
    # Only the attempt to read it: no token stored, nothing rendered or applied.
    assert [c[0][1:3] for c in runner.calls] == [["get", "endpointslices"]]
    assert h.plan_status(pid)["state"] == setup.WAITING


def test_without_the_setting_the_api_server_is_read_from_the_cluster_for_each_plan(tmp_path):
    class Slices(Runner):
        addr = "10.43.0.1"

        def __call__(self, argv, stdin, env=None):
            if argv[1:3] == ["get", "endpointslices"]:
                self.calls.append((argv, stdin, env))
                body = {"items": [{"addressType": "IPv4", "endpoints": [{"addresses": [self.addr]}],
                                   "ports": [{"port": 6443}]}]}
                return subprocess.CompletedProcess(argv, 0, json.dumps(body).encode(), b"")
            return super().__call__(argv, stdin, env)

    runner = Slices()
    h = setup.Helper(settings(tmp_path, api_server=""), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    assert h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN,
                     engine="claude")["state"] == setup.DONE
    assert 'api_server = "10.43.0.1:6443"' in h.set_file().read_text()
    runner.addr = "10.43.7.7"  # the box got a new address
    h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b")
    assert 'api_server = "10.43.7.7:6443"' in h.set_file().read_text()


def test_delete_data_with_sero_deletes_the_values_in_sero_too(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    calls = []
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                     background=False, github=lambda token: {"login": "x"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: calls.append((method, url.rsplit("/", 1)[1],
                                                                       body.get("path"), body.get("name"))) or 200)
    h.approve(h.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "pat@example", engine="box", github_token=TOKEN)
    calls.clear()
    h.approve(h.propose("remove_ergon")["plan_id"], "pat@example", delete_data=True)
    assert ("DELETE", "secrets", "apps/ergon/ergon-github", None) in calls
    assert ("DELETE", "secrets", "apps/ergon/deploy-key", None) in calls
    assert ("DELETE", "sync", None, "ergon-ssh-developer-1") in calls
    calls.clear()
    h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "pat@example", engine="box", github_token=TOKEN)
    calls.clear()
    h.approve(h.propose("remove_ergon")["plan_id"], "pat@example")  # data kept: nothing deleted in sero
    assert not [c for c in calls if c[0] == "DELETE"]


def _sero_helper(tmp_path, sent):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    return setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                                 sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                        background=False, github=lambda token: {"login": "x"}, probe=lambda url: "ready",
                        http=lambda url, body, tok, method: sent.append((method, url.rsplit("/", 1)[1], body)) or 200)


def _stored_keys(sent):
    return [b["values"]["key"] for m, route, b in sent if route == "secrets" and m != "DELETE"
            and b["path"].endswith("/deploy-key")]


def test_reinstall_after_removing_with_data_makes_a_new_push_key_and_stores_it(tmp_path):
    sent: list = []
    h = _sero_helper(tmp_path, sent)
    first = h.propose("install_ergon", ["acme/shop"], 1)
    assert h.approve(first["plan_id"], "pat@example", engine="box", github_token=TOKEN)["state"] == setup.DONE
    assert h.approve(h.propose("remove_ergon")["plan_id"], "pat@example", delete_data=True)["state"] == setup.DONE
    assert not setup.set_secrets(h.s).exists() and not h.set_file().exists()
    assert not (h.s.state / "rendered").exists()
    sent.clear()
    again = h.propose("install_ergon", ["acme/shop"], 1)
    plans = h.store.read()["plans"]
    assert plans[again["plan_id"]]["push_key"] != plans[first["plan_id"]]["push_key"]  # a new key, whose private half goes to sero
    assert h.approve(again["plan_id"], "pat@example", engine="box", github_token=TOKEN)["state"] == setup.DONE
    assert len(_stored_keys(sent)) == 1


def test_reinstall_after_removing_and_keeping_data_keeps_the_push_key(tmp_path):
    sent: list = []
    h = _sero_helper(tmp_path, sent)
    first = h.propose("install_ergon", ["acme/shop"], 1)
    assert h.approve(first["plan_id"], "pat@example", engine="box", github_token=TOKEN)["state"] == setup.DONE
    assert h.approve(h.propose("remove_ergon")["plan_id"], "pat@example")["state"] == setup.DONE
    sent.clear()
    again = h.propose("install_ergon", ["acme/shop"], 1)
    plans = h.store.read()["plans"]
    assert plans[again["plan_id"]]["push_key"] == plans[first["plan_id"]]["push_key"]  # sero still holds its private half
    assert h.approve(again["plan_id"], "pat@example", engine="box", github_token=TOKEN)["state"] == setup.DONE
    assert ("sync", "ergon-ssh-developer-1") in [(r, b.get("name")) for _, r, b in sent]


def test_no_plan_is_proposed_or_approved_while_another_runs(tmp_path):
    gate, started = threading.Event(), threading.Event()

    class Blocking(Runner):
        def __call__(self, argv, stdin, env=None):
            if argv[3:4] == ["apply"]:
                started.set()
                gate.wait(10)
            return super().__call__(argv, stdin, env)

    h = setup.Helper(settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=Blocking(),
                     github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    h.approve(h.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    waiting = h.propose("add_developers", None, 1)["plan_id"]
    h.background = True
    started.clear()
    h.approve(h.propose("add_developers", None, 2)["plan_id"], "a@b")
    assert started.wait(10)
    try:
        with pytest.raises(setup.SetupError, match="being carried out"):
            h.propose("add_developers", None, 2)
        with pytest.raises(setup.SetupError, match="can't be approved"):
            h.approve(waiting, "a@b")  # replaced by the running one
    finally:
        gate.set()
    for _ in range(100):
        if h.status()["developers"] == 4:
            break
        time.sleep(0.05)
    assert h.status()["developers"] == 4


def test_a_plan_that_no_longer_fits_the_record_stops(helper):
    helper.approve(helper.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    pid = helper.propose("add_developers", None, 2)["plan_id"]  # fits: 2 + 2 = 4
    with helper.store.lock:  # the record moved on since (another way in, or a restart)
        data = helper.store.read()
        data["installed"]["developers"] = 3
        helper.store.write(data)
    got = helper.approve(pid, "a@b")
    assert got["state"] == setup.FAILED and "no longer fits" in got["steps"][-1]
    assert helper.status()["developers"] == 3


def test_a_restart_fails_a_plan_left_running_so_it_blocks_nothing(tmp_path):
    store = setup.Store(tmp_path / "state", Clock())
    h = setup.Helper(settings(tmp_path), store, runner=Runner(), github=lambda token: {"login": "x"},
                     background=False, probe=lambda url: "ready")
    pid = h.propose("install_ergon", ["acme/shop"])["plan_id"]
    with store.lock:
        data = store.read()
        data["plans"][pid]["state"] = setup.RUNNING
        store.write(data)
    again = setup.Helper(settings(tmp_path), store, runner=Runner(), github=lambda token: {"login": "x"},
                         background=False, probe=lambda url: "ready")
    assert again.plan_status(pid)["state"] == setup.FAILED
    again.propose("install_ergon", ["acme/shop"])  # not blocked


def test_with_a_sign_in_a_plan_stores_the_client_secret_for_ergon_serve(tmp_path):
    runner = RenderingRunner()
    h = setup.Helper(oidc_settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    pid = h.propose("install_ergon", ["acme/shop"], 1)["plan_id"]
    assert h.approve(pid, "a@b", github_token=TOKEN, engine="box")["state"] == setup.DONE
    put = [json.loads(stdin) for argv, stdin, _ in runner.calls if argv[:3] == ["kubectl", "apply", "-f"] and stdin
           and b'"ergon-serve-oidc"' in stdin]
    assert [d["data"] for d in put] == [{"client-secret": base64.b64encode(b"dex-client-secret").decode()}]
    assert "dex-client-secret" not in json.dumps(h.store.read())
    text = h.set_file().read_text()
    assert 'oidc_secret = "serve-oidc"' in text and 'public_url = "https://box.example/work"' in text
    # A later plan (another developer) keeps the sign-in, the meter and the targets.
    assert h.approve(h.propose("add_developers", None, 1)["plan_id"], "a@b")["state"] == setup.DONE
    again = load(h.set_file())
    assert again.serve.oidc_issuer == "https://box.example/dex" and again.meter
    assert again.serve.work_targets == ("group:developers",) and len([a for a in again.agents if not a.fate]) == 2
    # Removing with "delete data" deletes the client secret's Secret too.
    runner.calls.clear()
    assert h.approve(h.propose("remove_ergon")["plan_id"], "a@b", delete_data=True)["state"] == setup.DONE
    assert ("Secret", "ergon-serve-oidc") in deleted(runner)


def test_the_home_page_says_how_to_give_the_developers_work(tmp_path):
    h, _ = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "a@b", github_token=TOKEN, engine="box")
    page = setup_serve.home_page(h, "a@b").decode()
    assert "give the developers work" in page and "200,000" in page and "at most 2 tasks" in page
    assert "acme/shop" in page and "href='/work'" in page
    assert "start_work" in setup_serve.INSTRUCTIONS


def test_the_rendered_ergon_serve_reads_a_set_file_with_the_developers(tmp_path):
    # In the cluster, ergon serve loads the ConfigMap's serve.toml, where no host path exists:
    # start_work's targets and list_workers need the developers in it.
    path = tmp_path / "ergon.toml"
    path.write_text(setup.set_text(settings(tmp_path), {"repos": ["acme/shop"], "developers": 2, "engine": "box"}, None))
    r = Render(load(path), "all")
    (cm,) = [d for d in r.files()["10-cabal.yaml"] if d["kind"] == "ConfigMap" and "serve.toml" in d.get("data", {})]
    pod = tmp_path / "pod"
    pod.mkdir()
    (pod / "serve.toml").write_text(cm["data"]["serve.toml"])
    assert "ssh_key" not in cm["data"]["serve.toml"] and "key_file" not in cm["data"]["serve.toml"]
    loaded = load(pod / "serve.toml", bind_all=True)
    assert loaded.serve.work_targets == ("group:developers",)
    assert sorted(a.name for a in loaded.agents if not a.fate) == ["developer-1", "developer-2"]
    # The render Job's copy drops the developers, and work_targets with them, so `ergon fates` loads it.
    (pod / "set.toml").write_text(cm["data"]["set.toml"])
    assert load(pod / "set.toml", bind_all=True).serve.work_targets == ()
    (serve,) = [d for d in r.files()["40-serve.yaml"] if d["kind"] == "Deployment"]
    assert "/config/serve.toml" in serve["spec"]["template"]["spec"]["containers"][0]["command"]


class _Door(http.server.BaseHTTPRequestHandler):
    """bento's model door: the key first, then 503 until the room has a model."""
    has_model = False

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer box-key":
            self.send_response(401)
        else:
            self.send_response(200 if self.has_model else 503)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("key,has_model,want", [("box-key", False, "no model yet"), ("box-key", True, "ready"),
                                               ("wrong", True, "key refused")])
def test_the_box_model_check_sends_the_key_as_bentos_door_wants(tmp_path, key, has_model, want):
    srv = http.server.HTTPServer(("127.0.0.1", 0), type("D", (_Door,), {"has_model": has_model}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        kf = tmp_path / "model-key"
        kf.write_text(key + "\n")
        s = settings(tmp_path, model_base=f"http://127.0.0.1:{srv.server_port}/v1", model_id="box",
                     model_key_file=str(kf))
        assert setup.Helper(s, setup.Store(tmp_path / "state", Clock())).model_state() == want
    finally:
        srv.shutdown()


def test_a_finished_plan_keeps_the_sentence_it_was_approved_with(tmp_path):
    h, _ = rendering_helper(tmp_path)
    first = h.propose("install_ergon", ["acme/shop"], 2)["plan_id"]
    h.approve(first, "a@b", github_token=TOKEN, engine="box")
    add = h.propose("add_developers", None, 1)["plan_id"]
    assert h.approve(add, "a@b")["state"] == setup.DONE
    drop = h.propose("remove_developers", None, 1)["plan_id"]
    assert h.approve(drop, "a@b")["state"] == setup.DONE
    assert h.plan_status(add)["this_plan"].endswith("making 3.")
    assert h.plan_status(drop)["this_plan"] == "Removes 1 developer, leaving 2."
    gone = h.propose("remove_ergon")["plan_id"]
    assert h.approve(gone, "a@b")["state"] == setup.DONE
    assert h.plan_status(gone)["this_plan"].startswith("Removes ergon and its 2 developers.")
    assert "making 3." in setup_serve.plan_page(h, add, None, False).decode()
