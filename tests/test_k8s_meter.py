"""`ergon render` with `[cabal] meter = true`: each seat's model calls go through cabal's token meter
(the rest of ergon issue 45), so a budget start_work sends holds in a rendered set too."""
import base64
import hashlib
import json
import re
import os
import subprocess
import tomllib

import pytest
import yaml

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


def render_all(tmp_path, release, engine="pi", extra="", api_base=GATEWAY, profile="all", meter=True, ssh_key=""):
    from ergon.cli import main
    import yaml
    if engine == "claude-code":
        p = claude_wright(tmp_path, release, ssh_key="")
    else:
        p = wright_set(tmp_path, release, engine=engine, ssh_key=ssh_key)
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


class Running(FakeKubectl):
    """A running set that keeps state like a cluster: each Secret's value (`values`), the
    generations ConfigMap, and each Deployment's live generations annotation. A diff shows a
    change when a Deployment's stamp differs from the live one; applying it rolls that
    Deployment (recorded in `rolled`), and a rolled cabal forgets its drain."""

    def __init__(self, *a, values=None, gens=None, live=None, fail_deploy=False, awaiting=None, **kw):
        super().__init__(*a, **kw)
        self.fail_deploy = fail_deploy  # an apply of a Deployment fails: a run stopped before its roll
        self.awaiting: dict[str, str] = dict(awaiting or {})  # the ConfigMap's "<secret>.awaiting" entries
        self.versions: dict[str, int] = {}  # each Secret's resourceVersion, raised when it's written
        self.cm_version, self.cm_writes = 1, 0
        self.values = dict(values or {})
        self.gens = dict(gens or {})
        self.live = dict(live or {})
        self.rolled: list[str] = []

    def run(self, *args, stdin=None, check=False):
        r = super().run(*args, stdin=stdin, check=check)
        if args[:1] in (("create",), ("replace",)) and r.returncode != 0:
            return subprocess.CompletedProcess(args, r.returncode, b"", r.stdout)  # kubectl's error is on stderr
        return r

    @staticmethod
    def _stamps(stdin):
        out = {}
        for d in yaml.safe_load_all(stdin.decode()):
            if d and d["kind"] == "Deployment":
                ann = (d["spec"]["template"].get("metadata") or {}).get("annotations") or {}
                out[d["metadata"]["name"]] = ann.get(k8s_apply.GENS_ANNOTATION, "")
        return out

    def _answer(self, args, stdin):
        a = list(args)
        if any(x.startswith("go-template={{if .data}}{{index .data") for x in a):
            name = a[a.index("get") + 1].removeprefix("secret/")
            v = self.values.get(name)
            return 0, (base64.b64encode(v).decode() if v is not None else "")
        if "jsonpath={.data.key}" in a:
            return 0, "QTFiMl9DMy1kNEU1ZjZHN2g4"  # base64 of a good key
        if "get" in a and a[a.index("get") + 1].startswith("configmap/"):
            if not (self.gens or self.awaiting):
                return 0, ""
            data = {**{k_: str(v) for k_, v in self.gens.items()}, **self.awaiting}
            return 0, json.dumps({"metadata": {"resourceVersion": str(self.cm_version)}, "data": data})
        if "jsonpath={.metadata.resourceVersion}" in a:
            name = a[a.index("get") + 1].removeprefix("secret/")
            return 0, str(self.versions.get(name, 1)) if name in self.secrets or name in self.values else ""
        if a[:1] in (["create"], ["replace"]) and stdin:
            doc = json.loads(stdin)
            assert doc["kind"] == "ConfigMap"
            have = bool(self.gens or self.awaiting)
            if a[0] == "create" and have:
                return 1, "AlreadyExists"
            if a[0] == "replace" and doc["metadata"].get("resourceVersion") != str(self.cm_version):
                return 1, "Conflict: the object has been modified"
            self.cm_writes += 1
            self.cm_version += 1
            self.gens = {k_: int(v) for k_, v in doc["data"].items() if not k_.endswith(k8s_apply.AWAITING)}
            self.awaiting = {k_: v for k_, v in doc["data"].items() if k_.endswith(k8s_apply.AWAITING)}
            return 0, ""
        if "get" in a and any(k8s_apply.GENS_ANNOTATION in x for x in a):
            return 0, self.live.get(a[a.index("get") + 1].removeprefix("deploy/"), "")
        if a[:1] == ["apply"] and stdin and stdin.startswith(b"{"):
            doc = json.loads(stdin)
            if doc["kind"] == "Secret":
                name = doc["metadata"]["name"]
                self.values[name] = base64.b64decode(next(iter(doc["data"].values())))
                self.secrets.add(name)
                self.versions[name] = self.versions.get(name, 1) + 1
        if a[:1] == ["apply"] and stdin and self.fail_deploy and b"kind: Deployment" in stdin:
            return 1, ""
        if a[:1] == ["apply"] and stdin and not stdin.startswith(b"{"):
            for d, stamp in self._stamps(stdin).items():
                if stamp != self.live.get(d, ""):
                    self.live[d] = stamp
                    self.rolled.append(f"deploy/{d}")
                    if d == "cabal":
                        self.held = False
        if a[:1] == ["diff"] and stdin:
            docs = [d for d in yaml.safe_load_all(stdin.decode()) if d]
            if not (docs and all(d["kind"] == "Job" for d in docs)):
                if any(st != self.live.get(d, "") for d, st in self._stamps(stdin).items()):
                    return 1, ""
        return super()._answer(args, stdin)


def apply_running(tmp_path, release, running, have_key, *, tasks=(), drain=False, force=False, diff_rest=0,
                  values=None, gens=None, live=None, source_values=True, awaiting=None, cls=None, ssh_key=""):
    p, _ = render_all(tmp_path, release, ssh_key=ssh_key)
    s = load(p)
    r = Render(s, "all")
    others = {n for n in secret_names(s, r.chosen) if n != "fates-meter-wright" or have_key}
    have = {n: v for n, (_, v) in k8s_apply.secret_values(s, r).items() if v is not None} if source_values else {}
    k = (cls or Running)(exists="cabal" in running, secrets=others | {f"deploy/{d}" for d in running if d != "cabal"},
                         tasks=tasks, diff_rest=diff_rest, values={**have, **(values or {})}, gens=gens, live=live,
                         awaiting=awaiting)
    try:
        rc = k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False, drain=drain, force=force)
    except k8s_apply.ApplyError as e:
        rc = e
    return rc, k


def restarted(k):
    """What rolled for a new value: a Deployment whose generations stamp changed."""
    return k.rolled


def made_key(k):
    return any(a[:1] == ("apply",) and stdin and b'"fates-meter-wright"' in stdin for a, stdin in k.calls)


RUNNING = ["cabal", "wright", "prudence"]
TASK = [{"task_id": "t1", "target_agent": "wright", "state": "working"}]


def test_apply_restarts_cabal_and_the_seat_when_it_makes_a_key_for_a_running_set(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=False)
    assert rc == 0 and made_key(k) and restarted(k) == ["deploy/cabal", "deploy/wright"]
    assert k.gens == {"fates-meter-wright": 1}


def test_apply_restarts_nothing_when_every_key_is_there(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True)
    assert rc == 0 and restarted(k) == [] and k.gens == {}


def test_apply_restarts_nothing_on_a_first_install(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, [], have_key=False)
    assert rc == 0 and k.gens == {}
    assert all(st == "" for st in k.live.values())  # nothing stamped on a fresh set


def test_a_missing_key_with_a_task_running_is_refused_and_writes_nothing(tmp_path, release, home, capsys):
    e, k = apply_running(tmp_path, release, RUNNING, have_key=False, tasks=TASK)
    assert isinstance(e, k8s_apply.ApplyError) and e.code == 75
    assert "deploy/wright restarts: ergon makes meter key fates-meter-wright" in str(e) and "deploy/cabal restarts" in str(e)
    assert restarted(k) == [] and not made_key(k) and k.applied() == [] and k.gens == {}


def test_a_missing_key_with_drain_waits_then_restarts_and_drains_cabal_again(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=False, tasks=TASK, drain=True)
    calls = [a for a, _ in k.calls]
    assert rc == 0 and restarted(k) == ["deploy/cabal", "deploy/wright"]
    waited = next(i for i, a in enumerate(calls) if "--wait" in a)
    first_apply = next(i for i, a in enumerate(calls) if a[:1] == ("apply",))
    assert waited < first_apply
    redrain = next(i for i, a in enumerate(calls) if i > waited and "cbl" in a and "drain" in a and "--deadline" in a)
    cancel = next(i for i, a in enumerate(calls) if "--cancel" in a)
    assert redrain < cancel and k.held is False  # drained again after cabal rolled, ended at the end


def test_a_missing_key_with_force_restarts_without_asking(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=False, tasks=TASK, force=True)
    assert rc == 0 and restarted(k) == ["deploy/cabal", "deploy/wright"]
    assert not any("cbl" in a and "tasks" in a for a, _ in k.calls)


def test_a_deployment_its_file_rolls_too_rolls_once(tmp_path, release, home):
    # cabal's file changes as well as its key: one apply of the stamped file, one roll. The drain
    # holds until the seats are in.
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=False, tasks=TASK, drain=True, diff_rest=1)
    calls = [a for a, _ in k.calls]
    assert rc == 0 and restarted(k).count("deploy/cabal") == 1 and restarted(k).count("deploy/wright") == 1
    seat = next(i for i, (a, st) in enumerate(k.calls) if a[:1] == ("apply",) and st and b"\n  name: wright\n" in st)
    assert not any("--cancel" in a for a in calls[:seat])
    assert any("cbl" in a and "--deadline" in a and "--wait" not in a for a in calls[:seat])


def test_a_changed_source_value_restarts_its_readers_and_an_unchanged_one_nothing(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, values={"fates-model-gateway": b"old-key"})
    assert rc == 0 and k.gens == {"fates-model-gateway": 1}
    assert "deploy/wright" in restarted(k) and "deploy/cabal" not in restarted(k)  # wright reads the model key
    assert k.values["fates-model-gateway"] != b"old-key"
    # Same value again: nothing raised, nothing rolls.
    again = Running(exists=True, secrets=k.secrets, values=k.values, gens=k.gens, live=k.live)
    p = next(tmp_path.glob("*.toml"))
    assert k8s_apply.apply(load(p), "all", tmp_path / "out", kubectl=again, wait=False) == 0
    assert again.rolled == [] and again.gens == k.gens


def test_a_restart_owed_from_a_refused_run_happens_on_the_next(tmp_path, release, home):
    # An earlier run raised the generation and wrote the value, then stopped before the roll (or
    # the helper stored the token and apply was refused). The values compare equal now, but the
    # live stamp lags the ConfigMap, so the readers roll.
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, gens={"fates-model-gateway": 3},
                          live={"wright": "fates-model-gateway=2"})
    assert rc == 0 and "deploy/wright" in restarted(k) and k.gens == {"fates-model-gateway": 3}
    assert k.live["wright"] == "fates-model-gateway=3"


def test_an_owed_restart_with_a_task_running_is_refused(tmp_path, release, home):
    e, k = apply_running(tmp_path, release, RUNNING, have_key=True, tasks=TASK, gens={"fates-model-gateway": 3},
                         live={"wright": "fates-model-gateway=2"})
    assert isinstance(e, k8s_apply.ApplyError) and e.code == 75
    assert "changed in an earlier run" in str(e) and restarted(k) == []


def test_a_value_is_never_printed(tmp_path, release, home, capsys):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, values={"fates-model-gateway": b"old-SENTINEL-1"})
    out = capsys.readouterr()
    assert rc == 0 and "SENTINEL" not in out.out + out.err
    src = next(v for n, v in k.values.items() if n == "fates-model-gateway")
    assert src.decode() not in out.out + out.err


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
            k8s_apply.check_meter_keys(k, s, r)  # apply runs it before anything is written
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


def running_set(tmp_path, release, secrets_, **kw):
    """A Running cluster for the set render_all writes, its sourced Secrets holding their sources."""
    p, _ = render_all(tmp_path, release)
    s = load(p)
    r = Render(s, "all")
    have = {n: v for n, (_, v) in k8s_apply.secret_values(s, r).items() if v is not None}
    return s, Running(exists=True, secrets=secrets_(s, r), values=have, **kw)


def test_a_bad_key_refuses_the_whole_apply_before_any_key_is_made(tmp_path, release, home):
    # Two keys missing and one bad: 78, and nothing written, so no key is made without its restart.
    keep = {"fates-meter-constance", "fates-meter-temperance"}

    class OneBad(Running):
        def _answer(self, args, stdin):
            if "jsonpath={.data.key}" in args and "secret/fates-meter-temperance" in args:
                return 0, "c2hvcnQ="  # "short"
            return super()._answer(args, stdin)

    p, _ = render_all(tmp_path, release)
    s = load(p)
    r = Render(s, "all")
    others = {n for n in secret_names(s, r.chosen) if "-meter-" not in n} | keep
    k = OneBad(secrets=others | {"deploy/wright", "deploy/prudence"})
    with pytest.raises(k8s_apply.ApplyError) as e:
        k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False)
    assert e.value.code == 78 and "fates-meter-temperance" in str(e.value) and "Nothing was changed" in str(e.value)
    assert k.applied() == [] and not any(a[:1] == ("apply",) for a, _ in k.calls)


def test_a_key_made_on_a_first_install_carries_no_debt(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, [], have_key=False)
    assert rc == 0 and k.gens == {}


def test_a_run_stopped_between_the_key_and_the_restart_is_finished_by_the_next(tmp_path, release, home):
    s, k = running_set(tmp_path, release,
                       lambda s, r: {n for n in secret_names(s, r.chosen) if n != "fates-meter-wright"}
                       | {"deploy/wright", "deploy/prudence"}, fail_deploy=True)
    with pytest.raises(k8s_apply.ApplyError):
        k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False)
    # The key was made and its generation raised first, but nothing rolled: a restart is owed.
    assert "fates-meter-wright" in k.secrets and k.gens == {"fates-meter-wright": 1} and k.rolled == []
    # The next apply: the key is there and the files are unchanged, but the readers' stamps lag,
    # so it is guarded like any change...
    k.calls.clear()
    k.fail_deploy, k.tasks = False, [{"task_id": "t1", "target_agent": "wright", "state": "working"}]
    with pytest.raises(k8s_apply.ApplyError) as e:
        k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False)
    assert e.value.code == 75 and "changed in an earlier run that didn't restart it" in str(e.value)
    assert k.rolled == []
    # ...and once the task is done both roll, and a third apply rolls nothing.
    k.calls.clear()
    k.tasks = []
    assert k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False) == 0
    assert k.rolled == ["deploy/cabal", "deploy/wright"] and k.gens == {"fates-meter-wright": 1}
    k.calls.clear()
    k.rolled = []
    assert k8s_apply.apply(s, "all", tmp_path / "out", kubectl=k, wait=False) == 0 and k.rolled == []


def test_a_token_sero_hasnt_delivered_yet_restarts_nothing_until_it_has(tmp_path, release, home, capsys):
    # The helper raised fates-github to 2 and stored the token through sero while the Secret was at
    # resourceVersion 1. External Secrets hasn't changed it, so cabal must not restart on the old value.
    live = {"cabal": "fates-github=1"}
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, gens={"fates-github": 2}, live=live,
                          awaiting={"fates-github.awaiting": "1:1"})
    assert rc == 0 and restarted(k) == [] and k.live["cabal"] == "fates-github=1"
    assert "fates-github: its new value hasn't reached the cluster yet" in capsys.readouterr().out
    # Once the Secret changes, the next apply rolls cabal onto it.
    k.versions["fates-github"] = 2
    k.calls.clear()
    p = next(tmp_path.glob("*.toml"))
    assert k8s_apply.apply(load(p), "all", tmp_path / "out", kubectl=k, wait=False) == 0
    assert restarted(k) == ["deploy/cabal"] and k.live["cabal"] == "fates-github=2"


def test_the_helper_waiting_again_on_the_same_secret_keeps_the_older_value_generation(tmp_path, release, home):
    k = Running(gens={"fates-github": 2}, awaiting={"fates-github.awaiting": "1:1"})
    assert k8s_apply.bump_gens(k, "fates", "fates-secret-generations", ["fates-github"], {"fates-github": "1"}) \
        == {"fates-github": 3}
    assert k.awaiting == {"fates-github.awaiting": "1:1"}  # the Secret still holds generation 1's value
    # A raise apply writes the value for itself drops the wait.
    k8s_apply.bump_gens(k, "fates", "fates-secret-generations", ["fates-github"])
    assert k.awaiting == {} and k.gens == {"fates-github": 4}


def test_two_runs_raising_at_once_lose_no_raise(tmp_path, release, home):
    class Raced(Running):
        """Another run writes the ConfigMap between this run's read and its write, once."""
        raced = False

        def _answer(self, args, stdin):
            if args[:1] in (("create",), ("replace",)) and not self.raced:
                self.raced = True
                self.gens = {**self.gens, "fates-model-gateway": self.gens.get("fates-model-gateway", 0) + 1,
                             "fates-github": 1}
                self.cm_version += 1
            return super()._answer(args, stdin)
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, values={"fates-model-gateway": b"old-key"},
                          gens={"fates-model-gateway": 1}, live={"wright": "fates-model-gateway=1"}, cls=Raced)
    assert rc == 0 and k.raced and k.cm_writes == 1
    assert k.gens == {"fates-model-gateway": 3, "fates-github": 1}  # theirs and ours
    assert "fates-model-gateway=3" in k.live["wright"]  # stamped from what was written, not what was read


def test_a_seat_running_without_cabal_still_restarts_for_a_new_key(tmp_path, release, home, capsys):
    rc, k = apply_running(tmp_path, release, ["wright"], have_key=True, values={"fates-model-gateway": b"old-key"})
    # cabal isn't running, so nothing else was before: every other seat starts on the new key.
    assert rc == 0 and k.gens == {"fates-model-gateway": 1} and "deploy/wright" in restarted(k)
    assert "deploy/wright restarts: secret fates-model-gateway gets a new value" in capsys.readouterr().out


def test_a_value_that_differs_only_by_a_trailing_newline_is_unchanged(tmp_path, release, home, capsys):
    p, _ = render_all(tmp_path, release)
    s = load(p)
    source = dict(k8s_apply.secret_values(s, Render(s, "all")))["fates-model-gateway"][1]
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, values={"fates-model-gateway": source + b"\n"})
    assert rc == 0 and k.gens == {} and restarted(k) == []
    assert "secret fates-model-gateway: unchanged" in capsys.readouterr().out


def test_a_replaced_push_key_restarts_the_wright_that_copied_it(tmp_path, release, home):
    from ergon.state import StateDir
    StateDir("fates").ensure()
    StateDir("fates").write_secret("wright-key", "-----BEGIN OPENSSH PRIVATE KEY-----\nnew\n")
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, values={"fates-ssh-wright": b"old-key"},
                          ssh_key='ssh_key = "wright-key"')
    assert rc == 0 and k.gens == {"fates-ssh-wright": 1} and restarted(k) == ["deploy/wright"]


def test_an_awaited_value_that_arrived_is_forgotten_once_its_readers_are_stamped(tmp_path, release, home):
    rc, k = apply_running(tmp_path, release, RUNNING, have_key=True, gens={"fates-github": 2},
                          live={"cabal": "fates-github=1"}, awaiting={"fates-github.awaiting": "0:1"})
    # The Secret's version (1) isn't the one recorded (0): the value came, so cabal rolls and the wait goes.
    assert rc == 0 and restarted(k) == ["deploy/cabal"] and k.awaiting == {} and k.gens == {"fates-github": 2}
