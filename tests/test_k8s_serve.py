"""`ergon render` with a [serve] table: `ergon serve` beside the set (the MCP design's step 4)."""
from pathlib import Path

import pytest

from ergon import k8s_apply
from ergon.config import ConfigError, load
from ergon.state import StateDir
from ergon.k8s import SERVE, SERVE_PORT, Render, secret_names
from ergon.serve import Housed

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import IMAGE, by_kind, pod_specs, rendered, set_file
from test_k8s_apply import SliceKubectl, ep_slice

SERVE_TABLE = '[serve]\nreview_repos = ["o/r"]\ntoken_secret = "serve-token"'


def test_no_serve_table_renders_no_serve(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    assert "40-serve.yaml" not in files
    assert SERVE not in pod_specs(files)


def test_serve_is_rendered_with_its_token_github_and_a_read_only_pod_role(tmp_path, release, home):
    _, files = rendered(tmp_path, release, extra=SERVE_TABLE)
    docs = files["40-serve.yaml"]
    assert [d["kind"] for d in docs] == ["ServiceAccount", "Role", "RoleBinding", "Service", "Deployment"]
    (role,) = [d for d in docs if d["kind"] == "Role"]
    assert role["rules"] == [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]}]
    spec = pod_specs(files)[SERVE]
    assert spec["serviceAccountName"] == SERVE and "automountServiceAccountToken" not in spec
    (c,) = spec["containers"]
    assert c["image"] == IMAGE
    assert c["command"] == ["ergon", "serve", "/config/set.toml", "--bind-all", "--listen", f"0.0.0.0:{SERVE_PORT}"]
    env = {e["name"]: e for e in c["env"]}
    assert env["ERGON_HOME"]["value"] == "/data"
    assert env["ERGON_SERVE_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "fates-serve", "key": "token"}
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "fates-github", "key": "token"}
    assert env["HTTPS_PROXY"]["value"].startswith("http://egress-proxy.")
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/data"]["readOnly"] is True
    # ... but serve/ is writable: request_review records its runs there, and the caps count them.
    log = Housed(load(set_file(tmp_path, release, extra=SERVE_TABLE)), StateDir("fates", Path("/data"))).review_log
    w = mounts[str(log.parent)]
    assert w["subPath"] == "fates/serve" and not w.get("readOnly")
    (init,) = spec["initContainers"]
    assert init["command"] == ["mkdir", "-p", str(log.parent)]
    assert "fates-serve" in secret_names(load(set_file(tmp_path, release, extra=SERVE_TABLE)), [])
    # The set file serve reads keeps the [serve] table.
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-config"]
    assert "[\"serve\"]" in cm["data"]["set.toml"]


def test_serve_reaches_only_cabal_the_api_server_and_the_proxy(tmp_path, release, home):
    _, files = rendered(tmp_path, release, extra=SERVE_TABLE)
    pols = {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}
    rules = pols[f"{SERVE}-egress"]["spec"]["egress"]
    assert rules == [
        {"to": [{"podSelector": {"matchLabels": {"app": "cabal"}}}], "ports": [{"port": 7400}]},
        {"to": [{"ipBlock": {"cidr": "172.17.0.7/32"}}], "ports": [{"port": 6443}]},
        {"to": [{"podSelector": {"matchLabels": {"app": "egress-proxy"}}}], "ports": [{"port": 4750}]},
    ]
    proxy_from = pols["egress-proxy"]["spec"]["ingress"][0]["from"]
    assert {"podSelector": {"matchLabels": {"app": SERVE}}} in proxy_from


def test_a_rendered_serve_needs_a_token_secret(tmp_path, release, home):
    with pytest.raises(ConfigError, match="token_secret"):
        Render(load(set_file(tmp_path, release, extra='[serve]\nreview_repos = ["o/r"]')), "fates")


def test_a_rendered_serve_needs_the_api_server(tmp_path, release, home):
    s = load(set_file(tmp_path, release, deploy=f'image = "{IMAGE}"', runner='["true"]', extra=SERVE_TABLE))
    with pytest.raises(ConfigError, match=r"\[serve\].*api_server"):
        Render(s, "fates")
    # ... which render and apply read from the cluster, as for Prudence's runner pod.
    k = SliceKubectl([ep_slice(["10.0.0.9"])])
    assert k8s_apply.with_api_server(s, "fates", k).deploy.api_server == "10.0.0.9:6443"


def test_apply_fills_the_serve_secret_from_the_token_file(tmp_path, release, home):
    s = load(set_file(tmp_path, release, extra=SERVE_TABLE))
    from ergon.state import StateDir
    st = StateDir("fates")
    st.secrets.mkdir(parents=True, exist_ok=True)
    (st.secrets / "serve-token").write_text("tok-123\n")
    vals = k8s_apply.secret_values(s, Render(s, "fates"))
    assert vals["fates-serve"] == ("token", b"tok-123")
