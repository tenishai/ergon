"""bento's setup helper (setup.py, setup_serve.py): plans, approval on the page only, and the set it writes."""
from __future__ import annotations

import base64
import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import yaml

from ergon import fates, setup, setup_serve
from ergon.config import load
from ergon.k8s import Render, secret_names
from ergon.state import StateDir

ORIGIN = "https://box.example"  # the public URL's origin, which a form must come from
TOKEN = "ghp_" + "TESTtoken0123456789abcdefTEST012345"


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


class Runner:
    """Records each command; every one succeeds. It keeps what a Secret stored through it holds
    (`values`), the generations ConfigMap (`gens`), and whether cabal runs (`running`)."""

    def __init__(self, running: bool = False, values: dict | None = None) -> None:
        self.calls: list[tuple[list[str], bytes | None, dict | None]] = []
        self.running, self.values, self.gens = running, dict(values or {}), {}
        self.awaiting: dict[str, str] = {}  # the ConfigMap's "<secret>.awaiting" entries
        self.versions: dict[str, int] = {}  # each Secret's resourceVersion
        self.cm_version = 1
        self.not_ready: set[str] = set()  # Deployments whose rollout doesn't finish
        self.register = "Complete"  # how the register Job ended
        self.pods: list[dict] = []
        self.image: str | None = "ghcr.io/tenishai/ergon:v0.3.0"  # what ergon-serve runs; None: can't be read

    def __call__(self, argv, stdin, env=None, timeout=None):
        self.calls.append((argv, stdin, env))
        if argv[:1] == ["kubectl"] and "get" in argv:
            obj = argv[argv.index("get") + 1]
            if any(x.startswith("go-template={{if .data}}{{index .data") for x in argv):
                v = self.values.get(obj.removeprefix("secret/"))
                out = base64.b64encode(v) if v is not None else b""
            elif obj.startswith("configmap/"):
                data = {**{k: str(v) for k, v in self.gens.items()}, **self.awaiting}
                out = json.dumps({"metadata": {"resourceVersion": str(self.cm_version)}, "data": data}).encode() \
                    if data else b""
            elif "jsonpath={.metadata.resourceVersion}" in argv:
                out = str(self.versions.get(obj.removeprefix("secret/"), 1)).encode()
            elif obj.startswith("job/"):
                out = self.register.encode()
            elif obj == "pods":
                out = json.dumps({"items": self.pods}).encode()
            elif obj == "deploy/ergon-serve" and "--ignore-not-found" in argv:
                assert not any(x.startswith("--request-timeout") for x in argv)  # in a pod, kubectl then has no login
                assert timeout == setup.STATUS_S  # Chat waits for the answer
                if self.image is None:
                    return subprocess.CompletedProcess(argv, 1, b"", b"Unable to connect to the server")
                out = self.image.encode()
            elif obj == "deploy/cabal":
                out = b"deployment.apps/cabal\n" if self.running else b""
            elif obj.startswith("secret/") and argv[-2:] == ["-o", "name"]:
                out = f"{obj}\n".encode() if obj.removeprefix("secret/") in self.values else b""
            else:
                out = f"{argv[4]}\n".encode()
            return subprocess.CompletedProcess(argv, 0, out, b"")
        if "rollout" in argv and argv[-2].removeprefix("deploy/") in self.not_ready:
            return subprocess.CompletedProcess(argv, 1, b"", b"error: timed out waiting for the condition")
        if argv[:2] == ["kubectl", "create"] or argv[:2] == ["kubectl", "replace"]:
            doc = json.loads(stdin)
            self.cm_version += 1
            self.gens = {k: int(v) for k, v in doc["data"].items() if not k.endswith(".awaiting")}
            self.awaiting = {k: v for k, v in doc["data"].items() if k.endswith(".awaiting")}
        if argv[:3] == ["kubectl", "apply", "-f"] and stdin and stdin.startswith(b"{"):
            doc = json.loads(stdin)
            if doc["kind"] == "Secret":
                name = doc["metadata"]["name"]
                self.values[name] = base64.b64decode(next(iter(doc["data"].values())))
                self.versions[name] = self.versions.get(name, 1) + 1
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def eso(runner, http):
    """Wrap a fake sero lane so a sync puts the path's value into the Secret, as External Secrets
    would: the helper waits for a replaced token to arrive before anything restarts for it."""
    stored: dict[str, dict] = {}
    specs: dict[str, tuple] = {}  # each ExternalSecret's spec as last synced

    def call(url, body, tok, method):
        rc = http(url, body, tok, method)
        route = url.rsplit("/", 1)[1]
        if route == "secrets" and method != "DELETE" and "values" in body:
            stored[body["path"]] = body["values"]
        elif route == "sync" and method != "DELETE" and body.get("path") in stored:
            # External Secrets rereads at once only for a new or changed ExternalSecret; the same
            # spec again waits for its refreshInterval (an hour).
            spec = (body["path"], body.get("refresh_interval"))
            if specs.get(body["name"]) != spec or body["name"] not in runner.values:
                runner.values[body["name"]] = next(iter(stored[body["path"]].values())).encode()
                runner.versions[body["name"]] = runner.versions.get(body["name"], 1) + 1
            specs[body["name"]] = spec
        return rc
    return call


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
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False,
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
def test_the_reviewers_bundles_ask_for_the_model_the_box_runs(tmp_path, engine):
    """What daedalus reads is the bundle's `model.id`. On the box's model it has to be a route to that
    model: a bare Claude id sends litellm to Anthropic, where the box has no key."""
    s = settings(tmp_path)
    path = tmp_path / "ergon.toml"
    path.write_text(setup.set_text(s, {"repos": ["acme/shop"], "developers": 0, "engine": engine}, None))
    loaded, state = load(path), StateDir("ergon", root=tmp_path / "state")
    seats = {a.name: a.engine for a in loaded.agents}
    fates.sync(state, loaded.fates, seats)
    for seat in setup.FATES:
        model = yaml.safe_load((fates.bundle_dir(state, seat) / "agent.yaml").read_text())["model"]["id"]
        want = f"openai/{s.model_id}" if engine == "box" else fates.DEFAULT_MODELS[seat]
        assert model == f"${{{seat.upper()}_MODEL:-{want}}}"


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
        self.err = b""  # what the failing step prints; default: a line with values it must not show

    def __call__(self, argv, stdin, env=None, timeout=None):
        from ergon import k8s
        if argv[:2] == [sys.executable, "-c"] and argv[3:4] == [self.fail]:
            self.calls.append((argv, stdin, env))
            err = self.err or f"Error from server: secret {self.LEAK} in a kubectl line; token {TOKEN}".encode()
            return subprocess.CompletedProcess(argv, self.code, b"", err)
        if argv[-4:] == ["get", "secrets", "-o", "name"]:
            self.calls.append((argv, stdin, env))
            return subprocess.CompletedProcess(argv, 0, "".join(f"secret/{n}\n" for n in self.existing).encode(), b"")
        if argv[:2] == [sys.executable, "-c"] and argv[3:4] == ["render"]:
            self.calls.append((argv, stdin, env))
            k8s.write(load(argv[4]), "all", Path(argv[-1]))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return super().__call__(argv, stdin, env, timeout)


def rendering_helper(tmp_path, fail="", code=1, existing=()):
    runner = RenderingRunner(fail, code, existing)
    h = setup.Helper(settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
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
    assert (("ConfigMap", "ergon-secret-generations") in gone) is delete_data  # the Secrets' generations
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


def test_the_page_shows_how_to_read_the_code_only_when_it_asks_for_one(helper, caplog):
    pid = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
    for command in (setup_serve.CODE_COMMAND, setup_serve.KUBECTL_CODE_COMMAND):  # in bento, and outside it (issue 111)
        shown = f"<pre>{setup_serve.E(command)}</pre>"
        assert shown in setup_serve.plan_page(helper, pid, None, True).decode()
        assert shown not in setup_serve.plan_page(helper, pid, "form-token", False).decode()
    # What the command greps for is in the line that carries the code.
    caplog.clear()
    code = setup_serve.Code()
    assert "grep 'page is'" in setup_serve.CODE_COMMAND
    assert [m.endswith(code.value) for m in caplog.messages if "page is" in m] == [True]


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
                     github=lambda token, repos: {"login": "reviewer-bot"}, probe=lambda url: "ready",
                     http=eso(runner, lambda url, body, tok, method: sent.append((url, body, tok)) or methods.append(method) or 200))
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
                     background=False, github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready",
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
                         github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    first.approve(first.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert 'api_server = "10.43.0.1:443"' in first.set_file().read_text()
    later = setup.Helper(settings(tmp_path, api_server="10.43.9.9:6443"), store,
                         runner=Runner(values={"ergon-github": TOKEN.encode()}),
                         github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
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
    runner.fail, runner.code, runner.err = "apply", setup.EX_BUSY, BUSY
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b")
    assert got["state"] == setup.FAILED and "tasks running" in got["steps"][-1]
    assert h.status()["repos"] == ["acme/shop"]  # what the cluster still runs


#: What `ergon apply` prints when it refuses a busy set, and when its drain times out.
BUSY = (b"ergon: ergon has 1 task(s) running; applying would change the set under them:\n"
        b"  prudence: task t1 (working)\nLet them finish with --drain, or apply now with --force (they fail).\n")
DRAIN_TIMEOUT = b"ergon: 1 task(s) still running after 600s; not applying. Wait longer, or apply with --force.\n"
DRAIN_FAILED = b"ergon: the drain failed (cabal: connection refused); not applying. Apply again, or apply with --force.\n"


def test_apply_that_couldnt_ask_cabal_says_so_not_that_tasks_run(tmp_path):
    h, runner = installed(tmp_path)
    runner.fail, runner.code = "apply", setup.EX_BUSY
    runner.err = b"ergon: can't ask cabal for its running tasks (pod not ready). Apply anyway with --force.\n"
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b")
    last = got["steps"][-1]
    assert got["state"] == setup.FAILED and "apply failed (exit 75)" in last and "tasks running" not in last
    assert "can't ask cabal" in h.store.read()["plans"][got["plan_id"]]["steps"][-1]["detail"]


def test_another_exit_75_from_apply_says_what_failed_not_that_reviews_ran(tmp_path):
    h, runner = installed(tmp_path)
    runner.fail, runner.code = "apply", setup.EX_BUSY
    runner.err = b"ergon: can't read configmap ergon-secret-generations in ergon: connection refused\n"
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=NEW_TOKEN)
    last = got["steps"][-1]
    assert got["state"] == setup.FAILED and "apply failed (exit 75)" in last and "reviews" not in last
    # The real cause goes on the page (the step's detail), not to the model.
    assert "connection refused" in h.store.read()["plans"][got["plan_id"]]["steps"][-1]["detail"]


def test_sero_without_a_persons_email_stops_before_anything_is_sent(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    sent = []
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=Runner(),
                     background=False, github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready",
                     http=lambda url, body, tok, method: sent.append(body) or 200)
    got = h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "operator", engine="box", github_token=TOKEN)
    assert got["state"] == setup.FAILED and "ERGON_SETUP_SERO_PERSON" in got["steps"][-1]
    assert sent == []


def test_every_sero_call_including_an_unsync_names_the_approver(tmp_path):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    calls = []
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=(runner := Runner()),
                     background=False, github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready",
                     http=eso(runner, lambda url, body, tok, method: calls.append((method, body["acting_email"])) or 200))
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
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    pid = h.propose("install_ergon", ["acme/shop"])["plan_id"]
    with pytest.raises(setup.SetupError, match="API server's address"):
        h.approve(pid, "a@b", github_token=TOKEN, engine="claude")
    # Only the attempt to read it: no token stored, nothing rendered or applied.
    assert [c[0][1:3] for c in runner.calls] == [["get", "endpointslices"]]
    assert h.plan_status(pid)["state"] == setup.WAITING


def test_without_the_setting_the_api_server_is_read_from_the_cluster_for_each_plan(tmp_path):
    class Slices(Runner):
        addr = "10.43.0.1"

        def __call__(self, argv, stdin, env=None, timeout=None):
            if argv[1:3] == ["get", "endpointslices"]:
                self.calls.append((argv, stdin, env))
                body = {"items": [{"addressType": "IPv4", "endpoints": [{"addresses": [self.addr]}],
                                   "ports": [{"port": 6443}]}]}
                return subprocess.CompletedProcess(argv, 0, json.dumps(body).encode(), b"")
            return super().__call__(argv, stdin, env, timeout)

    runner = Slices()
    h = setup.Helper(settings(tmp_path, api_server=""), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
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
                              sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=(runner := Runner()),
                     background=False, github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready",
                     http=eso(runner, lambda url, body, tok, method: calls.append((method, url.rsplit("/", 1)[1],
                                                                       body.get("path"), body.get("name"))) or 200))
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
    runner = Runner()  # External Secrets puts each synced value in its Secret (eso)
    return setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                                 sero_namespace="ergon"), setup.Store(tmp_path / "state", Clock()), runner=runner,
                        background=False, github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready",
                        http=eso(runner, lambda url, body, tok, method:
                                 sent.append((method, url.rsplit("/", 1)[1], body)) or 200))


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
        def __call__(self, argv, stdin, env=None, timeout=None):
            if argv[3:4] == ["apply"]:
                started.set()
                gate.wait(10)
            return super().__call__(argv, stdin, env, timeout)

    h = setup.Helper(settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=Blocking(),
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
    h.approve(h.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    done = next(iter(h.store.read()["plans"]))
    text = setup_serve.plan_page(h, done, None, True).decode()
    assert "http-equiv=refresh" not in text
    assert "docker exec -it bento kubectl -n ergon exec -it deploy/prudence -- claude auth login" in text
    waiting = h.propose("add_developers", None, 1)["plan_id"]
    assert "http-equiv=refresh" not in setup_serve.plan_page(h, waiting, None, True).decode()  # it has a form
    h.background = True
    started.clear()
    h.approve(h.propose("add_developers", None, 2)["plan_id"], "a@b")
    assert started.wait(10)
    try:
        running = next(
            k for k, p in h.store.read()["plans"].items() if p["state"] == setup.RUNNING)
        text = setup_serve.plan_page(h, running, None, True).decode()
        assert f"<meta http-equiv=refresh content='5;url=/work/setup/plans/{running}'>" in text and "<form" not in text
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
    h = setup.Helper(settings(tmp_path), store, runner=Runner(), github=lambda token, repos: {"login": "x"},
                     background=False, probe=lambda url: "ready")
    pid = h.propose("install_ergon", ["acme/shop"])["plan_id"]
    with store.lock:
        data = store.read()
        data["plans"][pid]["state"] = setup.RUNNING
        store.write(data)
    again = setup.Helper(settings(tmp_path), store, runner=Runner(), github=lambda token, repos: {"login": "x"},
                         background=False, probe=lambda url: "ready")
    assert again.plan_status(pid)["state"] == setup.FAILED
    again.propose("install_ergon", ["acme/shop"])  # not blocked


def test_with_a_sign_in_a_plan_stores_the_client_secret_for_ergon_serve(tmp_path):
    runner = RenderingRunner()
    h = setup.Helper(oidc_settings(tmp_path), setup.Store(tmp_path / "state", Clock()), runner=runner,
                     github=lambda token, repos: {"login": "reviewer-bot"}, background=False, probe=lambda url: "ready")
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


NEW_TOKEN = "ghp_" + "NEWtoken0123456789abcdefNEWTOKEN0123"


def applies(runner):
    """The argv of each `ergon apply` the helper ran."""
    return [argv for argv, _, _ in runner.calls if argv[:2] == [sys.executable, "-c"] and argv[3:4] == ["apply"]]


def installed(tmp_path):
    h, runner = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    runner.running = True  # cabal runs from here
    runner.calls.clear()
    return h, runner


def test_a_first_install_stores_the_token_and_raises_no_generation(tmp_path):
    h, runner = rendering_helper(tmp_path)
    got = h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert got["state"] == setup.DONE and runner.values["ergon-github"] == TOKEN.encode()
    assert runner.gens == {} and "--drain" not in applies(runner)[-1]


def test_the_same_token_again_stores_nothing_and_restarts_nothing(tmp_path):
    h, runner = installed(tmp_path)
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=TOKEN)
    assert got["state"] == setup.DONE
    assert any("the same as the one stored" in s for s in got["steps"])
    assert runner.gens == {} and "--drain" not in applies(runner)[-1]
    assert not [c for c in runner.calls if c[0] == ["kubectl", "apply", "-f", "-"] and b'"Secret"' in (c[1] or b"")]


def test_a_new_token_raises_its_generation_before_it_is_stored_and_apply_drains(tmp_path):
    h, runner = installed(tmp_path)
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=NEW_TOKEN)
    assert got["state"] == setup.DONE and runner.values["ergon-github"] == NEW_TOKEN.encode()
    assert runner.gens == {"ergon-github": 1}
    puts = [json.loads(c[1])["kind"] for c in runner.calls
            if c[0][:2] in (["kubectl", "apply"], ["kubectl", "create"], ["kubectl", "replace"])
            and (c[1] or b"").startswith(b"{")]
    assert puts.index("ConfigMap") < puts.index("Secret")  # the debt is recorded before the value goes in
    assert applies(runner)[-1][-3:] == ["--drain", "--timeout", str(setup.DRAIN_S)]
    assert any("restart for the new one once running reviews finish" in s for s in got["steps"])
    assert "were restarted, so they use the new GitHub token" in got["steps"][-1]
    assert not h._owed()


def pod(app, reason="", ready=False, **meta):
    waiting = [{"state": {"waiting": {"reason": reason}}}] if reason else []
    return {"metadata": {"name": f"{app}-x", "labels": {"app": app}, **meta},
            "status": {"phase": "Pending", "containerStatuses": waiting,
                       "conditions": [{"type": "Ready", "status": str(ready)}]}}


@pytest.mark.parametrize("broken, says", [
    ("cabal", "cabal isn't ready"), ("register", "the workers aren't registered"), ("serve", "ergon serve isn't ready")])
def test_a_plan_isnt_done_until_ergon_can_be_used(tmp_path, broken, says):
    h, runner = rendering_helper(tmp_path)
    if broken == "register":
        runner.register = "Failed"
    else:
        runner.not_ready = {"cabal" if broken == "cabal" else setup.SERVE}
    runner.pods = [pod("cabal", "ImagePullBackOff"), pod("constance", ready=True),
                   pod("old", "ErrImagePull", deletionTimestamp="2026-12-25T00:00:00Z")]
    got = h.approve(h.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    last = got["steps"][-1]
    assert got["state"] == setup.FAILED and says in last and "Not ready: cabal (ImagePullBackOff)." in last
    assert h.status()["ergon_installed"]  # it was applied, so it can be changed or removed
    # It may start by itself, so the page still says how to sign the workers in.
    assert "auth login" in setup_serve.plan_page(h, got["plan_id"], None, False).decode() and "next" in got
    runner.not_ready, runner.register, runner.pods = set(), "Complete", []
    assert "ask to update ergon" in last  # and that works, though the install failed
    assert h.approve(h.propose("update_ergon")["plan_id"], "a@b")["state"] == setup.DONE


def test_a_done_plan_names_the_workers_still_starting(tmp_path):
    h, runner = rendering_helper(tmp_path)
    runner.pods = [pod("cabal", ready=True), pod("developer-1", "ContainerCreating")]
    got = h.approve(h.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    assert got["state"] == setup.DONE
    assert got["steps"][-1] == "start: cabal and ergon serve are ready. Not ready: developer-1 (ContainerCreating)."


def test_a_slow_start_leaves_no_removed_developer_and_owes_no_second_restart(tmp_path):
    h, runner = rendering_helper(tmp_path)
    h.approve(h.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "a@b", github_token=TOKEN, engine="claude")
    runner.running, runner.not_ready = True, {"cabal"}
    runner.calls.clear()
    got = h.approve(h.propose("remove_developers", None, 1)["plan_id"], "a@b", github_token=NEW_TOKEN)
    assert got["state"] == setup.FAILED and ("Deployment", "developer-1") in deleted(runner)
    assert not h._owed() and not any("were restarted" in s for s in got["steps"])


def test_a_new_token_with_reviews_still_running_says_it_is_stored_and_the_restart_owed(tmp_path):
    h, runner = installed(tmp_path)
    runner.fail, runner.code, runner.err = "apply", setup.EX_BUSY, DRAIN_TIMEOUT
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=NEW_TOKEN)
    assert got["state"] == setup.FAILED
    last = got["steps"][-1]
    assert "still running after 10 minutes" in last and "still use the old GitHub token" in last
    assert "the next plan that installs or changes ergon restarts them" in last
    assert runner.gens == {"ergon-github": 1} and h._owed()  # owed: the next apply sees the reader's stamp lag
    assert NEW_TOKEN not in json.dumps(got)
    # The next plan, with no token, drains too, so the restart it owes waits for reviews, not refuses.
    runner.fail = ""
    got = h.approve(h.propose("change_repos", ["acme/shop"])["plan_id"], "a@b")
    assert got["state"] == setup.DONE and applies(runner)[-1][-3:] == ["--drain", "--timeout", str(setup.DRAIN_S)]
    assert not h._owed()


def test_a_drain_that_failed_isnt_reported_as_reviews_still_running(tmp_path):
    h, runner = installed(tmp_path)
    runner.fail, runner.code, runner.err = "apply", setup.EX_BUSY, DRAIN_FAILED
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=NEW_TOKEN)
    assert got["state"] == setup.FAILED
    assert "still running" not in got["steps"][-1] and "ergon apply failed" in got["steps"][-1]
    assert h._owed()  # the restart is still owed to the next plan


def test_with_sero_a_new_token_waits_until_the_cluster_secret_holds_it(tmp_path, monkeypatch):
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    runner = Runner(running=True, values={"ergon-github": TOKEN.encode()})
    synced = []

    def lane(url, body, tok, method):  # External Secrets is slow: the value arrives on the third look
        if url.endswith("/sync"):
            synced.append(body["name"])
        return 200
    h = setup.Helper(settings(tmp_path, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon", sero_person="p@example"),
                     setup.Store(tmp_path / "state", Clock()), runner=runner, background=False,
                     github=lambda token, repos: {"login": "x"}, probe=lambda url: "ready", http=lane)
    looks = []
    real = setup.secret_value

    def slow(k, ns, name, key):
        looks.append(name)
        if len(looks) >= 3:
            runner.values[name] = NEW_TOKEN.encode()
        return real(k, ns, name, key)
    monkeypatch.setattr(setup, "secret_value", slow)
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    h._wait_secret("ergon-github", key="token", expect=NEW_TOKEN.encode())
    assert len(looks) == 3
    runner.values["ergon-github"] = TOKEN.encode()
    looks.clear()
    monkeypatch.setattr(setup, "secret_value", real)
    with pytest.raises(setup.SetupError, match="didn't hold it"):
        h._wait_secret("ergon-github", timeout=0, key="token", expect=NEW_TOKEN.encode())


def test_with_sero_a_token_that_arrives_late_is_restarted_for_only_once_it_has(tmp_path, monkeypatch):
    import dataclasses
    import itertools
    h, runner = installed(tmp_path)
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    h.s = dataclasses.replace(h.s, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon", sero_person="p@example")
    h.http = lambda url, body, tok, method: 200  # sero takes it; External Secrets doesn't sync yet
    clock = itertools.count(0, 50)
    monkeypatch.setattr(setup.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "p@example", github_token=NEW_TOKEN)
    assert got["state"] == setup.FAILED and "didn't hold it" in got["steps"][-1]
    # The generation went up before the store, with the Secret's version then and the old value's generation.
    assert runner.gens == {"ergon-github": 1} and runner.awaiting == {"ergon-github.awaiting": "2:0"}  # the install wrote it once
    assert h._owed() and h._awaited()
    # A plan before it arrives drains, and says cabal and ergon serve still use the old token.
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "p@example")
    assert got["state"] == setup.DONE and applies(runner)[-1][-3:] == ["--drain", "--timeout", str(setup.DRAIN_S)]
    assert "hasn't reached the cluster yet" in got["steps"][-1] and h._owed()
    # Once External Secrets changes the Secret, the next plan restarts them and the debt is paid.
    runner.values["ergon-github"], runner.versions["ergon-github"] = NEW_TOKEN.encode(), 3
    got = h.approve(h.propose("change_repos", ["acme/shop"])["plan_id"], "p@example")
    assert got["state"] == setup.DONE and "were restarted" in got["steps"][-1] and not h._owed()
    assert NEW_TOKEN not in json.dumps(h.store.read())


def test_a_token_that_differs_only_by_a_trailing_newline_is_the_same(tmp_path):
    h, runner = installed(tmp_path)
    runner.values["ergon-github"] = (TOKEN + "\n").encode()
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "a@b", github_token=TOKEN)
    assert got["state"] == setup.DONE and any("the same as the one stored" in s for s in got["steps"])
    assert runner.gens == {}


def _to_sero(h, tmp_path, runner, deliver=True):
    """Switch an installed helper to sero, with External Secrets as the fake `eso` (or never syncing)."""
    import dataclasses
    token_file = tmp_path / "sero-token"
    token_file.write_text("t")
    h.s = dataclasses.replace(h.s, sero_url="http://sero-lane:8089", sero_token_file=str(token_file),
                              sero_namespace="ergon", sero_person="p@example")
    syncs: list[tuple[str, str]] = []

    def lane(url, body, tok, method):
        if url.endswith("/sync") and method != "DELETE":
            syncs.append((body["name"], body["refresh_interval"]))
        return 200
    h.http = eso(runner, lane) if deliver else lane
    return syncs


def test_through_sero_a_replaced_token_is_synced_at_a_minute_then_back_at_an_hour(tmp_path, monkeypatch):
    import itertools
    h, runner = installed(tmp_path)
    syncs = _to_sero(h, tmp_path, runner)
    h._secret("ergon-github", "token", TOKEN, "p@example")  # its ExternalSecret exists, at an hour
    syncs.clear()
    clock = itertools.count(0, 50)  # a value that never comes fails fast, not after 120 s
    monkeypatch.setattr(setup.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "p@example", github_token=NEW_TOKEN)
    assert got["state"] == setup.DONE and runner.values["ergon-github"] == NEW_TOKEN.encode()
    # The same ExternalSecret again would wait for its hourly refresh; a changed interval doesn't.
    assert [s for s in syncs if s[0] == "ergon-github"] == [("ergon-github", "1m"), ("ergon-github", "1h")]
    assert "sero_fast" not in h.store.read() or h.store.read()["sero_fast"] == {}
    assert "were restarted" in got["steps"][-1]


def test_a_plan_stopped_with_an_external_secret_at_a_minute_puts_it_back_next_time(tmp_path, monkeypatch):
    import itertools
    h, runner = installed(tmp_path)
    syncs = _to_sero(h, tmp_path, runner, deliver=False)
    clock = itertools.count(0, 50)
    monkeypatch.setattr(setup.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    got = h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "p@example", github_token=NEW_TOKEN)
    assert got["state"] == setup.FAILED and syncs == [("ergon-github", "1m")]
    assert h.store.read()["sero_fast"] == {"ergon-github": "apps/ergon/ergon-github"}
    syncs.clear()
    h.approve(h.propose("change_repos", ["acme/other"])["plan_id"], "p@example")
    assert syncs[0] == ("ergon-github", "1h") and h.store.read()["sero_fast"] == {}


# -- a GitHub token is checked against the plan's repos before it is stored --------------------------

@pytest.fixture
def github_api(monkeypatch):
    """A stand-in api.github.com: `scopes` (None sends no header, as for a fine-grained token) and
    `repos`, name to private, for the repos the token can see."""
    class Api:
        scopes: str | None = "repo"
        repos: dict = {"acme/shop": True}
        status = 200
        asked: list = []

    api = Api()
    api.asked = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            api.asked.append(self.path)
            name = self.path.removeprefix("/repos/")
            code, body = 200, {"login": "reviewer-bot"}
            if self.path != "/user":
                code, body = (200, {"private": api.repos[name]}) if name in api.repos else (404, {})
                code = api.status if api.status != 200 else code
            self.send_response(code)
            if api.scopes is not None:
                self.send_header("X-OAuth-Scopes", api.scopes)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(setup, "GITHUB_API", f"http://127.0.0.1:{srv.server_port}")
    yield api
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("scopes, repos, why", [
    ("read:packages", {}, r"can't work on acme/shop: it has no repo scope \(it has: read:packages\)"),
    ("read:packages", {"acme/shop": False}, "no repo scope"),  # it reads a public repo, but can't post there
    ("", {"acme/shop": False}, r"it has: none"),
    ("public_repo", {"acme/shop": True}, "no repo scope"),
    ("repo", {}, "can't see acme/shop"),
    (None, {}, "can't see acme/shop"),  # fine-grained
])
def test_a_token_that_cannot_work_on_the_repo_is_refused_and_nothing_is_stored(helper, github_api, scopes, repos, why):
    helper.github_check = setup._github_check
    github_api.scopes, github_api.repos = scopes, repos
    pid = helper.propose("install_ergon", by="chat")["plan_id"]
    with pytest.raises(setup.SetupError, match=why) as e:
        helper.approve(pid, "a@b", repos="acme/shop", developers="1", engine="box", github_token=TOKEN)
    assert TOKEN not in str(e.value)
    assert not helper.runner_calls and helper.plan_status(pid)["state"] == setup.WAITING
    github_api.scopes, github_api.repos = "repo, read:org", {"acme/shop": True}
    assert helper.approve(pid, "a@b", repos="acme/shop", developers="1", engine="box",
                          github_token=TOKEN)["state"] == setup.DONE


@pytest.mark.parametrize("scopes, private", [("repo", True), ("public_repo", False), (None, True)])
def test_a_token_that_can_work_on_the_repo_is_taken(github_api, scopes, private):
    github_api.scopes, github_api.repos = scopes, {"acme/shop": private}
    assert setup._github_check(TOKEN, ["acme/shop"]) == {"login": "reviewer-bot"}


def test_a_repo_check_github_cannot_answer_refuses_the_token_and_says_so(github_api):
    github_api.status = 503
    with pytest.raises(setup.SetupError, match="GitHub answered 503 when checking that the token can see acme/shop"):
        setup._github_check(TOKEN, ["acme/shop"])


def test_the_repos_checked_are_the_ones_the_set_will_have(helper, github_api):
    helper.github_check = setup._github_check
    github_api.repos = {"acme/shop": True, "acme/api": True}
    helper.approve(helper.propose("install_ergon", ["acme/shop"], 1)["plan_id"], "a@b", engine="box", github_token=TOKEN)
    github_api.asked.clear()
    helper.approve(helper.propose("add_developers", None, 1)["plan_id"], "a@b", github_token=TOKEN)
    assert github_api.asked == ["/user", "/repos/acme/shop"]  # the installed repo stays
    github_api.asked.clear()
    helper.approve(helper.propose("change_repos", ["acme/api"])["plan_id"], "a@b", github_token=TOKEN)
    assert github_api.asked == ["/user", "/repos/acme/api"]  # the old one goes


def test_the_page_says_a_refused_token_used_up_the_code(helper, github_api, caplog):
    caplog.set_level("WARNING")
    helper.github_check = setup._github_check
    github_api.scopes, github_api.repos = "read:packages", {}
    server = setup_serve.make_server(helper, "127.0.0.1", 0, token="chat-token")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pid = helper.propose("install_ergon", ["acme/shop"])["plan_id"]
        form = urllib.parse.urlencode({"engine": "box", "github_token": TOKEN, "code": caplog.records[-1].args[0]}).encode()
        status, _, body = call(f"http://127.0.0.1:{server.server_address[1]}/work/setup/plans/{pid}/approve", form,
                               {"Origin": ORIGIN})
        assert status == 400 and b"no repo scope" in body and TOKEN.encode() not in body
        assert b"Your one-time code is used up; the log shows a new one." in body and b"<form" in body
    finally:
        server.shutdown()
        server.server_close()


OLD, NEW = "ghcr.io/tenishai/ergon:v0.3.0", "ghcr.io/tenishai/ergon:v0.3.1"


@pytest.fixture
def upgraded(tmp_path):
    """ergon installed at OLD with two developers, in a box that now brings NEW."""
    store, runner = setup.Store(tmp_path / "state", Clock()), Runner()

    def box(image):
        return setup.Helper(settings(tmp_path, image=image), store, runner=runner, background=False,
                            github=lambda token, repos: {"login": "reviewer-bot"}, probe=lambda url: "ready")
    h = box(OLD)
    h.approve(h.propose("install_ergon", ["acme/shop"], 2)["plan_id"], "a@b", github_token=TOKEN, engine="box")
    return box(NEW), runner


def test_status_and_the_page_say_the_box_brings_another_version(upgraded):
    h, runner = upgraded
    st = h.status()
    assert (st["ergon_version"], st["this_box_brings"], st["update_available"]) == ("v0.3.0", "v0.3.1", True)
    assert "update_ergon" in st["next"]
    assert b"It runs v0.3.0, and this box brings v0.3.1" in setup_serve.home_page(h, None)
    runner.image = NEW
    st = h.status()
    assert st["update_available"] is False and "update_ergon" not in st["next"]
    runner.image = None  # the cluster doesn't answer: said, never guessed
    st = h.status()
    assert st["ergon_version"] == "couldn't be read" and st["update_available"] is False
    assert b"The version it runs couldn't be read" in setup_serve.home_page(h, None)
    runner.image = ""  # it answered that ergon isn't there, as after an install that failed early
    st = h.status()
    assert st["ergon_version"] == "isn't running" and st["update_available"] is False and "update_ergon" in st["next"]
    assert b"its deployment isn't in the cluster" in setup_serve.home_page(h, None)
    pid = h.propose("update_ergon")["plan_id"]  # and the plan it names is accepted
    assert "from_image" not in h.store.read()["plans"][pid] or h.store.read()["plans"][pid]["from_image"] is None
    assert b"its deployment isn't in the cluster" not in setup_serve.home_page(h, None)  # the plan is said instead


def test_an_update_moves_the_version_and_nothing_else(upgraded):
    h, _ = upgraded
    before = h.store.read()["installed"]
    assert f'image = "{OLD}"' in h.set_file().read_text()
    got = h.propose("update_ergon")
    assert got["this_plan"].startswith("Updates ergon from v0.3.0 to v0.3.1.")
    assert b"name=github_token" not in setup_serve.plan_page(h, got["plan_id"], None, False)
    assert h.approve(got["plan_id"], "a@b")["state"] == setup.DONE
    text = h.set_file().read_text()
    assert f'image = "{NEW}"' in text and OLD not in text and f'wright_image = "{NEW}-dev"' in text
    assert h.store.read()["installed"] == before


def test_an_update_on_the_same_version_puts_it_in_again(upgraded):
    h, runner = upgraded
    runner.image = NEW
    got = h.propose("update_ergon")
    assert "already at v0.3.1" in got["this_plan"]
    assert h.approve(got["plan_id"], "a@b")["state"] == setup.DONE


def test_an_update_is_refused_when_it_would_do_something_else(upgraded):
    h, _ = upgraded
    for repos, n in ((["acme/other"], None), (None, 1)):
        with pytest.raises(setup.SetupError, match="changes the version only"):
            h.propose("update_ergon", repos, n)
    pid = h.propose("update_ergon")["plan_id"]
    h.s = setup.dataclasses.replace(h.s, image="ghcr.io/tenishai/ergon:v0.3.2")  # upgraded again meanwhile
    with pytest.raises(setup.SetupError, match="brings another version"):
        h.approve(pid, "a@b")
    with pytest.raises(setup.SetupError, match="no ergon image"):
        h.s = setup.dataclasses.replace(h.s, image="")
        h.propose("update_ergon")


@pytest.mark.parametrize("image, want", [
    (OLD, "v0.3.0"), ("localhost:5000/ergon", "localhost:5000/ergon"), ("localhost:5000/ergon:x-dev", "x-dev"),
    ("ergon:v1@sha256:abc", "v1"), ("ergon@sha256:abc", "ergon@sha256:abc")])
def test_a_version_is_the_images_tag(image, want):
    assert setup.version_of(image) == want


def test_an_engine_is_refused_where_it_cant_change(upgraded):
    h, _ = upgraded
    for action, n in (("add_developers", 1), ("change_repos", None), ("update_ergon", None)):
        with pytest.raises(setup.SetupError, match="remove ergon and install it again"):
            h.propose(action, ["acme/x"] if action == "change_repos" else None, n, "claude")
    assert h.propose("add_developers", None, 1, "box")["state"] == setup.WAITING  # what it runs on already


def test_an_added_repo_is_checked_with_the_stored_token(helper, github_api):
    helper.github_check = setup._github_check
    helper.approve(helper.propose("install_ergon", ["acme/shop"])["plan_id"], "a@b", engine="box", github_token=TOKEN)
    calls, asked = len(helper.runner_calls), github_api.asked
    asked.clear()
    pid = helper.propose("change_repos", ["acme/shop", "acme/api"])["plan_id"]
    with pytest.raises(setup.SetupError, match="token ergon already has: that token can't see acme/api") as e:
        helper.approve(pid, "a@b")
    assert TOKEN not in str(e.value) and helper.plan_status(pid)["state"] == setup.WAITING
    assert not any("apply" in c[0] for c in helper.runner_calls[calls:])
    assert asked == ["/user", "/repos/acme/api"]  # only the added one
    github_api.repos = {"acme/shop": True, "acme/api": True}
    assert helper.approve(pid, "a@b")["state"] == setup.DONE
    asked.clear()
    helper.approve(helper.propose("change_repos", ["acme/shop"])["plan_id"], "a@b")
    assert asked == []  # nothing added, so GitHub isn't asked


def test_a_public_repo_token_that_cant_see_a_repo_gets_both_causes(github_api):
    github_api.scopes, github_api.repos = "public_repo", {}
    with pytest.raises(setup.SetupError, match="is private, which needs .* repo scope .*its name is wrong"):
        setup._github_check(TOKEN, ["acme/shop"])


def test_chat_is_told_the_token_is_for_the_reviewers_only(helper):
    assert "developers don't get it" in helper.propose("install_ergon", None, 1)["note"]
    assert "never get that token" in setup_serve.INSTRUCTIONS
