"""`ergon render` and `ergon apply` for a wright seat (deployed design, step 4): a coder on pi or
Claude Code that pushes over SSH through its proxy."""
import json

import pytest
import yaml

from ergon import EX_CONFIG, githooks
from ergon.cli import main
from ergon.config import ConfigError, load
from ergon.k8s import GITHUB_HOST_KEYS, GITHUB_SSH_HOST, Render
from ergon.k8s_apply import secret_values
from ergon.state import StateDir

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import IMAGE, KEY_MARK, by_kind, pod_specs, set_file

WRIGHT_IMAGE = "ghcr.io/tenishai/ergon:main-dev"
SSH_MARK = "-----BEGIN OPENSSH PRIVATE KEY-----\nMARKER-ssh-key-never-rendered\n-----END OPENSSH PRIVATE KEY-----"

BUNDLE = """name: wright
persona: persona.md
model:
  id: claude-sonnet-5.5
transports:
  - kind: a2a
    host: 127.0.0.1
    port: ${ERGON_A2A_PORT}
engine:
  pi:
    builtin_tools: [read, bash, edit, write]
    agent_dir: /Users/someone/pi-agent
    cwd: /Users/someone/work
    env: [GH_HOST]
"""


def wright_set(tmp_path, release, ssh_key='ssh_key = "wright-key"', deploy=None, bundle=BUNDLE, engine="pi",
               seats=("constance", "temperance", "prudence")):
    b = tmp_path / "wright"
    b.mkdir(exist_ok=True)
    (b / "agent.yaml").write_text(bundle)
    (b / "persona.md").write_text("Run the tests for the code you touch.\n")
    agent = f"""
[[agent]]
name = "wright"
bundle = "{b}"
port = 9301
group = "wright"
engine = "{engine}"
model = "gateway/claude-sonnet-5.5"
{ssh_key}
"""
    deploy = deploy if deploy is not None else f'image = "{IMAGE}"\napi_server = "172.17.0.7:6443"\nwright_image = "{WRIGHT_IMAGE}"'
    return set_file(tmp_path, release, deploy=deploy, extra=agent, seats=seats)


def test_only_the_github_proxy_allows_github_ssh(tmp_path, release, home):
    # A pi wright pushes over SSH through egress-proxy (a Claude Code one through
    # egress-proxy-github-claude); Prudence's proxy needn't allow it for her (Constance on PR 76).
    p = wright_set(tmp_path, release)
    text = p.read_text()
    block = 'name = "prudence"\nfate = "prudence"\nport = 9203\ngroup = "fates"\nengine = "litellm"\nmodel = "gateway/claude-sonnet-5.5"\n'
    assert text.count(block) == 1
    p.write_text(text.replace(block, block.replace('engine = "litellm"', 'engine = "claude-code"').replace('model = "gateway/claude-sonnet-5.5"\n', ""))
                 .replace(', prudence = "openai/claude-sonnet-5.5" }', " }"))
    out = tmp_path / "out"
    assert main(["render", str(p), "-o", str(out), "--profile", "all"]) == 0
    files = {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}
    acls = {d["metadata"]["name"]: yaml.safe_load(d["data"]["acl.yaml"])["default"]["allowed_domains"]
            for d in by_kind(files, "ConfigMap") if "acl.yaml" in d.get("data", {})}
    assert GITHUB_SSH_HOST in acls["egress-proxy"]
    assert GITHUB_SSH_HOST not in acls["egress-proxy-github-claude"]


def render(tmp_path, release, profile="wrights", **kw):
    out = tmp_path / "out"
    assert main(["render", str(wright_set(tmp_path, release, **kw)), "-o", str(out), "--profile", profile]) == 0
    return out, {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}


def bundle_data(files):
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "fates-bundle-wright"]
    return cm["data"]


def test_a_wright_seat_runs_the_wright_image_on_its_rewritten_bundle(tmp_path, release, home):
    _, files = render(tmp_path, release)
    assert "20-seat-wright.yaml" in files
    kinds = [d["kind"] for d in files["20-seat-wright.yaml"]]
    assert kinds == ["NetworkPolicy", "ConfigMap", "Service", "Deployment"]  # the ingress policy first
    spec = pod_specs(files)["wright"]
    (c,) = spec["containers"]
    assert c["image"] == WRIGHT_IMAGE
    home_dir = "/data/fates/homes/wright"  # the state dir as the pod mounts it
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert env["HOME"] == home_dir and env["DAEDALUS_ENGINE"] == "pi"
    assert env["HTTPS_PROXY"].startswith("http://egress-proxy.")
    assert c["command"][-1].endswith(f"exec daedalus run {home_dir}/bundle")
    assert [m["mountPath"] for m in c["volumeMounts"]] == [home_dir, "/bundle", "/ssh/key"]  # its own home only
    # The push key by subPath: copied at start, so apply counts it as read then and rolls the wright.
    assert c["volumeMounts"][-1]["subPath"] == "key"
    assert spec["automountServiceAccountToken"] is False

    data = bundle_data(files)
    agent = yaml.safe_load(data["agent.yaml"])
    assert agent["transports"][0]["host"] == "0.0.0.0"
    pi = agent["engine"]["pi"]
    assert pi["agent_dir"] == f"{home_dir}/pi-agent" and pi["cwd"] == f"{home_dir}/work"
    assert pi["provider"] == "gateway" and pi["env"] == ["GH_HOST", "OPENAI_API_KEY"]
    assert agent["model"]["id"] == "claude-sonnet-5.5"
    models = json.loads(data["models.json"])["providers"]["gateway"]
    assert models["baseUrl"] == "http://192.0.2.15:4000/v1" and models["apiKey"] == "$OPENAI_API_KEY"
    assert data["persona.md"].startswith("Run the tests")
    # ergon issue 61: the repo's own commit checks run on the wright's commits.
    assert data["git-hook"] == githooks.LOADER
    assert f"hooksPath = {home_dir}/git-hooks" in data["gitconfig"]
    assert f"install -m 755 /bundle/git-hook {home_dir}/git-hooks/$n" in c["command"][-1]
    assert "known_hosts|gitconfig|git-hook) ;;" in c["command"][-1]  # the render's own files stay out of bundle/


def test_the_push_key_is_a_secret_and_github_is_reached_over_ssh_through_the_proxy(tmp_path, release, home):
    StateDir("fates").ensure()
    StateDir("fates").write_secret("wright-key", SSH_MARK)
    out, files = render(tmp_path, release)
    text = "".join(f.read_text() for f in out.glob("*.yaml"))
    assert KEY_MARK not in text and "MARKER-ssh-key" not in text
    spec = pod_specs(files)["wright"]
    (ssh,) = [v for v in spec["volumes"] if v["name"] == "ssh"]
    assert ssh["secret"]["secretName"] == "fates-ssh-wright"
    data = bundle_data(files)
    assert "StrictHostKeyChecking yes" in data["ssh_config"]
    assert "ProxyCommand nc -X connect -x egress-proxy.fates.svc.cluster.local:4750 %h %p" in data["ssh_config"]
    assert data["known_hosts"].splitlines() == [f"[{GITHUB_SSH_HOST}]:443 {k}" for k in GITHUB_HOST_KEYS]
    assert "sshCommand = ssh -F /data/fates/homes/wright/.ssh/config" in data["gitconfig"]  # ssh ignores $HOME
    (acl_cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "egress-proxy"]
    assert GITHUB_SSH_HOST in yaml.safe_load(acl_cm["data"]["acl.yaml"])["default"]["allowed_domains"]
    policies = {d["metadata"]["name"]: d["spec"] for d in by_kind(files, "NetworkPolicy")}
    assert any(r["to"][0].get("podSelector", {}).get("matchLabels") == {"app": "egress-proxy"}
               for r in policies["wright-egress"]["egress"])
    assert {"podSelector": {"matchLabels": {"app": "wright"}}} in policies["egress-proxy"]["ingress"][0]["from"]


def test_apply_fills_the_push_key_secret_with_its_trailing_newline(tmp_path, release, home):
    StateDir("fates").ensure()
    StateDir("fates").write_secret("wright-key", SSH_MARK)
    s = load(wright_set(tmp_path, release))
    values = secret_values(s, Render(s, "wrights"))
    assert values["fates-ssh-wright"] == ("key", (SSH_MARK + "\n").encode())


def test_apply_names_a_missing_push_key_by_its_file(tmp_path, release, home):
    from ergon.k8s_apply import ApplyError, apply_secrets
    from test_k8s_apply import FakeKubectl
    s = load(wright_set(tmp_path, release))
    assert secret_values(s, Render(s, "wrights"))["fates-ssh-wright"] == ("key", None)
    k = FakeKubectl(secrets={"fates-cabal", "fates-github", "fates-model-gateway"})
    with pytest.raises(ApplyError) as e:
        apply_secrets(k, s, Render(s, "wrights"))
    assert e.value.code == 78 and "fates-ssh-wright doesn't exist" in str(e.value)
    assert "wright-key ([[agent]] wright ssh_key)" in str(e.value)


def test_without_a_push_key_there_is_no_ssh(tmp_path, release, home):
    _, files = render(tmp_path, release, ssh_key="")
    assert not {"ssh_config", "known_hosts"} & set(bundle_data(files))
    assert "sshCommand" not in bundle_data(files)["gitconfig"] and "name = wright" in bundle_data(files)["gitconfig"]
    assert all(v["name"] != "ssh" for v in pod_specs(files)["wright"]["volumes"])
    (acl_cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "egress-proxy"]
    assert GITHUB_SSH_HOST not in yaml.safe_load(acl_cm["data"]["acl.yaml"])["default"]["allowed_domains"]


def test_the_fates_profile_leaves_the_wright_out(tmp_path, release, home):
    _, files = render(tmp_path, release, profile="fates")
    assert "20-seat-wright.yaml" not in files
    (acl_cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"] == "egress-proxy"]
    assert GITHUB_SSH_HOST not in yaml.safe_load(acl_cm["data"]["acl.yaml"])["default"]["allowed_domains"]


@pytest.mark.parametrize("change, message", [
    ({"deploy": f'image = "{IMAGE}"\napi_server = "172.17.0.7:6443"'}, "needs \\[deploy\\] wright_image"),
    ({"bundle": "name: wright\nengine:\n  litellm: {}\n"}, "needs an engine.pi table"),
    ({"engine": "claude-code"}, "needs an engine.claude_code table"),
    ({"engine": "litellm"}, 'runs on engine = "pi" or "claude-code"'),
])
def test_a_wright_seat_that_cant_run_is_refused(tmp_path, release, home, capsys, change, message):
    kw = dict(change)
    p = wright_set(tmp_path, release, **kw)
    if kw.get("engine") == "claude-code":
        p.write_text(p.read_text().replace('engine = "claude-code"\nmodel = "gateway/claude-sonnet-5.5"',
                                           'engine = "claude-code"'))
    assert main(["render", str(p), "-o", str(tmp_path / "o"), "--profile", "wrights"]) == EX_CONFIG
    assert message.replace("\\", "") in capsys.readouterr().err


def test_a_bundle_with_a_folder_or_a_reserved_name_is_refused(tmp_path, release, home):
    p = wright_set(tmp_path, release)
    (tmp_path / "wright" / "models.json").write_text("{}")
    with pytest.raises(ConfigError, match="the render's own"):
        Render(load(p), "wrights")
    (tmp_path / "wright" / "models.json").unlink()
    (tmp_path / "wright" / "skills").mkdir()
    with pytest.raises(ConfigError, match="is a directory"):
        Render(load(p), "wrights")


def test_a_fate_cant_take_a_push_key(tmp_path, release, home):
    p = set_file(tmp_path, release, model='model = "gateway/claude-sonnet-5.5"\nssh_key = "k"')
    with pytest.raises(ConfigError, match="ssh_key is for wrights"):
        load(p)


def test_the_render_job_reads_the_set_without_its_wrights(tmp_path, release, home):
    _, files = render(tmp_path, release, profile="all")
    (cm,) = [d for d in by_kind(files, "ConfigMap") if "set.toml" in d.get("data", {})]
    text = cm["data"]["set.toml"]
    import tomllib
    raw = tomllib.loads(text)
    assert [a["name"] for a in raw["agent"]] == ["constance", "temperance", "prudence"]
    assert "gateway" in raw["models"] and "fates" in raw
    (tmp_path / "job").mkdir()
    (tmp_path / "job" / "set.toml").write_text(text)
    s = load(tmp_path / "job" / "set.toml")  # loads with no wright bundle on hand
    assert [a.name for a in s.agents] == ["constance", "temperance", "prudence"]


def test_a_changed_config_rolls_the_proxy_and_the_wright(tmp_path, release, home):
    def hashes(files):
        return {d["metadata"]["name"]: d["spec"]["template"]["metadata"]["annotations"]["ergon.tenishai/config-hash"]
                for d in by_kind(files, "Deployment") if d["metadata"]["name"] in ("egress-proxy", "wright")}
    _, with_key = render(tmp_path, release)
    _, without = render(tmp_path, release, ssh_key="")
    a, b = hashes(with_key), hashes(without)
    assert a["egress-proxy"] != b["egress-proxy"] and a["wright"] != b["wright"]
    assert hashes(render(tmp_path, release)[1]) == a  # the same set renders the same hashes


def _stripped(text):
    import tomllib
    from ergon.k8s import fates_only
    return tomllib.loads(fates_only(text))


def test_the_render_job_drops_the_wrights_and_schedules():
    raw = _stripped("""[set]
name = "s"
[[agent]] # a wright
name = "w"
bundle = "/host/w"
[[agent]]   # a Fate
name = "prudence"
fate = "prudence"
[[schedule]]
name = "nightly"
agents = ["w"]
[cabal]
port = 7400
""")
    assert raw == {"set": {"name": "s"}, "cabal": {"port": 7400},
                   "agent": [{"name": "prudence", "fate": "prudence"}]}


def test_ergon_serves_set_file_keeps_the_wrights_without_their_host_bundles():
    import tomllib
    from ergon.k8s import fates_only
    raw = tomllib.loads(fates_only("""[set]
name = "s"
[[agent]]
name = "w"
bundle = "/host/w"
group = "developers"
[[agent]]
name = "d"
archetype = "wright"
group = "developers"
[[agent]]
name = "prudence"
fate = "prudence"
[[schedule]]
name = "nightly"
agents = ["w"]
""", serve=True))
    assert "schedule" not in raw
    assert raw["agent"] == [{"name": "w", "group": "developers", "archetype": "wright"},
                            {"name": "d", "archetype": "wright", "group": "developers"},
                            {"name": "prudence", "fate": "prudence"}]


def test_ergon_serves_set_file_keeps_a_primus_or_nemesis_given_by_bundle_not_a_wright(tmp_path):
    """A bundle that is ergon's primus or nemesis archetype stays that archetype, not a wright, in serve.toml."""
    from ergon.config import is_wright, load
    from ergon.fates import archetype_dir
    from ergon.k8s import fates_only
    text = f"""[set]
name = "s"
[[agent]]
name = "p"
port = 9001
bundle = "{archetype_dir('primus')}"
[[agent]]
name = "n"
port = 9003
bundle = "{archetype_dir('nemesis')}"
[[agent]]
name = "w"
port = 9002
bundle = "/host/w"
tiers = "/host/t.yaml"
"""
    pod = tmp_path / "pod"
    pod.mkdir()
    (pod / "serve.toml").write_text(fates_only(text, serve=True, archetypes={"p": "primus", "n": "nemesis"}))
    assert "tiers" not in (pod / "serve.toml").read_text()
    assert {a.name: is_wright(a) for a in load(pod / "serve.toml").agents} == \
        {"p": False, "n": False, "w": True}


def test_fates_only_takes_any_toml_spelling():
    raw = _stripped('[[ agent ]]\nname = "w"\nbundle = "/h"\n[["agent"]]\nname = "p"\nfate = "p"\n'
                    '[agent.extra]\nkept = 1\n[[ "schedule" ]]\nname = "n"\n[ schedule . metadata ]\nowner = "w"\n')
    assert raw == {"agent": [{"name": "p", "fate": "p", "extra": {"kept": 1}}]}
    assert _stripped('agent = [{ name = "w", bundle = "/h" }, { name = "p", fate = "p" }]\n') == \
        {"agent": [{"name": "p", "fate": "p"}]}


def test_fates_only_keeps_lines_that_only_look_like_headers():
    raw = _stripped('[[schedule]]\nname = "n"\nmessage = """\n[1] first\n[ ] item\n"""\n'
                    'days = [\n  ["mon"],\n]\n[[agent]]\nname = "p"\nfate = "p"\n'
                    'persona_note = """\n[[agent]]\nnot a header\n"""\n')
    assert raw == {"agent": [{"name": "p", "fate": "p", "persona_note": "[[agent]]\nnot a header\n"}]}


def test_a_set_of_wrights_alone_is_refused(tmp_path, release, home, capsys):
    # Its render Job would run `ergon fates` on a set with no Fate, which fails every apply.
    p = wright_set(tmp_path, release, seats=())
    assert main(["render", str(p), "-o", str(tmp_path / "o"), "--profile", "wrights"]) == EX_CONFIG
    assert "at least one agent with `fate =`" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()


def test_fates_only_keeps_any_string_and_key():
    s = "a\U0001F600b \u00e9 \x7f \x01 \\ \" \n tab\t"
    raw = _stripped('[cabal.review]\nlabel = "a\\U0001F600b \\u00e9 \\u007f \\u0001 \\\\ \\" \\n tab\\t"\n')
    assert raw == {"cabal": {"review": {"label": s}}}
    e = "o/\U0001F600"
    raw = _stripped('[cabal.review.repos."o/\\U0001F600"]\n"k\\U0001F600" = { "i\\U0001F600" = 1 }\n'
                    '[[agent]]\nname = "p"\nfate = "p"\n[agent."x\\U0001F600"]\ny = 1\n')
    assert raw == {"cabal": {"review": {"repos": {e: {"k\U0001F600": {"i\U0001F600": 1}}}}},
                   "agent": [{"name": "p", "fate": "p", "x\U0001F600": {"y": 1}}]}


CLAUDE_BUNDLE = """name: wright
transports:
  - kind: a2a
    host: 127.0.0.1
    port: ${ERGON_A2A_PORT}
engine:
  claude_code:
    model: claude-sonnet-5-5
    builtin_tools: [Read, Edit, Bash]
    cwd: ~/working/somewhere
"""


def claude_wright(tmp_path, release, **kw):
    p = wright_set(tmp_path, release, bundle=CLAUDE_BUNDLE, engine="claude-code", **kw)
    p.write_text(p.read_text().replace('engine = "claude-code"\nmodel = "gateway/claude-sonnet-5.5"',
                                       'engine = "claude-code"'))
    return p


def test_a_claude_code_wright_works_on_its_own_login_in_its_home(tmp_path, release, home):
    # ergon issue 45: a wright on the operator's Claude login, as a Claude Code Fate is.
    out = tmp_path / "out"
    assert main(["render", str(claude_wright(tmp_path, release)), "-o", str(out), "--profile", "all"]) == 0
    files = {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}
    (dep,) = [d for d in by_kind(files, "Deployment") if d["metadata"]["name"] == "wright"]
    spec = dep["spec"]["template"]["spec"]
    (c,) = spec["containers"]
    env = {e["name"]: e.get("value") for e in c["env"]}
    seat_home = "/data/fates/homes/wright"
    assert env["DAEDALUS_ENGINE"] == "claude-code"
    assert env["CLAUDE_CONFIG_DIR"] == f"{seat_home}/claude"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert "egress-proxy-github-claude" in env["HTTPS_PROXY"]
    assert not {"OPENAI_API_KEY", "ERGON_MODEL", "OPENAI_API_BASE"} & set(env)  # no gateway
    assert "pi-agent" not in c["command"][-1]
    (init,) = spec["initContainers"]
    assert init["command"][:2] == ["sh", "-c"] and f"{seat_home}/claude" in init["command"]
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"].endswith("-bundle-wright")]
    assert "models.json" not in cm["data"]
    agent = yaml.safe_load(cm["data"]["agent.yaml"])
    assert agent["engine"]["claude_code"]["cwd"] == f"{seat_home}/work"
    assert agent["engine"]["claude_code"]["model"] == "claude-sonnet-5-5"
    assert agent["transports"][0]["host"] == "0.0.0.0"


def test_a_claude_code_wright_pushes_over_ssh_through_the_both_proxy(tmp_path, release, home):
    out = tmp_path / "out"
    assert main(["render", str(claude_wright(tmp_path, release)), "-o", str(out), "--profile", "all"]) == 0
    files = {f.name: list(yaml.safe_load_all(f.read_text())) for f in sorted(out.glob("*.yaml"))}
    acls = {d["metadata"]["name"]: yaml.safe_load(d["data"]["acl.yaml"])["default"]["allowed_domains"]
            for d in by_kind(files, "ConfigMap") if "acl.yaml" in d.get("data", {})}
    assert GITHUB_SSH_HOST in acls["egress-proxy-github-claude"]
    assert GITHUB_SSH_HOST not in acls["egress-proxy"]  # no pi wright pushes in this set
    # each client once: a Claude Code wright isn't also counted as a Claude Code Fate
    (pol,) = [d for d in by_kind(files, "NetworkPolicy") if d["metadata"]["name"] == "egress-proxy-github-claude"]
    froms = [f["podSelector"]["matchLabels"]["app"] for f in pol["spec"]["ingress"][0]["from"]]
    assert sorted(froms) == ["wright"]
    (cm,) = [d for d in by_kind(files, "ConfigMap") if d["metadata"]["name"].endswith("-bundle-wright")]
    assert "egress-proxy-github-claude" in cm["data"]["ssh_config"]
