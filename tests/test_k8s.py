"""`ergon render`: a set as Kubernetes manifests (ergon render design, step 3).

The set is the step-2 shape that passed on the scratch bento: three Fates on the gateway,
Prudence posting, and their runners in pods.
"""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ergon import EX_CONFIG, fates
from ergon.cli import main
from ergon.config import ConfigError, load
from ergon.k8s import NOT_INTERNET, Render, runner_pod, write
from ergon.state import StateDir

from test_fates import home, release  # noqa: F401  (fixtures)

IMAGE = "ghcr.io/tenishai/ergon:0.2.0"
RUNNER_POD = runner_pod("prudence")
KEY_MARK = "sk-MARKER-model-key-never-rendered"


def set_file(tmp_path, release, deploy=f'image = "{IMAGE}"\napi_server = "172.17.0.7:6443"', runner='"pod"', engine="litellm", extra="",
             model='model = "gateway/claude-sonnet-5.5"', seats=("constance", "temperance", "prudence")):
    key = tmp_path / "gateway.key"
    key.write_text(KEY_MARK + "\n")
    p = tmp_path / "fates.toml"
    agents = "".join(f"""
[[agent]]
name = "{seat}"
fate = "{seat}"
port = {port}
group = "fates"
engine = "{engine}"
{model}
""" for seat, port in (("constance", 9201), ("temperance", 9202), ("prudence", 9203)) if seat in seats)
    # A Fate on a gateway names its model here, not only in its [[agent]] table (ergon issue 100).
    routes = ", ".join(f'{s} = "openai/claude-sonnet-5.5"' for s in seats)
    models = f"models = {{ {routes} }}" if engine == "litellm" and "models =" not in extra else ""
    p.write_text(f"""
[set]
name = "fates"
[deploy]
{deploy}
[models.gateway]
api_base = "http://192.0.2.15:4000/v1"
key_file = "{key}"
[cabal]
port = 7400
github_token_secret = "gh-token"
[cabal.review]
enabled = true
label = "ready-for-review"
[fates]
agents = "v0.1.0"
repo = "{release}"
post = true
runner = {runner}
{models}
{extra}
{agents}
""")
    return p


def rendered(tmp_path, release, profile="fates", **kw):
    out = tmp_path / "out"
    assert main(["render", str(set_file(tmp_path, release, **kw)), "-o", str(out), "--profile", profile]) == 0
    return out, {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}


def by_kind(files, kind):
    return [d for docs in files.values() for d in docs if d and d["kind"] == kind]


def pod_specs(files):
    out = {}
    for d in by_kind(files, "Deployment"):
        out[d["metadata"]["name"]] = d["spec"]["template"]["spec"]
    for d in by_kind(files, "Job"):
        out[d["metadata"]["name"]] = d["spec"]["template"]["spec"]
    return out


def test_the_fates_profile_renders_cabal_three_seats_and_the_runner(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    assert sorted(files) == ["00-namespace.yaml", "05-egress.yaml", "10-cabal.yaml", "15-render-job.yaml",
                             "20-seat-constance.yaml", "20-seat-prudence.yaml", "20-seat-temperance.yaml",
                             "25-register-job.yaml", "30-runner.yaml"]
    specs = pod_specs(files)
    assert sorted(specs) == ["cabal", "constance", "egress-proxy", "fates-register", "fates-render", "prudence", "temperance"]
    assert specs.pop("egress-proxy")["securityContext"]["runAsUser"] == 65532  # Smokescreen's own image and user
    for spec in specs.values():
        assert spec["securityContext"]["runAsUser"] == 10001
        assert all(c["image"] == IMAGE for c in spec["containers"])
        assert all("workingDir" not in c for c in spec["containers"])  # knowledge 6843


def test_no_secret_value_is_ever_rendered(tmp_path, release, home):
    StateDir("fates").ensure()
    StateDir("fates").write_secret("gh-token", "ghp_MARKER_github_token_never_rendered")
    out, _ = rendered(tmp_path, release)
    text = "".join(f.read_text() for f in out.glob("*.yaml"))
    assert KEY_MARK not in text and "ghp_MARKER" not in text
    assert "kind: Secret\n" not in text  # named, never written


def test_only_prudence_mounts_the_github_token_and_only_the_fates_have_service_accounts(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    specs = pod_specs(files)
    for name, spec in specs.items():
        mounts_github = any(v.get("secret", {}).get("secretName") == "fates-github" for v in spec["volumes"])
        assert mounts_github == (name == "prudence"), name
        env_github = any(e.get("valueFrom", {}).get("secretKeyRef", {}).get("name") == "fates-github"
                         for c in spec["containers"] for e in c.get("env", []))
        assert env_github == (name in ("cabal", "fates-render")), name  # cabal's watch, the Job's clone
        if name in fates.SEATS:
            assert spec["serviceAccountName"] == name  # its own runner pod (test_each_fate_gets_a_runner_pod...)
        else:
            assert spec["automountServiceAccountToken"] is False
    (prudence,) = specs["prudence"]["containers"]
    mount = next(m for m in prudence["volumeMounts"] if m["name"] == "github")
    assert mount["mountPath"] == "/data/fates/secrets" and mount["readOnly"]


def test_each_seat_takes_the_gateway_key_from_its_secret_and_accepts_only_cabal(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (temperance,) = pod_specs(files)["temperance"]["containers"]
    env = {e["name"]: e for e in temperance["env"]}
    assert env["OPENAI_API_BASE"]["value"] == "http://192.0.2.15:4000/v1"
    assert env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "fates-model-gateway", "key": "key"}
    assert env["ERGON_JWKS_URL"]["value"] == "http://cabal.fates.svc.cluster.local:7400/.well-known/jwks.json"
    assert env["ERGON_AUDIENCE"]["value"] == "ergon-fates-temperance"
    policies = {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}
    rule = policies["temperance-from-cabal"]["spec"]
    assert rule["podSelector"] == {"matchLabels": {"app": "temperance"}}
    assert rule["ingress"] == [{"from": [{"podSelector": {"matchLabels": {"app": "cabal"}}}], "ports": [{"port": 9202}]}]


def test_cabal_listens_on_the_pod_network_with_the_sets_groups(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-config"]
    identity = cm["data"]["identity.toml"]
    assert 'host = "0.0.0.0"' in identity and "port = 7400" in identity
    assert '"fates" = ["constance", "temperance", "prudence"]' in identity
    assert '"label" = "ready-for-review"' in identity
    cabal, _login = pod_specs(files)["cabal"]["containers"]
    env = {e["name"]: e for e in cabal["env"]}
    assert env["CABAL_GITHUB_TOKEN"]["valueFrom"]["secretKeyRef"]["name"] == "fates-github"
    assert env["CABAL_MASTER_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "fates-cabal", "key": "master-key"}


def test_the_runner_pod_template_and_the_admission_policy_agree(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (client,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-runner-client-prudence"]
    pod = json.loads(client["data"]["pod.json"])
    assert pod["metadata"]["name"] == RUNNER_POD
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["securityContext"]["runAsUser"] == 10002  # the image's runner user, not the seats' 10001
    assert pod["spec"]["containers"][0]["image"] == IMAGE
    assert json.loads(client["data"]["client.json"]) == {"namespace": "fates-runners", "kubectl": "kubectl"}
    (vap,) = by_kind(files, "ValidatingAdmissionPolicy")
    rules = [v["expression"] for v in vap["spec"]["validations"]]
    assert f"object.spec.containers[0].image == '{IMAGE}'" in " ".join(rules)
    # Every security setting pod.json makes has a rule that names it, so a rule gutted to `true`
    # (or dropped) fails here. Prudence, round 3: the old check passed with two rules gutted.
    spec, (container,) = pod["spec"], pod["spec"]["containers"]
    held = {"runtimeClassName": spec["runtimeClassName"] == "gvisor",
            "automountServiceAccountToken": spec["automountServiceAccountToken"] is False,
            "runAsUser": spec["securityContext"]["runAsUser"] == 10002,
            "runAsNonRoot": spec["securityContext"]["runAsNonRoot"],
            "runAsGroup": spec["securityContext"]["runAsGroup"] == 10002,
            "fsGroup": spec["securityContext"]["fsGroup"] == 10002,
            "seccompProfile": spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"},
            "activeDeadlineSeconds": spec["activeDeadlineSeconds"] == 7200,
            "emptyDir": all("emptyDir" in v for v in spec["volumes"]),
            "allowPrivilegeEscalation": container["securityContext"]["allowPrivilegeEscalation"] is False,
            "capabilities": container["securityContext"]["capabilities"] == {"drop": ["ALL"]},
            "readOnlyRootFilesystem": container["securityContext"]["readOnlyRootFilesystem"],
            "limits": container["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}}
    assert all(held.values()), held  # the template still sets what the rules hold it to
    forbidden = ["metadata.name", "hostNetwork", "hostPID", "hostIPC", "privileged", "envFrom", "supplementalGroups",
                 "appArmorProfile", "hostPort", "initContainers", "ephemeralContainers"]
    for field in [*held, *forbidden]:
        assert any(field in r for r in rules), f"no admission rule checks {field}"
    assert not any(r.strip() in ("true", "") for r in rules)
    (binding,) = by_kind(files, "ValidatingAdmissionPolicyBinding")
    assert binding["spec"]["matchResources"]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "fates-runners"}
    assert rules[0] == "object.metadata.name in ['runner-prudence', 'runner-temperance', 'runner-constance']"


def test_each_fate_gets_a_runner_pod_only_it_can_enter(tmp_path, release, home):
    # agents issue 266: Temperance and Constance run a pull request's code too, so it must not run in
    # their own pods, which hold a model key. One pod each: `init` replaces the seat's pod.
    _, files = rendered(tmp_path, release)
    roles = {d["metadata"]["name"]: d for d in by_kind(files, "Role")}
    bindings = {d["metadata"]["name"]: d for d in by_kind(files, "RoleBinding")}
    clients = {d["metadata"]["name"]: d for d in by_kind(files, "ConfigMap")}
    egress = {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}
    specs = pod_specs(files)
    for seat in fates.SEATS:
        pod = f"runner-{seat}"
        named = [r for r in roles[pod]["rules"] if r["verbs"] != ["create", "list", "watch"]]
        assert [r["resourceNames"] for r in named] == [[pod], [pod]]
        assert bindings[pod]["subjects"] == [{"kind": "ServiceAccount", "name": seat, "namespace": "fates"}]
        assert json.loads(clients[f"fates-runner-client-{seat}"]["data"]["pod.json"])["metadata"]["name"] == pod
        assert specs[seat]["serviceAccountName"] == seat
        (vol,) = [v for v in specs[seat]["volumes"] if v["name"] == "runner-client"]
        assert vol["configMap"]["name"] == f"fates-runner-client-{seat}"
        assert {"ipBlock": {"cidr": "172.17.0.7/32"}} in [t for r in egress[f"{seat}-egress"]["spec"]["egress"] for t in r["to"]]


def test_a_set_without_prudence_still_gets_runner_pods(tmp_path, release, home):
    _, files = rendered(tmp_path, release, seats=("temperance",))
    assert [d["metadata"]["name"] for d in by_kind(files, "Role")] == ["runner-temperance"]


def test_runner_pod_sets_the_mounted_client_as_the_runner(tmp_path, release, home):
    s = load(set_file(tmp_path, release))
    assert s.fates.runner_pod and s.fates.runner == (fates.RUNNER_POD_CLIENT,)


@pytest.mark.parametrize("kw, why", [
    ({"deploy": 'namespace = "fates"'}, "[deploy]: 'image' is required"),
    ({"deploy": 'image = "ergon"'}, "image must name a tag or digest"),
    ({"deploy": f'image = "{IMAGE}"\nnamespace = "Fates_1"'}, "namespace must be a Kubernetes name"),
    ({"deploy": f'image = "{IMAGE}"\nstorage = "5GB"'}, "storage must be like"),
    ({"runner": '"sudo"'}, 'runner must be "pod" or a non-empty list'),
    ({"deploy": f'image = "{IMAGE}"\napi_server = "kubernetes:443"'}, 'api_server must be "<ipv4>:<port>"'),
    ({"deploy": f'image = "{IMAGE}"\nproxy_allow = ["GitHub.com"]'}, "proxy_allow must be a list of lowercase hostnames"),
    ({"deploy": f'image = "{IMAGE}"\nproxy_allow = ["*.github.com"]'}, "proxy_allow must be a list of lowercase hostnames"),
    ({"deploy": f'image = "{IMAGE}"\nproxy_image = "smokescreen"'}, "proxy_image must name a tag or digest"),
    ({"deploy": f'image = "{IMAGE}"\negress = "open"'}, "[deploy]: unknown key 'egress'"),
])
def test_bad_deploy_or_runner_config_is_refused(tmp_path, release, home, kw, why):
    with pytest.raises(ConfigError) as e:
        load(set_file(tmp_path, release, **kw))
    assert why in str(e.value)


def test_a_set_without_deploy_wont_render(tmp_path, release, home):
    p = set_file(tmp_path, release)
    p.write_text(p.read_text().replace(f'[deploy]\nimage = "{IMAGE}"\n', ""))
    with pytest.raises(ConfigError, match=r"needs a \[deploy\] table"):
        Render(load(p), "fates")


def test_the_wrights_profile_has_no_seats_here(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release)
    assert main(["render", str(p), "-o", str(tmp_path / "o"), "--profile", "wrights"]) == EX_CONFIG
    assert "picks no agents" in capsys.readouterr().err


def test_the_files_concatenate_into_the_same_documents(tmp_path, release, home):
    # `cat *.yaml | kubectl apply -f -` meets the files joined.
    out, files = rendered(tmp_path, release)
    joined = list(yaml.safe_load_all("".join(f.read_text() for f in sorted(out.glob("*.yaml")))))
    assert [d["kind"] for d in joined] == [d["kind"] for docs in files.values() for d in docs]


def test_a_second_render_removes_only_its_own_stale_files(tmp_path, release, home):
    out, _ = rendered(tmp_path, release)
    (out / "20-seat-gone.yaml").write_text("# Rendered by `ergon render` from x (profile all).\n")
    (out / "99-mine.yaml").write_text("kind: ConfigMap\n")
    write(load(tmp_path / "fates.toml"), "fates", out)
    assert not (out / "20-seat-gone.yaml").exists() and (out / "99-mine.yaml").exists()


def test_bind_all_opens_the_fates_listeners_and_up_still_refuses_them(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release, seats=("temperance", "prudence"))  # the fixture release's seats
    assert main(["fates", str(p), "--bind-all"]) == 0
    spec = yaml.safe_load((fates.bundle_dir(StateDir("fates"), "prudence") / "agent.yaml").read_text())
    (a2a,) = [t for t in spec["transports"] if t["kind"] == "a2a"]
    assert a2a["host"] == "0.0.0.0"
    with pytest.raises(ConfigError, match="binds '0.0.0.0'"):
        load(p)  # what `ergon up` does
    assert load(p, bind_all=True).name == "fates"


def runner_client(tmp_path, kernel="4.19.0-gvisor", create_error=""):
    """The client with a fake kubectl that logs its arguments and what it read on stdin, answers
    `uname -r` with kernel, and fails `create` with create_error if one is given."""
    calls = tmp_path / "calls"
    fake = tmp_path / "kubectl"
    # printf, not echo: dash's echo takes the leading -n as its own flag.
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {calls}\n"
                    f"case \"$*\" in *' uname -r') echo {kernel}; exit 0;; esac\n"
                    + (f"case \"$*\" in *' create '*) echo '{create_error}' >&2; exit 1;; esac\n" if create_error else "")
                    + f"in=$(cat); [ -n \"$in\" ] && printf 'stdin %s: %s\\n' \"$3\" \"$in\" >> {calls}\nexit 0\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    d = tmp_path / "client"
    d.mkdir()
    src = Path(fates.__file__).with_name("k8s_runner.py")
    (d / "runner-pod").write_text(src.read_text())
    (d / "pod.json").write_text(json.dumps({"metadata": {"name": RUNNER_POD}}))
    (d / "client.json").write_text(json.dumps({"namespace": "fates-runners", "kubectl": str(fake)}))
    run = lambda *a: subprocess.run([sys.executable, str(d / "runner-pod"), *a], input=b"tar", env={"PATH": os.defpath},  # noqa: E731
                                    capture_output=True)
    return calls, d, run


def test_the_runner_client_makes_a_fresh_pod_then_execs_runner_exec(tmp_path):
    calls, d, run = runner_client(tmp_path)
    assert run("init", "--reap", "--setup", "none").returncode == 0
    assert run("run", "--timeout", "30", "--", "python3", "-V").returncode == 0
    lines = [x for x in calls.read_text().splitlines() if not x.startswith("stdin")]
    # The checkout's tar reaches runner-exec's init and no other kubectl call.
    assert [x for x in calls.read_text().splitlines() if x.startswith("stdin")] == ["stdin exec: tar"]
    assert lines[0].startswith(f"-n fates-runners delete pod {RUNNER_POD} --ignore-not-found")
    assert lines[1] == f"-n fates-runners create -f {d / 'pod.json'}"
    assert lines[2].startswith(f"-n fates-runners wait --for=condition=Ready pod/{RUNNER_POD}")
    assert lines[3] == f"-n fates-runners exec {RUNNER_POD} -- uname -r"  # gVisor, before any code goes in
    assert lines[4] == f"-n fates-runners exec -i {RUNNER_POD} -- /opt/ergon-fates/runner-exec init --reap --setup none"
    assert lines[5] == f"-n fates-runners exec {RUNNER_POD} -- /opt/ergon-fates/runner-exec run --timeout 30 -- python3 -V"


def test_the_runner_client_passes_a_seat_s_workspace_to_runner_exec(tmp_path):
    # Temperance's and Constance's tool server puts `--ws ws-<seat>` before the command.
    calls, _, run = runner_client(tmp_path)
    assert run("--ws", "ws-temperance", "init", "--setup", "none").returncode == 0
    assert run("--ws", "ws-temperance", "run", "--", "git", "log").returncode == 0
    lines = calls.read_text().splitlines()
    assert any(line == f"-n fates-runners create -f {tmp_path / 'client' / 'pod.json'}" for line in lines)
    assert "stdin exec: tar" in lines
    execs = [line.split("runner-exec ")[1] for line in lines if "runner-exec " in line]
    assert execs == ["--ws ws-temperance init --setup none", "--ws ws-temperance run -- git log"]
    assert run("--ws", "ws-temperance").returncode == 2


def test_the_runner_client_refuses_a_pod_that_is_not_on_gvisor(tmp_path):
    # The admission policy holds the spec to runtimeClassName gvisor; a cluster whose "gvisor"
    # class runs something else would still pass it. The kernel the pod reports decides.
    calls, _, run = runner_client(tmp_path, kernel="7.0.0-30-generic")
    done = run("init", "--reap", "--setup", "none")
    assert done.returncode == 1
    assert b"not gVisor's" in done.stderr
    lines = calls.read_text().splitlines()
    assert not any("runner-exec" in line for line in lines)  # the checkout never went in
    assert lines[-1].startswith(f"-n fates-runners delete pod {RUNNER_POD}")
    assert not any(line.startswith("stdin") for line in lines)  # the checkout reached no kubectl call


def test_the_runner_client_names_a_missing_runtime_class(tmp_path):
    # The rejection k3s v1.36.3 gives a pod naming an absent class (server dry run, 2026-12-22).
    err = 'Error from server (Forbidden): pods "runner-prudence" is forbidden: pod rejected: RuntimeClass "gvisor" not found'
    calls, _, run = runner_client(tmp_path, create_error=err)
    done = run("init", "--reap", "--setup", "none")
    assert done.returncode == 1
    assert b"the cluster has no RuntimeClass gvisor" in done.stderr
    assert not any("runner-exec" in line for line in calls.read_text().splitlines())


def test_a_seat_mounts_only_its_own_parts_of_the_volume(tmp_path, release, home):
    # Every pod is uid 10001, so only the mounts keep a seat from cabal's operator token and the
    # other seats' homes (ergon issue 153).
    _, files = rendered(tmp_path, release)
    specs = pod_specs(files)
    seats = ("constance", "temperance", "prudence")
    for name in seats:
        (c,) = specs[name]["containers"]
        data = [m for m in c["volumeMounts"] if m["name"] == "data"]
        assert data and all("subPath" in m for m in data), name
        paths = {m["mountPath"]: m.get("readOnly", False) for m in data}
        assert paths == {"/data/fates/fates": True, f"/data/fates/homes/{name}": False,
                         "/data/fates/workspaces": True}, name  # read-only: no swaps under cabal
        assert all(m["subPath"] == m["mountPath"].removeprefix("/data/") for m in data)
        (init,) = specs[name]["initContainers"]
        assert init["command"] == ["mkdir", "-p", *paths]  # made as uid 10001, not by kubelet as root
    for name in ("cabal", "fates-render"):
        for c in specs[name]["containers"]:
            assert {"name": "data", "mountPath": "/data"} in c["volumeMounts"]


def test_prudence_gets_the_images_kubectl_and_no_extra_mount(tmp_path, release, home, capsys):
    # The image carries kubectl (ergon issue 149), so nothing on the set's volume is mounted
    # for it: Prudence's pod has the same three subPaths as every seat.
    out = tmp_path / "out"
    assert main(["render", str(set_file(tmp_path, release)), "-o", str(out), "--profile", "fates"]) == 0
    seat = yaml.safe_load_all((out / "20-seat-prudence.yaml").read_text())
    (dep,) = [d for d in seat if d and d["kind"] == "Deployment"]
    (c,) = dep["spec"]["template"]["spec"]["containers"]
    assert [m["mountPath"] for m in c["volumeMounts"] if m["name"] == "data"] == [
        "/data/fates/fates", "/data/fates/homes/prudence", "/data/fates/workspaces"]
    with pytest.raises(SystemExit):
        main(["render", str(set_file(tmp_path, release)), "-o", str(out), "--runner-kubectl", "/x/kubectl"])
    assert "unrecognized arguments: --runner-kubectl" in capsys.readouterr().err


def egress_rules(files):
    return {d["metadata"]["name"]: d["spec"] for d in by_kind(files, "NetworkPolicy")}


def test_egress_is_denied_by_default_and_opened_per_role(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    names = [d["metadata"]["name"] for d in files["05-egress.yaml"][:2]]
    assert names == ["deny-egress", "dns"]  # first, before any workload file
    p = egress_rules(files)
    # Policies are additive, so "denied by default" holds only if this is every policy there is
    # and each opens exactly what its role needs (Prudence, PR 154 round 1: an allow-all dns
    # rule passed the old test).
    in_set_ns = {d["metadata"]["name"] for d in by_kind(files, "NetworkPolicy") if d["metadata"]["namespace"] == "fates"}
    assert in_set_ns == {"deny-egress", "dns", "cabal-egress", "fates-render-egress", "fates-register-egress", "constance-egress",
                         "temperance-egress", "prudence-egress", "egress-proxy", "constance-from-cabal",
                         "temperance-from-cabal", "prudence-from-cabal"}
    assert all(p[f"{s}-from-cabal"]["policyTypes"] == ["Ingress"] for s in ("constance", "temperance", "prudence"))
    # The runner pods run PR code: their namespace has one policy, and it shuts both directions
    # (Prudence, PR 154 round 3: dropping "Egress" here passed every test; ergon issue 155).
    runner_ns = [d for d in by_kind(files, "NetworkPolicy") if d["metadata"]["namespace"] == "fates-runners"]
    assert [(d["metadata"]["name"], d["spec"]) for d in runner_ns] == [
        ("deny-all", {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})]
    sel = lambda app: {"matchLabels": {"app": app}}  # noqa: E731
    egress = lambda selector, rules: {"podSelector": selector, "policyTypes": ["Egress"], "egress": rules}  # noqa: E731
    gateway = {"to": [{"ipBlock": {"cidr": "192.0.2.15/32"}}], "ports": [{"port": 4000}]}
    proxy = {"to": [{"podSelector": {"matchLabels": {"app": "egress-proxy"}}}], "ports": [{"port": 4750}]}
    cabal = {"to": [{"podSelector": {"matchLabels": {"app": "cabal"}}}], "ports": [{"port": 7400}]}
    api = {"to": [{"ipBlock": {"cidr": "172.17.0.7/32"}}], "ports": [{"port": 6443}]}
    seats = {"to": [{"podSelector": {"matchExpressions": [{"key": "ergon.tenishai/seat", "operator": "Exists"}]}}],
             "ports": [{"port": 9201}, {"port": 9202}, {"port": 9203}]}
    # Every egress policy, whole spec: which pods it selects as well as what it opens.
    # No `egress` key at all: an empty list is what the API server drops, and apply would see a change.
    assert p["deny-egress"] == {"podSelector": {}, "policyTypes": ["Egress"]}
    assert p["dns"] == egress({}, [{
        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
        "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]}])
    assert p["constance-egress"] == egress(sel("constance"), [cabal, gateway, api])  # no internet at all
    assert p["temperance-egress"] == egress(sel("temperance"), [cabal, gateway, api])
    assert p["prudence-egress"] == egress(sel("prudence"), [cabal, gateway, proxy, api])
    assert p["fates-render-egress"] == egress(sel("fates-render"), [proxy])
    assert p["fates-register-egress"] == egress(sel("fates-register"), [cabal])  # cabal only: no internet
    assert p["cabal-egress"] == egress(sel("cabal"), [seats, proxy])
    assert NOT_INTERNET == ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                            "169.254.0.0/16", "127.0.0.0/8")
    assert p["egress-proxy"] == {
        "podSelector": sel("egress-proxy"), "policyTypes": ["Egress", "Ingress"],
        "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": list(NOT_INTERNET)}}], "ports": [{"port": 443}]}],
        "ingress": [{"from": [{"podSelector": sel(c)} for c in ("cabal", "fates-render", "prudence")],
                     "ports": [{"port": 4750}]}]}
    for seat, port in (("constance", 9201), ("temperance", 9202), ("prudence", 9203)):
        assert p[f"{seat}-from-cabal"] == {"podSelector": sel(seat), "policyTypes": ["Ingress"],
                                           "ingress": [{"from": [{"podSelector": sel("cabal")}], "ports": [{"port": port}]}]}


def test_the_proxy_allows_only_the_listed_hosts_and_only_its_clients_get_its_address(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "egress-proxy"]
    acl = yaml.safe_load(cm["data"]["acl.yaml"])
    assert acl["version"] == "v1"  # Smokescreen v1.0.1 refuses a v2 file
    assert acl["default"] == {"project": "fates", "action": "enforce",
                              "allowed_domains": ["github.com", "api.github.com", "codeload.github.com"]}
    for name, spec in pod_specs(files).items():
        env = {e["name"]: e.get("value") for c in spec["containers"] for e in c.get("env", [])}
        assert ("HTTPS_PROXY" in env) == (name in ("cabal", "fates-render", "prudence")), name
        if "NO_PROXY" in env:
            assert "192.0.2.15" in env["NO_PROXY"].split(",")  # the model gateway goes direct


def test_both_namespaces_enforce_the_restricted_pod_security_standard(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    for ns in by_kind(files, "Namespace"):
        assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted", ns["metadata"]["name"]


def test_a_runner_pod_set_without_api_server_is_refused(tmp_path, release, home):
    with pytest.raises(ConfigError, match=r"needs \[deploy\] api_server"):
        Render(load(set_file(tmp_path, release, deploy=f'image = "{IMAGE}"')), "fates")


def test_the_register_job_registers_every_seat_at_its_service(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (job,) = files["25-register-job.yaml"]
    spec = job["spec"]["template"]["spec"]
    (c,) = spec["containers"]
    assert c["command"][:3] == ["python", "-m", "ergon.k8s_register"]
    assert json.loads(c["command"][3]) == [
        {"name": n, "endpoint": f"http://{n}.fates.svc.cluster.local:{p}", "audience": f"ergon-fates-{n}"}
        for n, p in (("constance", 9201), ("temperance", 9202), ("prudence", 9203))]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env == {"CABAL_HOME": "/data/fates/cabal", "CABAL_URL": "http://cabal.fates.svc.cluster.local:7400"}
    assert spec["automountServiceAccountToken"] is False and "serviceAccountName" not in spec
    assert job["spec"]["template"]["metadata"]["labels"]["app"] == "fates-register"


def test_the_register_job_mounts_only_cabals_home(tmp_path, release, home):
    # It reads bootstrap_code and token and `cbl login` writes token, all in cabal's home (issue 42).
    _, files = rendered(tmp_path, release)
    (job,) = files["25-register-job.yaml"]
    spec = job["spec"]["template"]["spec"]
    (c,) = spec["containers"]
    assert c["volumeMounts"] == [{"name": "data", "mountPath": "/data/fates/cabal", "subPath": "fates/cabal"}]
    # kubelet would make a missing subPath directory as root, so the init step makes it first.
    (init,) = spec["initContainers"]
    assert init["command"] == ["mkdir", "-p", "/data/fates/cabal"]
    assert init["volumeMounts"] == [{"name": "data", "mountPath": "/data"}]
    assert init["securityContext"] == c["securityContext"]


def test_every_seat_file_puts_its_ingress_policy_before_the_pod(tmp_path, release, home):
    # kubectl applies a file top to bottom, and nothing else denies ingress (Temperance, PR 163).
    out = tmp_path / "out"
    assert main(["render", str(set_file(tmp_path, release)), "-o", str(out), "--profile", "all"]) == 0
    seats = sorted(out.glob("20-seat-*.yaml"))
    assert seats
    for f in seats:
        kinds = [d["kind"] for d in yaml.safe_load_all(f.read_text()) if d]
        assert kinds[0] == "NetworkPolicy" and kinds.index("Deployment") > 0, (f.name, kinds)


def test_cabal_and_the_fates_roll_when_their_config_or_image_changes(tmp_path, release, home):
    # ergon issue 177: cabal copies identity.toml at start and a Fate seat reads the render Job's
    # output at start, so each carries a hash of what it read.
    from ergon.k8s import CONFIG_HASH

    def hashes(**kw):
        _, files = rendered(tmp_path, release, **kw)
        return {d["metadata"]["name"]: d["spec"]["template"]["metadata"]["annotations"][CONFIG_HASH]
                for d in by_kind(files, "Deployment") if d["metadata"]["name"] != "egress-proxy"}

    base = hashes()
    assert set(base) == {"cabal", "constance", "temperance", "prudence"}
    assert hashes() == base  # stable for the same set
    changed = hashes(extra='[cabal.review.repos."tenishai/other"]\nmerge = false\n')
    assert changed["cabal"] != base["cabal"]
    new_image = hashes(deploy='image = "ghcr.io/tenishai/ergon:9.9.9"\napi_server = "172.17.0.7:6443"')
    assert all(new_image[f] != base[f] for f in ("constance", "temperance", "prudence"))
    new_model = hashes(extra='models = { constance = "openai/claude-sonnet-5.5", temperance = "openai/other", '
                       'prudence = "openai/claude-sonnet-5.5" }\n')
    assert new_model["temperance"] != base["temperance"]
