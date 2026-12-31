"""`ergon render` for an agent that takes dispatches (issue 150): its runner and daedalus as two containers of one pod."""
import json
import subprocess

import pytest
import yaml

from ergon import EX_CONFIG, dispatch, k8s_apply
from ergon.cli import main
from ergon.config import ConfigError, load
from ergon.k8s import Render, bundle_files, fates_only
from ergon.state import OWN, StateDir

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import IMAGE, by_kind, pod_specs, set_file

SCAN_IMAGE = "ghcr.io/tenishai/ergon:main-scan"
CONFIG = 'repos = ["acme/app"]\n'
DEPLOY = f'image = "{IMAGE}"\napi_server = "172.17.0.7:6443"'
SPEC = {"targets": ["repo"], "prepare": {"run": "scripts/go", "timeout": 60, "env": ["GH_TOKEN", "ERGON_SET"], "hosts": ["rules.example.com"]},
        "judge": {"timeout": 60}, "collect": {"run": "scripts/go", "timeout": 5}, "store": {"name": "scans", "config": "scans.toml"}}


def folder(tmp_path, **spec):
    """An agent that isn't Nemesis, so a pass can't come from her name."""
    f = tmp_path / "looker"
    (f / "scripts").mkdir(parents=True, exist_ok=True)
    (f / "scripts/go").write_text("#!/bin/sh\nexit 3\n")
    (f / "scripts/go").chmod(0o755)
    (f / "persona.md").write_text("Look.\n")
    (f / "agent.yaml").write_text("name: looker\npersona: persona.md\ntransports:\n  - {kind: a2a, host: 127.0.0.1, port: '${ERGON_A2A_PORT}'}\n")
    (f / "dispatch.yaml").write_text(yaml.safe_dump({**SPEC, **spec}))
    return f


def looker_set(tmp_path, release, engine='engine = "claude-code"', more=f'image = "{SCAN_IMAGE}"', deploy=DEPLOY, config=CONFIG, port=9210, **spec):
    if config is not None:
        store = StateDir("fates").store("scans")
        store.mkdir(parents=True, exist_ok=True)
        (store / "scans.toml").write_text(config)
    agent = f'\n[[agent]]\nname = "looker"\nbundle = "{folder(tmp_path, **spec)}"\nport = {port}\n{engine}\n{more}\n'
    return set_file(tmp_path, release, deploy=deploy, extra=agent)


def rendered(tmp_path, release, profile="all", **kw):
    out = tmp_path / "out"
    assert main(["render", str(looker_set(tmp_path, release, **kw)), "-o", str(out), "--profile", profile]) == 0
    return {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}


def parts(files):
    spec = pod_specs(files)["looker"]
    model, runner = spec["containers"]
    return spec, model, runner


def env(container):
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def mounts(container):
    return {m["mountPath"]: bool(m.get("readOnly")) for m in container["volumeMounts"]}


def test_only_the_runner_holds_the_github_token_and_the_way_to_daedalus(tmp_path, release, home):
    spec, model, runner = parts(rendered(tmp_path, release))
    assert (model["name"], runner["name"]) == ("looker", "runner")
    assert env(runner)["GH_TOKEN"]["secretKeyRef"] == {"name": "fates-github", "key": "token"}
    assert "fates-github" not in json.dumps(model) and "GH_TOKEN" not in env(model)
    assert dispatch.GIT_ASKS_GH.items() <= env(runner).items() and not dispatch.GIT_ASKS_GH.keys() & env(model).keys()
    assert env(runner)["ERGON_JUDGE_TOKEN_FILE"] == "/data/fates/judge/looker/token"
    assert "/data/fates/judge/looker" in mounts(runner) and not any("judge" in m for m in mounts(model))
    # Nor does the runner's container have the Claude login, or anything of a model's.
    assert not any("homes" in m for m in mounts(runner)) and "CLAUDE_CONFIG_DIR" not in env(runner)
    assert not spec.get("shareProcessNamespace") and spec["automountServiceAccountToken"] is False


def test_daedalus_reads_the_workspaces_and_shares_only_the_store(tmp_path, release, home):
    _, model, runner = parts(rendered(tmp_path, release))
    assert mounts(model) == {"/data/fates/homes/looker": False, "/data/fates/work/looker": True, "/bundle": True,
                             "/data/fates/scans": False, "/data/fates/scans/scans.toml": True}
    assert mounts(runner) == {"/data/fates/work/looker": False, "/data/fates/judge/looker": True, "/bundle": True,
                              "/data/fates/scans": False, "/data/fates/scans/scans.toml": True}
    assert env(model)["ERGON_STORE"] == "/data/fates/scans"


@pytest.mark.parametrize("port,behind", [(9210, "9099"), (9099, "9098")])
def test_cabal_reaches_the_runner_and_only_the_runner_reaches_daedalus(tmp_path, release, home, port, behind):
    files = rendered(tmp_path, release, port=port)
    _, model, runner = parts(files)
    assert env(model)["ERGON_A2A_PORT"] == behind and env(runner)["ERGON_JUDGE_URL"] == f"http://127.0.0.1:{behind}"
    assert (env(runner)["ERGON_RUNNER_HOST"], env(runner)["ERGON_RUNNER_PORT"]) == ("0.0.0.0", str(port))
    assert env(runner)["ERGON_AUDIENCE"] == "ergon-fates-looker" and env(model)["ERGON_AUDIENCE"] == "judge:ergon-fates-looker"
    assert len(env(model)) == len(model["env"])  # nothing named twice
    policy = next(p for p in by_kind(files, "NetworkPolicy") if p["metadata"]["name"] == "looker-from-cabal")
    assert policy["spec"]["ingress"][0]["ports"] == [{"port": port}]
    (register,) = pod_specs(files)["fates-register"]["containers"]
    seat = next(x for x in json.loads(register["command"][-1]) if x["name"] == "looker")
    assert seat["endpoint"].endswith(f":{port}") and seat["audience"] == "ergon-fates-looker"
    login = next(c for c in pod_specs(files)["cabal"]["containers"] if c["name"] == "login")
    assert json.loads(env(login)["ERGON_JUDGES"]) == [
        {"agent": "looker", "audience": "judge:ergon-fates-looker", "file": "/data/fates/judge/looker/token"}]


def test_the_runner_runs_the_agents_image_and_daedalus_the_sets(tmp_path, release, home):
    _, model, runner = parts(rendered(tmp_path, release))
    assert (model["image"], runner["image"]) == (IMAGE, SCAN_IMAGE)
    _, model, runner = parts(rendered(tmp_path, release, more=""))
    assert (model["image"], runner["image"]) == (IMAGE, IMAGE)


def test_each_part_has_a_proxy_that_allows_what_it_needs(tmp_path, release, home):
    files = rendered(tmp_path, release)
    acls = {d["metadata"]["name"]: yaml.safe_load(d["data"]["acl.yaml"])["default"]["allowed_domains"]
            for d in by_kind(files, "ConfigMap") if "acl.yaml" in d.get("data", {})}
    assert acls["looker-egress-proxy"] == ["github.com", "api.github.com", "codeload.github.com", "rules.example.com"]
    assert not any("rules.example.com" in hosts for name, hosts in acls.items() if name != "looker-egress-proxy")
    _, model, runner = parts(files)
    assert "//looker-egress-proxy." in env(runner)["HTTPS_PROXY"]
    assert "//egress-proxy-claude." in env(model)["HTTPS_PROXY"]  # what it is pointed at; the pod may use both
    policies = {p["metadata"]["name"]: p["spec"] for p in by_kind(files, "NetworkPolicy")}
    to = {r["to"][0]["podSelector"]["matchLabels"]["app"] for r in policies["looker-egress"]["egress"]}
    assert to == {"cabal", "egress-proxy-claude", "looker-egress-proxy"}
    (rule,) = policies["looker-egress-proxy"]["ingress"]
    assert [f["podSelector"]["matchLabels"]["app"] for f in rule["from"]] == ["looker"]


def test_the_folder_arrives_as_it_is_with_its_scripts_runnable(tmp_path, release, home):
    files = rendered(tmp_path, release)
    f = tmp_path / "looker"
    cm = next(d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-bundle-looker")
    volumes = {v["name"]: v["configMap"] for v in pod_specs(files)["looker"]["volumes"] if "configMap" in v}
    got = {i["path"]: (cm["data"][i["key"]], i["mode"]) for i in volumes["bundle"]["items"]}
    assert got == {p: ((f / p).read_text(), m) for p, m in
                   {"agent.yaml": 0o444, "dispatch.yaml": 0o444, "persona.md": 0o444, "scripts/go": 0o555}.items()}
    assert cm["data"]["store-config"] == CONFIG and volumes["store-config"]["items"][0]["key"] == "store-config"


def test_a_changed_config_or_script_mode_restarts_the_pod(tmp_path, release, home):
    def stamp(**kw):
        d = next(d for d in by_kind(rendered(tmp_path, release, **kw), "Deployment") if d["metadata"]["name"] == "looker")
        return d["spec"]["template"]["metadata"]["annotations"]
    first = stamp()
    assert first["kubectl.kubernetes.io/default-container"] == "looker"  # who `claude auth login` is for
    assert stamp() == first != stamp(config=CONFIG + "# more\n")
    (tmp_path / "looker/persona.md").chmod(0o755)  # folder() rewrites its text, not its mode
    assert stamp() != first


def test_a_model_gateway_works_too_and_the_runner_never_gets_its_key(tmp_path, release, home):
    files = rendered(tmp_path, release, engine='model = "gateway/claude-sonnet-5.5"')
    _, model, runner = parts(files)
    assert "OPENAI_API_KEY" in env(model) and "fates-model-gateway" not in json.dumps(runner)
    assert "HTTPS_PROXY" not in env(model)


@pytest.mark.parametrize("kw,says", [
    ({"config": None}, "scans.toml can't be read"),
    ({"engine": 'engine = "pi"\nmodel = "gateway/claude-sonnet-5.5"'}, "can't run on pi"),
])
def test_what_it_cant_render_is_refused_by_name(tmp_path, release, home, kw, says):
    s = load(looker_set(tmp_path, release, **kw))
    with pytest.raises(ConfigError, match=says):
        Render(s, "all")
    assert "looker" not in [a.name for a in Render(s, "fates").chosen]


def test_a_folder_a_configmap_cant_carry_is_refused(tmp_path, release, home):
    s = load(looker_set(tmp_path, release))
    looker = next(a for a in s.agents if a.name == "looker")
    (tmp_path / "looker/scripts__go").write_text("the same key as scripts/go")
    with pytest.raises(ConfigError, match="read the same"):
        bundle_files(looker)
    (tmp_path / "looker/scripts__go").write_bytes(b"\xff\xfe")
    (tmp_path / "looker/scripts__go").rename(tmp_path / "looker/logo.png")
    with pytest.raises(ConfigError, match="isn't text"):
        bundle_files(looker)


def test_it_warns_only_of_variables_the_scripts_wont_get(tmp_path, release, home, caplog):
    rendered(tmp_path, release, prepare={**SPEC["prepare"], "env": ["ERGON_SET", "ERGON_PYTHON", "HOME", "PATH", "HTTPS_PROXY", "NO_PROXY", "TZ", "MY_REGION"]})
    assert [r.getMessage().split("its scripts ")[1] for r in caplog.records if "doesn't give" in r.getMessage()] == ["MY_REGION, TZ"]


def test_a_hidden_file_is_left_out_and_said_so(tmp_path, release, home, caplog):
    p = looker_set(tmp_path, release)
    (tmp_path / "looker/.rules.toml").write_text("x")
    (tmp_path / "looker/scripts/.cache/deep").mkdir(parents=True)
    looker = next(a for a in load(p).agents if a.name == "looker")
    Render(load(p), "all")
    (said,) = [r.getMessage() for r in caplog.records if "hidden files" in r.getMessage()]
    assert said.endswith(": .rules.toml, scripts/.cache") and not any("rules" in i["path"] for i in bundle_files(looker)[1])


@pytest.mark.parametrize("name", ["runner", "dirs"])
def test_an_agent_cant_share_a_name_with_its_pods_other_containers(tmp_path, release, home, name):
    p = looker_set(tmp_path, release)
    p.write_text(p.read_text().replace('name = "looker"', f'name = "{name}"'))
    (tmp_path / "looker/agent.yaml").write_text((tmp_path / "looker/agent.yaml").read_text().replace("name: looker", f"name: {name}"))
    with pytest.raises(ConfigError, match="pick another"):
        Render(load(p), "all")


def test_an_image_is_only_for_an_agent_that_takes_dispatches(tmp_path, release, home):
    p = looker_set(tmp_path, release)
    (tmp_path / "looker/dispatch.yaml").unlink()
    with pytest.raises(ConfigError, match="image is for an agent that takes dispatches"):
        load(p)
    with pytest.raises(ConfigError, match="must name a tag"):
        load(looker_set(tmp_path, release, more='image = "ergon"'))


def test_serves_copy_loads_without_the_folder_and_still_says_it_is_no_wright(tmp_path, release, home):
    from ergon.config import is_wright
    p = looker_set(tmp_path, release, deploy=DEPLOY + '\n[serve]\ntoken_secret = "serve-token"')
    copy = tmp_path / "serve.toml"
    copy.write_text(Render(load(p), "all").config_data()["serve.toml"])
    assert str(tmp_path / "looker") not in copy.read_text() and "scan" not in copy.read_text()
    assert not is_wright(next(a for a in load(copy).agents if a.name == "looker"))
    assert "looker" not in fates_only(p.read_text())


def test_nemesis_renders_from_what_ergon_ships(tmp_path, release, home):
    store = StateDir("fates").nemesis
    store.mkdir(parents=True)
    (store / "nemesis.toml").write_text(CONFIG)
    p = set_file(tmp_path, release, deploy=DEPLOY, extra='\n[[agent]]\nname = "nemesis"\narchetype = "nemesis"\nport = 9210\nengine = "claude-code"\n')
    r = Render(load(p), "all")
    assert {"semgrep.dev", "osv-vulnerabilities.storage.googleapis.com"} < set(r.allowed_domains("nemesis-egress-proxy"))
    model, runner = pod_specs(r.files())["nemesis"]["containers"]
    assert env(model)["ERGON_STORE"] == "/data/fates/nemesis" and mounts(model)["/data/fates/nemesis/nemesis.toml"]
    assert env(runner)["ERGON_HOME"] == "/data" and env(runner)["ERGON_SET"] == "fates"


# -- the store and hosts in dispatch.yaml ----------------------------------------------------

@pytest.mark.parametrize("spec,says", [
    *(({"store": {"name": n}}, "ergon's own folders") for n in ("cabal", "homes", "secrets", "judge", "../x", "")),
    ({"store": {"name": "scans", "config": "../cabal/token"}}, "file name"),
    ({"prepare": {**SPEC["prepare"], "hosts": ["*.example.com"]}}, "host names"),
    ({"prepare": {**SPEC["prepare"], "hosts": ["https://example.com"]}}, "host names"),
    ({"collect": {**SPEC["collect"], "hosts": ["example.com"]}}, "unknown key 'hosts'"),
])
def test_a_store_or_host_that_reaches_too_far_is_refused(tmp_path, spec, says):
    with pytest.raises(dispatch.Refused, match=says):
        dispatch.load(folder(tmp_path, **spec))


def test_every_folder_ergon_keeps_in_a_set_is_reserved():
    """A store is mounted into the agent's pod, so one named after cabal's home would hand it cabal's login."""
    import re
    from pathlib import Path
    import ergon
    text = "".join(f.read_text() for f in Path(ergon.__file__).parent.glob("*.py"))
    names = {n for n in re.findall(r"""\.root / "([a-z-]+)["/]""", text)} - {"nemesis"}
    assert {"cabal", "homes", "judge", "secrets", "workspaces"} <= names <= set(OWN)


# -- ergon dispatch --rendered ------------------------------------------------------------------

def test_dispatch_reaches_a_rendered_set_through_cabals_pod(tmp_path, release, home, monkeypatch, capsys):
    calls = []

    def run(self, *args, **_):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"task-1\n", b"")
    monkeypatch.setattr(k8s_apply.Kubectl, "run", run)
    p = str(looker_set(tmp_path, release))
    assert main(["dispatch", "looker", "--rendered", p, "--target", "repo:acme/app"]) == 0
    (args,) = calls
    assert args[:4] == ("-n", "fates", "exec", "deploy/cabal") and "CABAL_HOME=/data/fates/cabal" in args
    record = json.loads(args[args.index("--metadata") + 1])[dispatch.METADATA_KEY]
    assert (record["agent"], record["target"]) == ("looker", "repo:acme/app")
    assert capsys.readouterr().out == "task-1\n"
    for bad in (["looker", "--target", "set:fates"], ["nobody", "--target", "repo:a/b"], ["prudence", "--target", "repo:a/b"],
                ["looker", "--target", "repo:a/b", "--prepare-only"]):
        assert main(["dispatch", *bad, "--rendered", p]) == EX_CONFIG
    assert len(calls) == 1
