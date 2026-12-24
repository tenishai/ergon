"""`ergon render` with `[cabal] meter = true`: each seat's model calls go through cabal's token meter
(the rest of ergon issue 45), so a budget start_work sends holds in a rendered set too."""
import hashlib
import json
import re
import os
import subprocess
import tomllib

import pytest

from ergon import k8s_apply
from ergon.config import load
from ergon.k8s import BUNDLE_MOUNT, METER_KEY_MARK, Render, secret_names

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import by_kind, pod_specs
from test_k8s_apply import FakeKubectl
from test_k8s_wright import claude_wright, render as render_wright, wright_set

CABAL_URL = "http://cabal.fates.svc.cluster.local:7400"


def metered(path, extra=""):
    text = path.read_text()
    assert text.count("[cabal]\nport = 7400\n") == 1
    path.write_text(text.replace("[cabal]\nport = 7400\n", f"[cabal]\nport = 7400\nmeter = true\n{extra}"))
    return path


GATEWAY = "http://192.0.2.15:4000/v1"


def render_all(tmp_path, release, engine="pi", extra="", api_base=GATEWAY, profile="all", meter=True):
    from ergon.cli import main
    import yaml
    if engine == "claude-code":
        p = claude_wright(tmp_path, release, ssh_key="")
    else:
        p = wright_set(tmp_path, release, engine=engine, ssh_key="")
    if meter:
        metered(p, extra)
    text = p.read_text()
    assert GATEWAY in text
    p.write_text(text.replace(GATEWAY, api_base))
    out = tmp_path / "out"
    assert main(["render", str(p), "-o", str(out), "--profile", profile]) == 0
    return p, {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}


def env_of(spec):
    return [e for c in spec["containers"] for e in c.get("env", [])]


def test_without_the_meter_nothing_changes(tmp_path, release, home):
    _, files = render_wright(tmp_path, release, profile="all", ssh_key="")
    cabal = pod_specs(files)["cabal"]["containers"][0]
    assert "meter" not in cabal["command"][-1]
    assert not any(e["name"] == "ERGON_METER_KEY" for spec in pod_specs(files).values() for e in env_of(spec))


def test_every_seat_with_a_model_reaches_its_model_through_cabals_meter(tmp_path, release, home):
    _, files = render_all(tmp_path, release)
    specs = pod_specs(files)
    for seat in ("constance", "temperance", "prudence"):
        env = env_of(specs[seat])
        assert env[0] == {"name": "ERGON_METER_KEY",
                          "valueFrom": {"secretKeyRef": {"name": f"fates-meter-{seat}", "key": "key"}}}
        by = {e["name"]: e.get("value") for e in env}
        assert by["OPENAI_API_BASE"] == by["ERGON_MODEL_API_BASE"] == f"{CABAL_URL}/meter/$(ERGON_METER_KEY)"


def test_a_pi_wright_fills_its_key_into_models_json_at_start(tmp_path, release, home):
    _, files = render_all(tmp_path, release)
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-bundle-wright"]
    assert json.loads(cm["data"]["models.json"])["providers"]["gateway"]["baseUrl"] == \
        f"{CABAL_URL}/meter/{METER_KEY_MARK}"
    cmd = pod_specs(files)["wright"]["containers"][0]["command"][-1]
    # The key goes to sed on stdin (printf is the shell's builtin), never in an argument.
    (step,) = re.findall(r"\(umask 077 && printf .*?/pi-agent/models\.json\)", cmd)
    assert "sed -f -" in step and "$ERGON_METER_KEY" not in step.split("|", 3)[-1].split("sed", 1)[1]
    src = tmp_path / "mount"
    src.mkdir()
    (src / "models.json").write_text(cm["data"]["models.json"])
    home_dir = re.search(r"> (\S+)/pi-agent/models\.json", step)[1]
    (tmp_path / "home" / "pi-agent").mkdir(parents=True)
    script = step.replace(BUNDLE_MOUNT, str(src)).replace(home_dir, str(tmp_path / "home"))
    key = "Ab1_c2-D3e4F5g6H7i8J9"
    subprocess.run(["sh", "-c", script], env={**os.environ, "ERGON_METER_KEY": key}, check=True)
    filled = tmp_path / "home" / "pi-agent" / "models.json"
    assert json.loads(filled.read_text())["providers"]["gateway"]["baseUrl"] == f"{CABAL_URL}/meter/{key}"
    assert filled.stat().st_mode & 0o077 == 0


def test_a_claude_code_seat_sends_its_calls_through_the_meter(tmp_path, release, home):
    _, files = render_all(tmp_path, release, engine="claude-code")
    by = {e["name"]: e.get("value") for e in env_of(pod_specs(files)["wright"])}
    assert by["ANTHROPIC_BASE_URL"] == f"{CABAL_URL}/meter/$(ERGON_METER_KEY)"
    assert "ANTHROPIC_API_KEY" not in by


def test_cabal_reaches_the_gateway_and_for_claude_code_the_claude_api(tmp_path, release, home):
    _, files = render_all(tmp_path, release)
    rules = {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}["cabal-egress"]["spec"]["egress"]
    assert {"to": [{"ipBlock": {"cidr": "192.0.2.15/32"}}], "ports": [{"port": 4000}]} in rules
    env = {e["name"]: e.get("value") for e in env_of(pod_specs(files)["cabal"])}
    assert env["HTTPS_PROXY"].startswith("http://egress-proxy.")  # GitHub only: no Claude Code seat
    (tmp_path / "cc").mkdir()
    _, files = render_all(tmp_path / "cc", release, engine="claude-code")
    env = {e["name"]: e.get("value") for e in env_of(pod_specs(files)["cabal"])}
    assert env["HTTPS_PROXY"].startswith("http://egress-proxy-github-claude.")


def test_apply_makes_each_meter_key_once(tmp_path, release, home, capsys):
    p, _ = render_all(tmp_path, release)
    s = load(p)
    r = Render(s, "all")
    names = [n for n in secret_names(s, r.chosen) if "-meter-" in n]
    assert sorted(names) == ["fates-meter-constance", "fates-meter-prudence", "fates-meter-temperance",
                             "fates-meter-wright"]
    others = set(secret_names(s, r.chosen)) - set(names)
    k = FakeKubectl(secrets=others)
    k8s_apply.apply_secrets(k, s, r)
    made = {json.loads(i)["metadata"]["name"]: json.loads(i)["data"]["key"] for a, i in k.calls
            if a[:3] == ("apply", "-f", "-") and i and b'"Secret"' in i}
    assert set(names) <= set(made) and len(set(made[n] for n in names)) == len(names)
    class Holding(FakeKubectl):
        def _answer(self, args, stdin):
            if "jsonpath={.data.key}" in args:
                return 0, "QTFiMl9DMy1kNEU1ZjZHN2g4"  # base64 of a good key
            return super()._answer(args, stdin)

    k = Holding(secrets=others | {"fates-meter-wright"})
    k8s_apply.apply_secrets(k, s, r)
    assert "kept (a meter key is never replaced)" in capsys.readouterr().out


def run_cabal_start(tmp_path, files):
    """Run cabal's whole start command as rendered, with /config and cabal's home moved under
    tmp_path and a stand-in `cbl` on PATH, twice (a restart). Returns the identity.toml it left
    and the arguments `cbl` got."""
    cabal = pod_specs(files)["cabal"]["containers"][0]
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-config"]
    keys = {e["name"]: e["valueFrom"]["secretKeyRef"]["name"] for e in cabal["env"]
            if e["name"].startswith("CABAL_METER_KEY_")}
    config, home_dir, bin_dir = tmp_path / "config", tmp_path / "cabal-home", tmp_path / "bin"
    for d in (config, bin_dir):
        d.mkdir()
    (config / "identity.toml").write_text(cm["data"]["identity.toml"])
    (bin_dir / "cbl").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/cbl-args\n')
    (bin_dir / "cbl").chmod(0o755)
    cmd = cabal["command"][-1]
    assert cmd.count("/data/fates/cabal") >= 4 and cmd.count("/config/identity.toml") == 1
    script = cmd.replace("/data/fates/cabal", str(home_dir)).replace("/config/identity.toml", str(config / "identity.toml"))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           **{var: f"key-of-{secret}" for var, secret in keys.items()}}
    for _ in range(2):
        subprocess.run(cabal["command"][:-1] + [script], env=env, check=True)
    return (home_dir / "identity.toml").read_text(), (tmp_path / "cbl-args").read_text().split("\n"), keys


def test_cabals_start_writes_each_seats_key_hash_and_upstream(tmp_path, release, home):
    """Run cabal's whole start command as written, and read the identity.toml it leaves."""
    _, files = render_all(tmp_path, release, extra="meter_task_budget = 100000\n")
    text, args, keys = run_cabal_start(tmp_path, files)
    assert len(keys) == 4
    assert args[:3] == ["daemon", "up", "--host"] and args[args.index("--config") + 1].endswith("cabal-home/identity.toml")
    meter = tomllib.loads(text)["meter"]
    assert text.count("[meter.agents.") == 4  # a restart starts from the ConfigMap again
    assert meter["enabled"] is True and meter["task_budget"] == 100000
    for seat in ("constance", "temperance", "prudence", "wright"):
        got = meter["agents"][seat]
        assert got["key_sha256"] == hashlib.sha256(f"key-of-fates-meter-{seat}".encode()).hexdigest()
        assert got["upstream"] == GATEWAY
    assert "key-of-" not in text


def test_one_profiles_cabal_meters_only_that_profiles_seats(tmp_path, release, home):
    _, files = render_all(tmp_path, release, profile="fates")
    text, _, keys = run_cabal_start(tmp_path, files)
    assert sorted(keys.values()) == ["fates-meter-constance", "fates-meter-prudence", "fates-meter-temperance"]
    assert set(tomllib.loads(text)["meter"]["agents"]) == {"constance", "temperance", "prudence"}


def egress_of(files, name):
    return {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}[f"{name}-egress"]["spec"]["egress"]


def test_a_metered_seat_has_no_direct_way_to_its_gateway(tmp_path, release, home):
    direct = {"to": [{"ipBlock": {"cidr": "192.0.2.15/32"}}], "ports": [{"port": 4000}]}
    _, files = render_all(tmp_path, release)
    for seat in ("constance", "temperance", "prudence", "wright"):
        assert direct not in egress_of(files, seat)
    assert direct in egress_of(files, "cabal")
    (tmp_path / "plain").mkdir()
    _, files = render_all(tmp_path / "plain", release, meter=False)
    for seat in ("constance", "temperance", "prudence", "wright"):
        assert direct in egress_of(files, seat)
    assert direct not in egress_of(files, "cabal")


def test_an_unmetered_ip_gateway_set_keeps_its_no_proxy(tmp_path, release, home):
    """The value before the meter was rendered: an IP gateway once, so an upgrade rolls nothing."""
    _, files = render_all(tmp_path, release, meter=False)
    for client in ("cabal", "wright"):
        env = {e["name"]: e.get("value") for e in env_of(pod_specs(files)[client])}
        assert env["NO_PROXY"] == ".svc,.cluster.local,localhost,127.0.0.1,192.0.2.15"


def apply_running(tmp_path, release, running, have_key):
    p, _ = render_all(tmp_path, release)
    s = load(p)
    r = Render(s, "all")
    others = {n for n in secret_names(s, r.chosen) if n != "fates-meter-wright" or have_key}
    class Holding(FakeKubectl):
        def _answer(self, args, stdin):
            if "jsonpath={.data.key}" in args:
                return 0, "QTFiMl9DMy1kNEU1ZjZHN2g4"  # base64 of a good key
            return super()._answer(args, stdin)
    k = Holding(exists="cabal" in running, secrets=others | {f"deploy/{d}" for d in running if d != "cabal"})
    assert k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False) == 0
    return [a[-1] for a, _ in k.calls if a[2:4] == ("rollout", "restart")]


def test_apply_restarts_cabal_and_the_seat_when_it_makes_a_key_for_a_running_set(tmp_path, release, home):
    assert apply_running(tmp_path, release, ["cabal", "wright", "prudence"], have_key=False) == \
        ["deploy/cabal", "deploy/wright"]


def test_apply_restarts_nothing_when_every_key_is_there(tmp_path, release, home):
    assert apply_running(tmp_path, release, ["cabal", "wright", "prudence"], have_key=True) == []


def test_apply_restarts_nothing_on_a_first_install(tmp_path, release, home):
    assert apply_running(tmp_path, release, [], have_key=False) == []


def test_a_named_gateway_is_in_no_proxy(tmp_path, release, home, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a: [(0, 0, 0, "", ("192.0.2.16", port))])
    _, files = render_all(tmp_path, release, api_base="http://gw.example.test:4000/v1")
    for client in ("cabal", "wright"):
        env = {e["name"]: e.get("value") for e in env_of(pod_specs(files)[client])}
        assert {"gw.example.test", "192.0.2.16"} <= set(env["NO_PROXY"].split(",")) and env["no_proxy"] == env["NO_PROXY"]
    assert {"to": [{"ipBlock": {"cidr": "192.0.2.16/32"}}], "ports": [{"port": 4000}]} in egress_of(files, "cabal")


def test_a_gateway_service_is_reached_by_its_namespace(tmp_path, release, home, monkeypatch):
    import socket
    def no_lookup(*a):
        raise AssertionError("a Service address isn't resolved")
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    rule = {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ergon-setup"}}}],
            "ports": [{"port": 9099}]}
    _, files = render_all(tmp_path, release, api_base="http://box-model.ergon-setup.svc.cluster.local:9099/v1")
    assert rule in egress_of(files, "cabal") and rule not in egress_of(files, "wright")
    (tmp_path / "plain").mkdir()
    _, files = render_all(tmp_path / "plain", release, meter=False,
                          api_base="http://box-model.ergon-setup.svc:9099/v1")
    assert rule in egress_of(files, "wright")


@pytest.mark.parametrize("api_base, match", [
    ("http://box-model.ergon-setup.svc.cluster.local/v1", "write its port"),
    ("http://box-model.fates.svc.cluster.local:9099/v1", "own namespace"),
])
def test_a_gateway_service_needs_a_port_and_another_namespace(tmp_path, release, home, api_base, match):
    from ergon.config import ConfigError
    p = metered(wright_set(tmp_path, release, ssh_key=""))
    p.write_text(p.read_text().replace(GATEWAY, api_base))
    with pytest.raises(ConfigError, match=match):
        Render(load(p), "all")


@pytest.mark.parametrize("value, ok", [
    ("A1b2_C3-d4E5f6G7h8", True), ("bad|key&with\\stuff!!", False), ("short", False), ("", False)])
def test_apply_refuses_a_meter_key_a_seat_cant_use(tmp_path, release, home, capsys, value, ok):
    import base64
    p, _ = render_all(tmp_path, release)
    s = load(p)
    r = Render(s, "all")
    names = [n for n in secret_names(s, r.chosen) if "-meter-" in n]

    class Holding(FakeKubectl):
        def _answer(self, args, stdin):
            if "jsonpath={.data.key}" in args:
                return 0, base64.b64encode(value.encode()).decode()
            return super()._answer(args, stdin)

    k = Holding(secrets=set(secret_names(s, r.chosen)))
    if ok:
        k8s_apply.apply_secrets(k, s, r)
        assert capsys.readouterr().out.count("kept (a meter key is never replaced)") == len(names)
    else:
        with pytest.raises(k8s_apply.ApplyError, match="holds no meter key of 16 to 256") as e:
            k8s_apply.apply_secrets(k, s, r)
        assert e.value.code == 78 and (not value or value not in str(e.value))


def test_a_claude_code_seats_upstream_is_the_claude_api(tmp_path, release, home):
    p, _ = render_all(tmp_path, release, engine="claude-code")
    r = Render(load(p), "all")
    (wright,) = [a for a in r.metered_seats() if a.name == "wright"]
    assert r.meter_upstream(wright) == "https://api.anthropic.com"


@pytest.mark.parametrize("profile", ["fates", "wrights"])
def test_only_the_chosen_seats_are_metered(tmp_path, release, home, profile):
    p, _ = render_all(tmp_path, release)
    r = Render(load(p), profile)
    assert {a.name for a in r.metered_seats()} == {a.name for a in r.chosen}
