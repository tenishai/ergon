"""`ergon render` and `ergon apply` for Fate seats on Claude Code, signed in with the
operator's Claude subscription (ergon issue 179)."""
import pytest

from ergon import k8s_apply
from ergon.config import ConfigError, load
from ergon.k8s import CLAUDE_HOSTS, CLAUDE_QUIET, Render

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import IMAGE, by_kind, rendered, set_file
from test_k8s_apply import FakeKubectl



def seat(files, name):
    (dep,) = [d for d in by_kind(files, "Deployment") if d["metadata"]["name"] == name]
    return dep["spec"]["template"]["spec"]


def env(spec):
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in spec["containers"][0]["env"]}


def acl(files, proxy="egress-proxy"):
    import yaml
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == proxy]
    return yaml.safe_load(cm["data"]["acl.yaml"])["default"]["allowed_domains"]


def test_a_claude_code_fate_has_its_own_login_in_its_home(tmp_path, release, home):
    _, files = rendered(tmp_path, release, engine="claude-code", model="")
    dirs = set()
    for name, effort in (("constance", "medium"), ("temperance", "medium"), ("prudence", "high")):
        spec = seat(files, name)
        e = env(spec)
        assert e["CLAUDE_CODE_EFFORT_LEVEL"] == effort
        home_dir = f"/data/fates/homes/{name}"
        assert e["CLAUDE_CONFIG_DIR"] == f"{home_dir}/claude" and e[CLAUDE_QUIET] == "1"
        dirs.add(e["CLAUDE_CONFIG_DIR"])
        assert e["DAEDALUS_ENGINE"] == "claude-code"
        assert not any(k.startswith(("ERGON_MODEL", "OPENAI_")) for k in e)  # no gateway, no key
        assert "HTTPS_PROXY" in e  # reaches Anthropic only through the proxy
        # The config dir is inside the seat's own writable home, not a mount of its own.
        (mount,) = [m for m in spec["containers"][0]["volumeMounts"] if m["mountPath"] == home_dir]
        assert not mount.get("readOnly")
        assert not [m for m in spec["containers"][0]["volumeMounts"] if "claude" in m["mountPath"]]
    assert len(dirs) == 3
    assert set(CLAUDE_HOSTS) <= set(acl(files, "egress-proxy-claude"))
    assert not [s for s in by_kind(files, "Secret") if "model" in s["metadata"]["name"]]


def test_a_gateway_set_reaches_no_claude_host(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    assert not set(CLAUDE_HOSTS) & set(acl(files))
    assert not {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_EFFORT_LEVEL"} & set(env(seat(files, "temperance")))
    assert "HTTPS_PROXY" not in env(seat(files, "temperance"))


def test_each_proxy_allows_only_what_its_clients_need(tmp_path, release, home):
    # ergon issue 46: with one ACL, a Claude Code seat reached GitHub too. Prudence needs both.
    _, files = rendered(tmp_path, release, engine="claude-code", model="")
    github = ["github.com", "api.github.com", "codeload.github.com"]
    assert acl(files) == github
    assert acl(files, "egress-proxy-claude") == list(CLAUDE_HOSTS)
    assert acl(files, "egress-proxy-github-claude") == github + list(CLAUDE_HOSTS)
    pols = {d["metadata"]["name"]: d["spec"] for d in by_kind(files, "NetworkPolicy")}
    clients = lambda p: [f["podSelector"]["matchLabels"]["app"] for f in pols[p]["ingress"][0]["from"]]  # noqa: E731
    assert clients("egress-proxy") == ["cabal", "fates-render"]
    assert clients("egress-proxy-claude") == ["constance", "temperance"]
    assert clients("egress-proxy-github-claude") == ["prudence"]
    for name, proxy in (("constance", "egress-proxy-claude"), ("temperance", "egress-proxy-claude"),
                        ("prudence", "egress-proxy-github-claude")):
        assert env(seat(files, name))["HTTPS_PROXY"] == f"http://{proxy}.fates.svc.cluster.local:4750"
        to = [r["to"][0]["podSelector"]["matchLabels"]["app"] for r in pols[f"{name}-egress"]["egress"]
              if "podSelector" in r["to"][0] and r["to"][0]["podSelector"]["matchLabels"]["app"].startswith("egress-proxy")]
        assert to == [proxy], name
    for proxy in ("egress-proxy", "egress-proxy-claude", "egress-proxy-github-claude"):
        assert [d for d in by_kind(files, "Service") if d["metadata"]["name"] == proxy]
        (dep,) = [d for d in by_kind(files, "Deployment") if d["metadata"]["name"] == proxy]
        assert dep["spec"]["template"]["spec"]["volumes"] == [{"name": "config", "configMap": {"name": proxy}}]


def test_a_gateway_set_renders_only_the_github_proxy(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    assert sorted(d["metadata"]["name"] for d in by_kind(files, "ConfigMap") if "acl.yaml" in d.get("data", {})) == ["egress-proxy"]


def test_claude_code_seats_carry_no_config_files(tmp_path, release, home):
    # (A Claude Code wright renders; see test_k8s_wright.py.)
    cfg = tmp_path / "cc"
    cfg.mkdir()
    p = set_file(tmp_path, release, engine="claude-code", model="", extra=f'[claude_code]\nconfig = "{cfg}"\n')
    with pytest.raises(ConfigError, match="doesn't carry the set's Claude Code config files"):
        Render(load(p), "fates")


class LoginKubectl(FakeKubectl):
    def __init__(self, *, ready=0, status=0, **kw):
        super().__init__(**kw)
        self.ready, self.status = ready, status

    def _answer(self, args, stdin):
        a = list(args)
        if "rollout" in a:
            return self.ready, ""
        if "exec" in a and "auth" in a:
            return self.status, ""
        return super()._answer(args, stdin)


@pytest.mark.parametrize("ready,status,said", [
    (0, 0, "prudence is signed in to Claude"),
    (0, 1, "kubectl -n fates exec -it deploy/temperance -- claude auth login"),
    (1, 1, "isn't ready, so its Claude login wasn't checked"),
])
def test_apply_says_whether_the_seats_are_signed_in(tmp_path, release, home, capsys, ready, status, said):
    out, _ = rendered(tmp_path, release, engine="claude-code", model="")
    p = tmp_path / "fates.toml"
    k = LoginKubectl(ready=ready, status=status, exists=False, secrets={"fates-cabal", "fates-github"},
                     jobs={})
    from ergon.state import StateDir
    StateDir("fates").ensure()
    StateDir("fates").write_secret("gh-token", "x\n")
    assert k8s_apply.apply(load(p), "fates", out, kubectl=k) == 0
    assert said in capsys.readouterr().out


def test_apply_checks_no_login_for_a_gateway_set(tmp_path, release, home):
    out, _ = rendered(tmp_path, release)
    from ergon.state import StateDir
    StateDir("fates").ensure()
    StateDir("fates").write_secret("gh-token", "x\n")
    k = LoginKubectl(exists=False, jobs={})
    assert k8s_apply.apply(load(tmp_path / "fates.toml"), "fates", out, kubectl=k) == 0
    assert not [c for c, _ in k.calls if "auth" in c or "rollout" in c]


def test_a_claude_code_fate_with_a_gateway_model_is_refused(tmp_path, release, home):
    p = set_file(tmp_path, release, engine="claude-code", model="")
    p.write_text(p.read_text().replace("[fates]\n", '[fates]\nmodels = { temperance = "openai/claude-sonnet-5.5" }\n', 1))
    with pytest.raises(ConfigError, match="temperance runs on claude-code, so its model is a Claude Code model id"):
        Render(load(p), "fates")


@pytest.mark.parametrize("engine", ["claude-code", "litellm"])
def test_no_two_seats_share_a_writable_mount(tmp_path, release, home, engine):
    # ergon issue 153: every pod runs as one uid, so only the mounts keep seats apart. A shared
    # writable path would let one seat plant what another reads (PR 185 review).
    kw = {"engine": "claude-code", "model": ""} if engine == "claude-code" else {}
    _, files = rendered(tmp_path, release, **kw)
    seen = {}
    for dep in by_kind(files, "Deployment"):
        name = dep["metadata"]["name"]
        if name == "cabal" or name.startswith("egress-proxy"):
            continue
        for m in dep["spec"]["template"]["spec"]["containers"][0].get("volumeMounts", []):
            if m.get("readOnly") or "subPath" not in m:
                continue
            assert m["subPath"] not in seen, f"{name} and {seen.get(m['subPath'])} both write {m['subPath']}"
            seen[m["subPath"]] = name


# --- ergon issue 47: a seat's config dir is scrubbed of what Claude Code would load ----------
def _claude_dir(root):
    d = root / "claude"
    (d / "hooks").mkdir(parents=True)
    (d / "projects" / "p").mkdir(parents=True)
    for f in (".credentials.json", ".claude.json", "CLAUDE.md", "settings.json"):
        (d / f).write_text("x")
    (d / "hooks" / "pre.sh").write_text("x")
    return d


def test_a_claude_code_seat_starts_with_only_its_login(tmp_path, release, home):
    import subprocess
    _, files = rendered(tmp_path, release, engine="claude-code", model="")
    (init,) = seat(files, "constance")["initContainers"]
    cmd = init["command"]
    assert cmd[:2] == ["sh", "-c"] and cmd[4] == "/data/fates/homes/constance/claude"
    d = _claude_dir(tmp_path / "home")
    made = tmp_path / "made"
    subprocess.run([*cmd[:4], str(d), str(made)], check=True)
    assert made.is_dir()  # the seat's directories are still made
    assert sorted(p.name for p in d.iterdir()) == [".claude.json", ".credentials.json"]


def test_a_gateway_seat_keeps_the_plain_init(tmp_path, release, home):
    _, files = rendered(tmp_path, release)
    (init,) = seat(files, "constance")["initContainers"]
    assert init["command"][:2] == ["mkdir", "-p"]


def test_each_review_first_removes_what_claude_code_loads(tmp_path, release, home):
    import subprocess
    import tomllib
    p = set_file(tmp_path, release, engine="claude-code", model="")
    p.write_text(p.read_text().replace('label = "ready-for-review"', 'label = "ready-for-review"\n'
                                       'prepare_command = ["echo", "{seat}", "{workspace}"]\n'
                                       'cleanup_command = ["true"]'))
    s = load(p)
    review = tomllib.loads(Render(s, "fates").identity())["review"]
    cmd = review["prepare_command"]
    assert cmd[:2] == ["sh", "-c"] and cmd[4] == "/data/fates/homes/{seat}/claude"
    assert cmd[5:] == ["echo", "{seat}", "{workspace}"]
    d = _claude_dir(tmp_path / "home")
    out = subprocess.run([*cmd[:4], str(d), "echo", "ran"], check=True, capture_output=True, text=True)
    assert out.stdout == "ran\n"  # the prepare step still runs, and its output is cabal's
    assert sorted(p.name for p in d.iterdir()) == [".claude.json", ".credentials.json", "projects"]
    # A seat that swapped its dir for a link doesn't get cabal to delete elsewhere.
    target = _claude_dir(tmp_path / "elsewhere")
    link = tmp_path / "linked"
    link.mkdir()
    (link / "claude").symlink_to(target)
    subprocess.run([*cmd[:4], str(link / "claude"), "true"], check=True)
    assert (target / "CLAUDE.md").exists()
