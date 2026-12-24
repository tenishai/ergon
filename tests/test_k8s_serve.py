"""`ergon render` with a [serve] table: `ergon serve` beside the set (the MCP design's step 4)."""
import shutil
import subprocess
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
    assert c["command"] == ["ergon", "serve", "/config/serve.toml", "--bind-all", "--listen", f"0.0.0.0:{SERVE_PORT}"]
    env = {e["name"]: e for e in c["env"]}
    assert env["ERGON_HOME"]["value"] == "/data"
    assert env["ERGON_SERVE_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "fates-serve", "key": "token"}
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "fates-github", "key": "token"}
    assert env["HTTPS_PROXY"]["value"].startswith("http://egress-proxy.")
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/data"]["readOnly"] is True
    # ... but serve/ is writable: request_review, start_work and answer record what they do there; the review and work caps count the first two.
    log = Housed(load(set_file(tmp_path, release, extra=SERVE_TABLE)), StateDir("fates", Path("/data"))).review_log
    w = mounts[str(log.parent)]
    assert w["subPath"] == "fates/serve" and not w.get("readOnly")
    (init,) = spec["initContainers"]
    assert init["command"] == ["mkdir", "-p", str(log.parent)]
    assert "fates-serve" in secret_names(load(set_file(tmp_path, release, extra=SERVE_TABLE)), [])
    # The set file serve reads, serve.toml, keeps the [serve] table; so does the render Job's.
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-config"]
    assert "[\"serve\"]" in cm["data"]["serve.toml"] and "[\"serve\"]" in cm["data"]["set.toml"]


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
    # ... which render and apply read from the cluster, as for the Fates' runner pods.
    k = SliceKubectl([ep_slice(["10.0.0.9"])])
    assert k8s_apply.with_api_server(s, "fates", k).deploy.api_server == "10.0.0.9:6443"


def test_apply_fills_the_serve_secret_from_the_token_file(tmp_path, release, home):
    s = load(set_file(tmp_path, release, extra=SERVE_TABLE))
    st = StateDir("fates")
    st.secrets.mkdir(parents=True, exist_ok=True)
    (st.secrets / "serve-token").write_text("tok-123\n")
    vals = k8s_apply.secret_values(s, Render(s, "fates"))
    assert vals["fates-serve"] == ("token", b"tok-123")


SIGNIN = ('[serve]\nreview_repos = ["o/r"]\noidc_issuer = "https://box.example:8443/dex"\n'
          'oidc_internal_url = "http://dex.kobo.svc.cluster.local:5556/dex"\noidc_secret = "serve-oidc"\n'
          'oidc_audiences = ["ergon", "open-webui"]\npublic_url = "https://box.example:8443/work"')


def test_a_signin_renders_its_settings_and_secrets_without_a_token(tmp_path, release, home):
    _, files = rendered(tmp_path, release, extra=SIGNIN)
    (c,) = pod_specs(files)[SERVE]["containers"]
    env = {e["name"]: e for e in c["env"]}
    assert "ERGON_SERVE_TOKEN" not in env
    assert env["ERGON_SERVE_OIDC_ISSUER"]["value"] == "https://box.example:8443/dex"
    assert env["ERGON_SERVE_OIDC_INTERNAL_URL"]["value"] == "http://dex.kobo.svc.cluster.local:5556/dex"
    assert env["ERGON_SERVE_OIDC_CLIENT_ID"]["value"] == "ergon"
    assert env["ERGON_SERVE_OIDC_AUDIENCES"]["value"] == "ergon,open-webui"
    assert env["ERGON_SERVE_PUBLIC_URL"]["value"] == "https://box.example:8443/work"
    assert env["ERGON_SERVE_OIDC_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"] == {"name": "fates-serve-oidc",
                                                                                  "key": "client-secret"}
    assert env["ERGON_SERVE_SESSION_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "fates-serve-session", "key": "key"}
    names = secret_names(load(set_file(tmp_path, release, extra=SIGNIN)), [])
    assert {"fates-serve-oidc", "fates-serve-session"} <= set(names) and "fates-serve" not in names


def test_a_signin_and_a_token_render_both(tmp_path, release, home):
    _, files = rendered(tmp_path, release, extra=SIGNIN + '\ntoken_secret = "serve-token"')
    env = {e["name"] for e in pod_specs(files)[SERVE]["containers"][0]["env"]}
    assert {"ERGON_SERVE_TOKEN", "ERGON_SERVE_OIDC_ISSUER"} <= env


def test_audiences_default_to_the_client_id(tmp_path, release, home):
    extra = SIGNIN.replace('oidc_audiences = ["ergon", "open-webui"]\n', 'oidc_client_id = "work"\n')
    _, files = rendered(tmp_path, release, extra=extra)
    env = {e["name"]: e for e in pod_specs(files)[SERVE]["containers"][0]["env"]}
    assert env["ERGON_SERVE_OIDC_AUDIENCES"]["value"] == "work" and env["ERGON_SERVE_OIDC_CLIENT_ID"]["value"] == "work"


def test_serve_may_reach_the_providers_namespace_on_its_port_only(tmp_path, release, home):
    _, files = rendered(tmp_path, release, extra=SIGNIN)
    rules = {d["metadata"]["name"]: d for d in by_kind(files, "NetworkPolicy")}[f"{SERVE}-egress"]["spec"]["egress"]
    assert rules[-1] == {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kobo"}}}],
                         "ports": [{"port": 5556}]}
    assert len(rules) == 4


@pytest.mark.parametrize("internal", [None, "https://box.example:8443/dex", "http://10.0.0.5:5556/dex",
                                      "http://dex.svc.cluster.local:5556", "http://dex.kobo.svc/dex",
                                      "https://dex.kobo.svc:5556/dex", "http://dex.kobo.svc:0/dex",
                                      "http://dex.kobo.svc:70000/dex", "http://u:p@dex.kobo.svc:5556/dex"])
def test_a_rendered_signin_needs_the_provider_as_a_service(tmp_path, release, home, internal):
    extra = SIGNIN.replace('oidc_internal_url = "http://dex.kobo.svc.cluster.local:5556/dex"\n',
                           f'oidc_internal_url = "{internal}"\n' if internal else "")
    with pytest.raises(ConfigError, match="oidc_internal_url"):
        Render(load(set_file(tmp_path, release, extra=extra)), "fates")


def test_the_provider_service_needs_http_and_a_port():
    from ergon.k8s import provider_service
    assert provider_service("http://dex.kobo.svc:5556/dex") == ("kobo", 5556)
    assert provider_service("http://dex.kobo.svc.cluster.local:5556") == ("kobo", 5556)
    for bad in ("http://dex.kobo.svc/dex", "https://dex.kobo.svc:5556", "http://dex.kobo.example.com:5556/dex",
                "http://dex.kobo.svc:5556/dex\n", "http://dex.kobo.svc:5556/a@b"):
        assert provider_service(bad) is None


def test_the_provider_cant_be_in_the_sets_own_namespace(tmp_path, release, home):
    extra = SIGNIN.replace("dex.kobo.svc", "dex.fates.svc")
    with pytest.raises(ConfigError, match="own namespace"):
        Render(load(set_file(tmp_path, release, extra=extra)), "fates")


def test_apply_fills_the_client_secret_and_makes_the_session_key_once(tmp_path, release, home, capsys):
    from test_k8s_apply import FakeKubectl
    s = load(set_file(tmp_path, release, extra=SIGNIN))
    r = Render(s, "fates")
    st = StateDir("fates")
    st.secrets.mkdir(parents=True, exist_ok=True)
    (st.secrets / "serve-oidc").write_text("client-sec\n")
    vals = k8s_apply.secret_values(s, r)
    assert vals["fates-serve-oidc"] == ("client-secret", b"client-sec")
    assert vals["fates-serve-session"] == ("key", None)

    def puts(k):
        import json
        return {json.loads(stdin)["metadata"]["name"]: json.loads(stdin)["data"] for args, stdin in k.calls
                if args[:3] == ("apply", "-f", "-") and stdin and b'"Secret"' in stdin}

    others = set(secret_names(s, r.chosen)) - {"fates-serve-oidc", "fates-serve-session"}
    k = FakeKubectl(secrets=others)
    k8s_apply.apply_secrets(k, s, r)
    made = puts(k)
    assert "client-secret" in made["fates-serve-oidc"] and len(made["fates-serve-session"]["key"]) >= 44
    class Holding(FakeKubectl):
        def __init__(self, has, **kw):
            super().__init__(**kw)
            self.has = has

        def _answer(self, args, stdin):
            if any(str(a).startswith("go-template=") for a in args):
                assert args[-1] == k8s_apply.secret_has_template("key")
                return 0, "yes" if self.has else ""
            return super()._answer(args, stdin)

    k = Holding(True, secrets=others | {"fates-serve-session"})
    k8s_apply.apply_secrets(k, s, r)
    assert "fates-serve-session" not in puts(k)
    assert "kept (the Work page's session key is never replaced)" in capsys.readouterr().out
    k = Holding(False, secrets=others | {"fates-serve-session"})
    with pytest.raises(k8s_apply.ApplyError, match="holds no 'key'") as e:
        k8s_apply.apply_secrets(k, s, r)
    assert e.value.code == 78


def test_the_secret_check_template_survives_a_secret_with_no_data():
    # `index` on a Secret with no data at all fails ("index of untyped nil", exit 1), which apply
    # would report as a temporary failure; the outer `if .data` makes it print nothing instead.
    assert k8s_apply.secret_has_template("key") == \
        'go-template={{if .data}}{{if index .data "key"}}yes{{end}}{{end}}'


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl isn't installed")
@pytest.mark.parametrize("literals,out", [([], ""), (["--from-literal=key=v"], "yes"), (["--from-literal=other=v"], "")])
def test_the_secret_check_template_as_kubectl_runs_it(literals, out):
    # kubectl renders a go-template client-side for a dry run, so no cluster is needed.
    r = subprocess.run(["kubectl", "create", "secret", "generic", "x", *literals, "--dry-run=client",
                        "-o", k8s_apply.secret_has_template("key")], capture_output=True, text=True)
    assert (r.returncode, r.stdout) == (0, out), r.stderr


@pytest.mark.parametrize("table,match", [
    ('oidc_issuer = "https://b/dex"', "oidc_secret and public_url"),
    ('oidc_issuer = "https://b/dex"\noidc_secret = "x"', "public_url"),
    ('oidc_secret = "x"', "needs oidc_issuer"),
    ('public_url = "https://b/work"', "needs oidc_issuer"),
    ('oidc_issuer = "ftp://b/dex"', "http or https"),
    ('oidc_issuer = "https://b/dex?x=1"', "http or https"),
    ('oidc_issuer = "https://b/dex"\noidc_secret = "../x"\npublic_url = "https://b/work"', "oidc_secret"),
    ('oidc_issuer = "https://b/dex"\noidc_secret = "x"\npublic_url = "https://b/work"\noidc_audiences = "ergon"',
     "oidc_audiences"),
    ('oidc_issuer = "https://b/dex"\noidc_secret = "x"\npublic_url = "https://b/"', "ending in /work"),
    ('oidc_issuer = "https://b/dex"\noidc_secret = "x"\npublic_url = "https://b/workshop"', "ending in /work"),
    ('oidc_issuer = "https://user:pw@b/dex"', "no user, password"),
    ('oidc_issuer = "https://b:0/dex"', "port from 1 to 65535"),
    ('oidc_issuer = "https://b:65536/dex"', "port from 1 to 65535"),
    ('oidc_issuer = "https://b/dex#x"', "fragment"),
])
def test_the_signin_keys_are_checked(table, match):
    from ergon.config import _serve_table
    import tomllib
    with pytest.raises(ConfigError, match=match) as e:
        _serve_table({"serve": tomllib.loads(table)})
    assert "pw@" not in str(e.value)


def test_a_url_with_a_trailing_newline_is_refused():
    from ergon.config import _serve_table
    with pytest.raises(ConfigError):
        _serve_table({"serve": {"oidc_issuer": "https://b/dex\n", "oidc_secret": "x", "public_url": "https://b/work"}})
