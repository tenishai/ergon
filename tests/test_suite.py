import dataclasses

import pytest

from ergon import EX_CONFIG
from ergon import suite as suite_mod
from ergon.config import ConfigError, load
from ergon.state import StateDir
from ergon.suite import NO_MODEL_BASE, NO_MODEL_ID, Suite


class NoStart:
    """A supervisor stand-in that records what would start."""

    def __init__(self):
        self.started = []

    def start_ready(self, spec):
        self.started.append(spec)


def team(tmp_path, platform="linux", extra=""):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "agent.yaml").write_text("name: x\n")
    key = tmp_path / "grip-key"
    key.write_text("grip-secret\n")
    (tmp_path / "ergon.toml").write_text(f"""
[set]
name = "team"
[models.grip]
api_base = "http://192.0.2.202:8000/v1"
key_file = "{key}"
tunnel = "u@192.0.2.202"
[models.anthropic]
key_file = "{key}"
[[agent]]
name = "a"
bundle = "a"
port = 19201
model = "grip/mtplx-mimo"
[[agent]]
name = "b"
bundle = "b"
port = 19202
model = "anthropic/claude-haiku-5-5"
[[agent]]
name = "c"
bundle = "c"
port = 19203
{extra}""")
    s = load(tmp_path / "ergon.toml")
    st = StateDir(s.name, root=tmp_path / "home")
    st.ensure()
    sup = NoStart()
    return Suite(s, st, sup, platform=platform), sup


def test_linux_uses_the_lan_base_and_starts_no_tunnel(tmp_path):
    suite, sup = team(tmp_path, "linux")
    suite.start_tunnels()
    assert sup.started == []
    env = suite.agent_env(suite.s.agents[0], "tok")
    assert env["ERGON_MODEL"] == "openai/mtplx-mimo"
    assert env["ERGON_MODEL_API_BASE"] == "http://192.0.2.202:8000/v1"
    assert env["ERGON_MODEL_KEY"] == "grip-secret"


def test_macos_reaches_a_lan_model_through_an_ssh_tunnel(tmp_path):
    suite, sup = team(tmp_path, "darwin")
    suite.start_tunnels()
    [tunnel] = sup.started
    assert tunnel.argv[0] == "/usr/bin/ssh"
    local = tunnel.argv[tunnel.argv.index("-L") + 1]
    assert local.startswith("127.0.0.1:") and local.endswith(":192.0.2.202:8000")
    assert tunnel.argv[-1] == "u@192.0.2.202"
    base = suite.agent_env(suite.s.agents[0], "tok")["ERGON_MODEL_API_BASE"]
    assert base == f"http://127.0.0.1:{tunnel.port}/v1"


def test_a_hosted_provider_keeps_its_litellm_name(tmp_path):
    suite, _ = team(tmp_path)
    suite.start_tunnels()
    env = suite.agent_env(suite.s.agents[1], "tok")
    assert env["ERGON_MODEL"] == "anthropic/claude-haiku-5-5"
    assert env["ERGON_MODEL_API_BASE"] == ""


def test_a_model_free_agent_gets_the_unreachable_placeholder_and_no_key(tmp_path):
    suite, _ = team(tmp_path)
    suite.start_tunnels()
    env = suite.agent_env(suite.s.agents[2], "tok")
    assert (env["ERGON_MODEL"], env["ERGON_MODEL_API_BASE"]) == (NO_MODEL_ID, NO_MODEL_BASE)
    assert "ERGON_MODEL_KEY" not in env
    assert env["ERGON_LIMINAL_TOKEN"] == "tok"
    assert env["TECHNE_HOME"].endswith("homes/c")


def claude_code_set(tmp_path, cabal="", extra=""):
    (tmp_path / "cc").mkdir()
    (tmp_path / "cc" / "agent.yaml").write_text("name: x\n")
    (tmp_path / "lite").mkdir()
    (tmp_path / "lite" / "agent.yaml").write_text("name: x\n")
    (tmp_path / "tiers.yaml").write_text("tiers: {}\n")
    key = tmp_path / "key"
    key.write_text("sk-secret\n")
    (tmp_path / "ergon.toml").write_text(f"""
[set]
name = "build"
{cabal}
[models.anthropic]
key_file = "{key}"
[[agent]]
name = "cc"
bundle = "cc"
port = 19301
engine = "claude-code"
tiers = "tiers.yaml"
[[agent]]
name = "lite"
bundle = "lite"
port = 19302
model = "anthropic/claude-haiku-5-5"
{extra}
""")
    s = load(tmp_path / "ergon.toml")
    st = StateDir(s.name, root=tmp_path / "home")
    st.ensure()
    sup = NoStart()
    return Suite(s, st, sup, platform="linux"), sup


def test_a_claude_code_agent_gets_its_engine_and_tiers_and_no_key(tmp_path, monkeypatch):
    """ergon issue 22: DAEDALUS_ENGINE and DAEDALUS_TIERS reach a claude-code agent, and no
    API key ever does; a litellm agent in the same set gets neither engine variable."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-the-shell")
    suite, _ = claude_code_set(tmp_path)
    suite.start_tunnels()
    cc = suite.agent_env(suite.s.agents[0], "tok")
    assert cc["DAEDALUS_ENGINE"] == "claude-code"
    assert cc["DAEDALUS_TIERS"] == str((tmp_path / "tiers.yaml").resolve())
    assert not any(k.startswith("ANTHROPIC") for k in cc)
    assert "ERGON_MODEL_KEY" not in cc
    lite = suite.agent_env(suite.s.agents[1], "tok")
    # Told litellm explicitly, so a tiers file can't move it onto Claude Code (PR 23 review).
    assert lite["DAEDALUS_ENGINE"] == "litellm"
    assert "DAEDALUS_TIERS" not in lite and "CLAUDE_CONFIG_DIR" not in lite
    assert "ANTHROPIC_API_KEY" not in lite


@pytest.mark.parametrize("operator_dir", [None, "/cfg/operator"])
def test_a_claude_code_agent_gets_the_sets_config_dir_not_the_operators(tmp_path, monkeypatch, operator_dir):
    """ergon issue 26: whatever the operator's shell has, the agent gets ~/.ergon/<set>/claude."""
    if operator_dir:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", operator_dir)
    else:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    suite, _ = claude_code_set(tmp_path)
    env = suite.agent_env(suite.s.agents[0], "tok")
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "home" / "build" / "claude")


def logged_in(monkeypatch, answer):
    seen = []
    monkeypatch.setattr(suite_mod, "claude_logged_in", lambda cfg: seen.append(cfg) or answer)
    return seen


def test_up_copies_the_sets_claude_files_and_keeps_the_login(tmp_path, monkeypatch):
    """The set's files are copied over what is there; anything else (the login) stays."""
    template = tmp_path / "claude-files"
    (template / "hooks").mkdir(parents=True)
    (template / "CLAUDE.md").write_text("build rules v2\n")
    (template / "hooks" / "guard.py").write_text("# guard\n")
    suite, _ = claude_code_set(tmp_path, extra='[claude_code]\nconfig = "claude-files"')
    cfg = suite.state.claude_config
    cfg.mkdir()
    (cfg / "CLAUDE.md").write_text("build rules v1\n")
    (cfg / ".credentials.json").write_text("{}")
    seen = logged_in(monkeypatch, True)
    suite.prepare_claude_config()
    assert seen == [cfg]
    assert (cfg / "CLAUDE.md").read_text() == "build rules v2\n"
    assert (cfg / "hooks" / "guard.py").exists()
    assert (cfg / ".credentials.json").read_text() == "{}"
    assert cfg.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("rc, ok", [(0, True), (1, False)])
def test_the_login_check_runs_in_the_agents_environment(tmp_path, monkeypatch, rc, ok):
    """An API key or token in the operator's shell makes `claude auth status` exit 0 for an
    empty dir; the agent never gets one, so the check mustn't either (PR 28 review)."""
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.setenv(k, "fake")
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)
    seen = []
    monkeypatch.setattr(suite_mod.subprocess, "run",
                        lambda argv, **kw: seen.append((argv, kw["env"])) or type("R", (), {"returncode": rc})())
    assert suite_mod.claude_logged_in(tmp_path / "cfg") is ok
    [(argv, env)] = seen
    assert argv == ["claude", "auth", "status"]
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")
    assert not any(k.startswith(("ANTHROPIC", "CLAUDE_CODE")) for k in env)


def test_up_refuses_a_config_dir_without_a_login(tmp_path, monkeypatch):
    logged_in(monkeypatch, False)
    suite, sup = claude_code_set(tmp_path)
    with pytest.raises(ConfigError, match="ergon login"):
        suite.prepare_claude_config()
    assert sup.started == []


def test_a_set_without_claude_code_agents_gets_no_config_dir(tmp_path, monkeypatch):
    seen = logged_in(monkeypatch, False)
    suite, _ = team(tmp_path)
    suite.prepare_claude_config()
    assert seen == []
    assert not suite.state.claude_config.exists()


def test_ergon_login_logs_in_the_sets_config_dir(tmp_path, monkeypatch):
    from ergon import cli
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake")
    suite, _ = claude_code_set(tmp_path)
    monkeypatch.setattr(cli, "tool", lambda name: name)
    monkeypatch.setattr(cli, "StateDir", lambda name: suite.state)
    seen = []
    monkeypatch.setattr(cli.os, "execvpe", lambda prog, argv, env: seen.append((argv, env)))
    assert cli.main(["login", str(tmp_path / "ergon.toml")]) == 0
    [(argv, env)] = seen
    assert argv == ["claude", "auth", "login"]
    assert env["CLAUDE_CONFIG_DIR"] == str(suite.state.claude_config)
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert suite.state.claude_config.is_dir()


def test_ergon_login_refuses_a_set_without_claude_code_agents(tmp_path, capsys):
    from ergon import cli
    team(tmp_path)
    assert cli.main(["login", str(tmp_path / "ergon.toml")]) == EX_CONFIG
    assert "no claude-code agent" in capsys.readouterr().err


def test_the_dispatch_timeout_reaches_cabal(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)  # no suite installed here
    suite, sup = claude_code_set(tmp_path, cabal="[cabal]\ndispatch_timeout_s = 600")
    suite.start_cabal()
    [cabal] = [c for c in sup.started if c.name == "cabal"]
    assert cabal.env["CABAL_DISPATCH_TIMEOUT_S"] == "600.0"


def test_the_operator_login_lifetime_reaches_cabals_identity(tmp_path):
    """ergon issue 24: cabal reads operator_token_ttl_seconds from its identity.toml."""
    import tomllib

    suite, _ = claude_code_set(tmp_path, cabal="[cabal]\noperator_token_ttl_s = 604800")
    suite.state.ensure()
    cabal = tomllib.loads(suite.write_identity().read_text())["cabal"]
    assert cabal["operator_token_ttl_seconds"] == 604800
    (tmp_path / "d").mkdir()
    default, _ = claude_code_set(tmp_path / "d")
    default.state.ensure()
    assert tomllib.loads(default.write_identity().read_text())["cabal"]["operator_token_ttl_seconds"] == 30 * 24 * 3600


def test_without_a_dispatch_timeout_cabal_gets_the_long_default(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)  # no suite installed here
    suite, sup = claude_code_set(tmp_path)
    suite.start_cabal()
    [cabal] = [c for c in sup.started if c.name == "cabal"]
    assert cabal.env["CABAL_DISPATCH_TIMEOUT_S"] == "43200.0"
    assert (suite.state.cabal_home / suite_mod.DISPATCH_TIMEOUT_FILE).read_text() == "43200.0\n"


def test_a_litellm_agent_gets_its_tiers_file_too(tmp_path):
    """docs/reference.md says tiers sets DAEDALUS_TIERS for any agent, not only claude-code ones."""
    suite, _ = claude_code_set(tmp_path)
    p = tmp_path / "ergon.toml"
    p.write_text(p.read_text().replace('model = "anthropic/claude-haiku-5-5"', 'tiers = "tiers.yaml"'))
    s = load(p)
    env = Suite(s, suite.state, suite.sup, platform="linux").agent_env(s.agents[1], "tok")
    assert (env["DAEDALUS_ENGINE"], env["DAEDALUS_TIERS"]) == ("litellm", str((tmp_path / "tiers.yaml").resolve()))


def test_ergon_cbl_passes_the_sets_dispatch_timeout(tmp_path, monkeypatch):
    """cbl reads CABAL_DISPATCH_TIMEOUT_S too, so `ergon cbl` sends the set's value; an
    exported one wins, and a set without one sends the 12-hour default, 43200 (for issue 48's
    run; the orphan is cabal issue 532)."""
    from ergon import cli
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)
    monkeypatch.setattr(cli, "tool", lambda name: name)
    monkeypatch.setattr(cli, "StateDir", lambda name: suite.state)
    seen = []
    monkeypatch.setattr(cli.os, "execvpe", lambda prog, argv, env: seen.append(env))
    monkeypatch.delenv("CABAL_DISPATCH_TIMEOUT_S", raising=False)
    suite, _ = claude_code_set(tmp_path, cabal="[cabal]\ndispatch_timeout_s = 600")
    suite.start_cabal()
    args = type("A", (), {"set": "build", "cbl_args": ["dispatch", "cc", "hi"]})()
    cli.cmd_cbl(args)
    assert seen[-1]["CABAL_DISPATCH_TIMEOUT_S"] == "600.0"
    monkeypatch.setenv("CABAL_DISPATCH_TIMEOUT_S", "99")
    cli.cmd_cbl(args)
    assert seen[-1]["CABAL_DISPATCH_TIMEOUT_S"] == "99"
    monkeypatch.delenv("CABAL_DISPATCH_TIMEOUT_S")
    suite.s = dataclasses.replace(suite.s, dispatch_timeout_s=None)
    suite.start_cabal()
    cli.cmd_cbl(args)
    assert seen[-1]["CABAL_DISPATCH_TIMEOUT_S"] == "43200.0"  # the default, same as cabal got


def test_only_an_agent_that_asks_colleagues_gets_a_pass(tmp_path, monkeypatch):
    """The pass sits in the agent's environment, where its Bash tool can read it and call
    cabal directly, so only a bundle with `tools.provider: colleagues` gets one."""
    suite, _ = team(tmp_path)
    (tmp_path / "a" / "agent.yaml").write_text("name: x\ntools:\n  provider: colleagues\n")
    (tmp_path / "b" / "agent.yaml").write_text('name: x\ntools:\n  provider: "${P:-colleagues}"\n')
    calls = []
    monkeypatch.setattr(suite, "cbl", lambda *a, **k: calls.append(a) or "a.b.c\n")
    assert suite.mint_colleague_tokens() == {"a": "a.b.c"}
    [first] = calls
    assert first[:2] == ("token", "mint-service")
    assert first[first.index("--sub") + 1] == "agent:a"
    assert first[first.index("--scope") + 1] == "colleague"
    assert first[first.index("--aud") + 1] == "cabal-core"
    assert "--persona" not in first


def test_the_pass_reaches_only_the_agent_it_was_minted_for(tmp_path):
    suite, _ = team(tmp_path)
    suite.start_tunnels()
    env = suite.agent_env(suite.s.agents[2], "tok", "colleague-tok")
    assert env["ERGON_COLLEAGUE_TOKEN"] == "colleague-tok"
    assert env["ERGON_CABAL_URL"] == suite.cabal_url
    assert env["ERGON_LIMINAL_TOKEN"] == "tok"
    assert "ERGON_COLLEAGUE_TOKEN" not in suite.agent_env(suite.s.agents[1], "tok")


def test_a_cbl_that_prints_no_jwt_fails_the_colleague_mint(tmp_path, monkeypatch):
    suite, _ = team(tmp_path)
    (tmp_path / "a" / "agent.yaml").write_text("name: x\ntools:\n  provider: colleagues\n")
    monkeypatch.setattr(suite, "cbl", lambda *a, **k: "no token here\n")
    with pytest.raises(suite_mod.ChildFailed):
        suite.mint_colleague_tokens()


def test_a_set_without_limits_leaves_mash_run_alone(tmp_path):
    suite, _ = team(tmp_path)
    assert not [k for k in suite.agent_env(suite.s.agents[0], "tok") if k.startswith("MASH_")]


def test_a_set_with_limits_tells_each_agents_mash_run(tmp_path):
    suite, _ = team(tmp_path, extra='[limits]\nruns = 3\ncpus = 2.5\nmemory = "8G"\n')
    env = suite.agent_env(suite.s.agents[2], "tok")
    assert {k: env[k] for k in env if k.startswith("MASH_")} == {
        "MASH_RUN_SET": "team", "MASH_SET_SLOTS": "3", "MASH_RUN_CPUS": "2.5", "MASH_RUN_MEMORY": "8g"}


REVIEW = '''[cabal]
github_token_secret = "gh-token"
[cabal.review]
enabled = true
prepare_command = ["/a/fates-dispatch.sh", "--prepare-only", "--notes", "{notes}", "{seat}", "{repo}"]
review_logins = { prudence = "prudence-tenishai" }
max_running = 1
watch_poll_seconds = 120.5
[cabal.review.repos."tenishai/techne-next"]
merge = false
seats = ["temperance", "prudence"]
'''


def test_the_review_table_reaches_cabals_identity_as_given_when_no_cleanup_is_derived(tmp_path):
    """cabal issue 399: [cabal.review] in the set file is [review] in identity.toml. Its
    fates-dispatch.sh has no fates-cleanup.sh beside it, so nothing is added (issue 55)."""
    import tomllib

    suite, _ = claude_code_set(tmp_path, cabal=REVIEW)
    suite.state.ensure()
    raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"] == tomllib.loads(REVIEW)["cabal"]["review"]
    assert raw["cabal"]["port"] == suite.s.cabal_port
    assert "github_token_secret" not in raw["cabal"] and "review" not in raw["cabal"]


def test_without_a_review_table_identity_has_none(tmp_path):
    import tomllib

    suite, _ = claude_code_set(tmp_path)
    suite.state.ensure()
    assert "review" not in tomllib.loads(suite.write_identity().read_text())


def fates_review(scripts, cleanup=""):
    """A [cabal.review] whose prepare_command runs fates-dispatch.sh --prepare-only from
    `scripts`, through env so FATES_WORKSPACES is set, as a real set does."""
    return f'''
[cabal.review]
enabled = true
prepare_command = ["env", "FATES_WORKSPACES=/ws root", "{scripts}/fates-dispatch.sh", "--prepare-only", "{{seat}}", "{{repo}}"]
{cleanup}
[cabal.review.repos."tenishai/techne-next"]
seats = ["prudence"]
'''


def fates_scripts(tmp_path, cleanup=True):
    scripts = tmp_path / "agents" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "fates-dispatch.sh").write_text("#!/bin/sh\n")
    if cleanup:
        (scripts / "fates-cleanup.sh").write_text("#!/bin/sh\n")
    return scripts


def test_cleanup_command_derived_from_a_prepare_only_prepare_command(tmp_path, caplog):
    """Issue 55: the env prefix is kept, so fates-cleanup.sh checks the same FATES_WORKSPACES."""
    import tomllib

    scripts = fates_scripts(tmp_path)
    suite, _ = claude_code_set(tmp_path, cabal=fates_review(scripts))
    suite.state.ensure()
    with caplog.at_level("WARNING", logger="ergon.suite"):
        raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"]["cleanup_command"] == [
        "env", "FATES_WORKSPACES=/ws root", f"{scripts}/fates-cleanup.sh", "{workspace}"]
    assert raw["review"]["repos"]["tenishai/techne-next"]["seats"] == ["prudence"]
    assert "cleanup_command" not in suite.s.cabal_review  # the set's table isn't changed
    assert not caplog.records


def test_cleanup_command_from_a_bare_fates_dispatch_is_found_on_path(tmp_path, monkeypatch):
    import tomllib

    fates_scripts(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "agents" / "scripts"))
    (tmp_path / "agents" / "scripts" / "fates-cleanup.sh").chmod(0o755)
    review = '[cabal.review]\nprepare_command = ["fates-dispatch.sh", "--prepare-only", "{seat}"]\n'
    suite, _ = claude_code_set(tmp_path, cabal=review)
    suite.state.ensure()
    raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"]["cleanup_command"] == ["fates-cleanup.sh", "{workspace}"]


def test_a_given_cleanup_command_is_kept(tmp_path, caplog):
    import tomllib

    scripts = fates_scripts(tmp_path)
    given = 'cleanup_command = ["/bin/echo", "{workspace}"]'
    suite, _ = claude_code_set(tmp_path, cabal=fates_review(scripts, given))
    suite.state.ensure()
    with caplog.at_level("WARNING", logger="ergon.suite"):
        raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"]["cleanup_command"] == ["/bin/echo", "{workspace}"]
    assert not caplog.records


def test_an_empty_given_cleanup_command_is_kept_with_a_warning(tmp_path, caplog):
    import tomllib

    scripts = fates_scripts(tmp_path)
    suite, _ = claude_code_set(tmp_path, cabal=fates_review(scripts, "cleanup_command = []"))
    suite.state.ensure()
    with caplog.at_level("WARNING", logger="ergon.suite"):
        raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"]["cleanup_command"] == []
    assert "keeps every review's workspace" in caplog.text


@pytest.mark.parametrize("prepare", [
    '["@/fates-dispatch.sh", "{seat}", "{repo}"]',            # sends the review itself
    '["@/my-prepare.sh", "--prepare-only", "{seat}"]',        # not fates-dispatch.sh
    '["--prepare-only", "@/fates-dispatch.sh", "{seat}"]',    # the flag isn't the script's
    'NO_CLEANUP_SCRIPT',                                       # fates-cleanup.sh isn't beside it
])
def test_no_cleanup_command_derived_warns(tmp_path, caplog, prepare):
    """@ is a scripts dir holding both scripts, so only the case's own flaw stops the derivation."""
    import tomllib

    scripts = fates_scripts(tmp_path, cleanup=prepare != "NO_CLEANUP_SCRIPT")
    (scripts / "my-prepare.sh").write_text("#!/bin/sh\n")
    if prepare == "NO_CLEANUP_SCRIPT":
        prepare = '["@/fates-dispatch.sh", "--prepare-only", "{seat}"]'
    prepare = prepare.replace("@", str(scripts))
    suite, _ = claude_code_set(tmp_path, cabal=f"[cabal.review]\nprepare_command = {prepare}\n")
    suite.state.ensure()
    with caplog.at_level("WARNING", logger="ergon.suite"):
        raw = tomllib.loads(suite.write_identity().read_text())
    assert "cleanup_command" not in raw["review"]
    assert "no cleanup_command" in caplog.text and "keeps every review's workspace" in caplog.text


def test_no_prepare_command_means_no_cleanup_command_and_no_warning(tmp_path, caplog):
    import tomllib

    suite, _ = claude_code_set(tmp_path, cabal="[cabal.review]\nenabled = false\n")
    suite.state.ensure()
    with caplog.at_level("WARNING", logger="ergon.suite"):
        raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["review"] == {"enabled": False}
    assert not caplog.records


def test_awkward_review_strings_survive_the_round_trip(tmp_path):
    import tomllib

    from ergon.suite import toml_tables

    table = {"a": 'quote " back \\ tab \t nl \n é del \x7f nul \x00', "k.dotted": [1, 2.5, True],
             "t": {"x y": {"z": "w"}}}
    assert tomllib.loads(toml_tables("review", table))["review"] == table


def test_toml_dates_and_times_survive_the_round_trip():
    import tomllib

    from ergon.suite import toml_tables

    table = tomllib.loads("d = 2026-11-13\nt = 23:30:00\nlocal = 2026-11-13T23:30:00\n"
                          "at = 2026-11-13T23:30:00-05:00\n")
    assert tomllib.loads(toml_tables("review", table))["review"] == table


def test_the_review_token_reaches_cabals_daemon_only(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)  # no suite installed here
    suite, sup = claude_code_set(tmp_path, cabal=REVIEW)
    suite.state.ensure()
    suite.state.write_secret("gh-token", "ghp_x\n")
    suite.start_cabal()
    [cabal] = [c for c in sup.started if c.name == "cabal"]
    assert cabal.env["CABAL_GITHUB_TOKEN"] == "ghp_x"
    assert "CABAL_GITHUB_TOKEN" not in suite.cabal_env()  # cbl and agents don't get it


def test_the_review_token_follows_github_token_env(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)
    suite, sup = claude_code_set(tmp_path, cabal=REVIEW.replace("enabled = true", 'enabled = true\ngithub_token_env = "GH_REVIEW"'))
    suite.state.ensure()
    suite.state.write_secret("gh-token", "ghp_x")
    suite.start_cabal()
    [cabal] = [c for c in sup.started if c.name == "cabal"]
    assert cabal.env["GH_REVIEW"] == "ghp_x" and "CABAL_GITHUB_TOKEN" not in cabal.env


def test_a_missing_review_token_stops_cabals_start(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)
    suite, sup = claude_code_set(tmp_path, cabal=REVIEW)
    suite.state.ensure()
    with pytest.raises(ConfigError, match="gh-token is missing or empty"):
        suite.start_cabal()
    assert not [c for c in sup.started if c.name == "cabal"]


def test_agent_groups_reach_cabal_as_groups_in_set_order(tmp_path):
    """tenishai/cabal issue 423: cabal starts a group task on the first idle member of [groups]."""
    import tomllib

    grouped = '\n[[agent]]\nname = "lite2"\nbundle = "lite"\nport = 19303\ngroup = "coders"\n' \
              'model = "anthropic/claude-haiku-5-5"\n'
    suite, _ = claude_code_set(tmp_path, extra=grouped)
    suite.state.ensure()
    raw = tomllib.loads(suite.write_identity().read_text())
    assert raw["groups"] == {"coders": ["lite2"]}


def test_groups_keep_set_file_order(tmp_path):
    import dataclasses
    import tomllib

    suite, _ = claude_code_set(tmp_path)
    agents = tuple(dataclasses.replace(a, group="g") for a in suite.s.agents)
    suite.s = dataclasses.replace(suite.s, agents=agents)
    suite.state.ensure()
    assert tomllib.loads(suite.write_identity().read_text())["groups"] == {"g": ["cc", "lite"]}


def test_without_groups_identity_has_none(tmp_path):
    import tomllib

    suite, _ = claude_code_set(tmp_path)
    suite.state.ensure()
    assert "groups" not in tomllib.loads(suite.write_identity().read_text())


# ---- the token meter (tenishai/cabal issue 394) ----------------------------------------


def metered_set(tmp_path, cabal_extra="", meter_line="meter = true", grip_extra="", platform="linux"):
    for name in ("cc", "lan", "free"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "agent.yaml").write_text("name: x\n")
    (tmp_path / "ergon.toml").write_text(f"""
[set]
name = "build"
[cabal]
{meter_line}
{cabal_extra}
[models.grip]
api_base = "http://192.0.2.202:8000/v1"
{grip_extra}
[[agent]]
name = "cc"
bundle = "cc"
port = 19401
engine = "claude-code"
[[agent]]
name = "lan"
bundle = "lan"
port = 19402
model = "grip/mtplx-mimo"
[[agent]]
name = "free"
bundle = "free"
port = 19403
""")
    s = load(tmp_path / "ergon.toml")
    st = StateDir(s.name, root=tmp_path / "home")
    st.ensure()
    return Suite(s, st, NoStart(), platform=platform)


def test_meter_points_each_agent_at_cabal(tmp_path):
    suite = metered_set(tmp_path)
    suite.start_tunnels()
    cc, lan, free = (suite.agent_env(a, "tok") for a in suite.s.agents)
    key_cc = suite.state.read_secret("meter-cc.key")
    key_lan = suite.state.read_secret("meter-lan.key")
    assert key_cc and key_lan and key_cc != key_lan
    assert cc["ANTHROPIC_BASE_URL"] == f"{suite.cabal_url}/meter/{key_cc}"
    assert lan["ERGON_MODEL_API_BASE"] == f"{suite.cabal_url}/meter/{key_lan}"
    assert lan["ERGON_MODEL"] == "openai/mtplx-mimo"
    assert "ANTHROPIC_BASE_URL" not in lan
    # A model-free agent makes no model calls, so it isn't metered.
    assert free["ERGON_MODEL_API_BASE"] == NO_MODEL_BASE
    assert suite.state.read_secret("meter-free.key") is None


def test_meter_table_reaches_cabal_with_hashes_only(tmp_path):
    import hashlib
    import tomllib

    suite = metered_set(tmp_path, "meter_task_budget = 500000\nmeter_root_budget = 2000000")
    suite.start_tunnels()
    text = suite.write_identity().read_text()
    meter = tomllib.loads(text)["meter"]
    key = suite.meter_key(suite.s.agents[0])
    assert key not in text
    assert meter["enabled"] is True
    assert (meter["task_budget"], meter["root_budget"]) == (500000, 2000000)
    assert meter["agents"] == {
        "cc": {"key_sha256": hashlib.sha256(key.encode()).hexdigest(), "upstream": "https://api.anthropic.com"},
        "lan": {"key_sha256": hashlib.sha256(suite.meter_key(suite.s.agents[1]).encode()).hexdigest(),
                "upstream": "http://192.0.2.202:8000/v1"},
    }


def test_meter_forwards_a_tunnelled_source_to_the_tunnel(tmp_path):
    """Prudence on ergon PR 50: on macOS the meter's upstream is the tunnel's local end,
    which cabal can reach, not the LAN address it can't."""
    import tomllib

    suite = metered_set(tmp_path, grip_extra='tunnel = "u@192.0.2.202"', platform="darwin")
    suite.start_tunnels()
    [tunnel] = suite.sup.started
    upstream = tomllib.loads(suite.write_identity().read_text())["meter"]["agents"]["lan"]["upstream"]
    assert upstream == f"http://127.0.0.1:{tunnel.port}/v1"


def test_meter_keys_survive_a_restart(tmp_path):
    suite = metered_set(tmp_path)
    suite.start_tunnels()
    first = suite.agent_env(suite.s.agents[0], "tok")["ANTHROPIC_BASE_URL"]
    again = Suite(suite.s, suite.state, NoStart(), platform="linux")
    again.start_tunnels()
    assert again.agent_env(suite.s.agents[0], "tok")["ANTHROPIC_BASE_URL"] == first


def test_without_meter_nothing_changes(tmp_path):
    import tomllib

    suite, _ = claude_code_set(tmp_path)
    suite.start_tunnels()
    assert "ANTHROPIC_BASE_URL" not in suite.agent_env(suite.s.agents[0], "tok")
    assert "meter" not in tomllib.loads(suite.write_identity().read_text())


def test_meter_refuses_a_litellm_source_with_no_base(tmp_path):
    with pytest.raises(ConfigError, match="has no api_base"):
        claude_code_set(tmp_path, cabal="[cabal]\nmeter = true")


@pytest.mark.parametrize("meter_line, extra, msg", [
    ("meter = 1", "", "meter must be true or false"),
    ("meter = true", "meter_task_budget = 0", "positive whole number"),
    ("", "meter_task_budget = 10", "needs meter = true"),
    ("meter = true", "meter_root_budget = 10", "needs meter_task_budget"),
])
def test_meter_settings_are_checked(tmp_path, meter_line, extra, msg):
    with pytest.raises(ConfigError, match=msg):
        metered_set(tmp_path, extra, meter_line)


def test_liminal_gets_cabal_url_and_a_secrets_fetch_token(tmp_path, monkeypatch):
    """liminal resolves each caller's credentials from this set's cabal, which the cabal
    handler needs for its per-persona dispatch tokens (liminal issue 189)."""
    suite, sup = team(tmp_path)
    monkeypatch.setattr(suite_mod, "tool", lambda name: name)  # no suite installed here
    calls = []
    monkeypatch.setattr(suite, "cbl", lambda *a, **k: calls.append(a) or "x.y.z\n")
    suite.start_liminal()
    [spec] = [c for c in sup.started if c.name == "liminal"]
    argv = list(spec.argv)
    assert argv[argv.index("--cabal-url") + 1] == suite.cabal_url
    assert spec.env["LIMINAL_CABAL_TOKEN"] == "x.y.z"
    [mint] = calls
    assert mint[:2] == ("token", "mint-service")
    assert mint[mint.index("--scope") + 1] == "secrets-fetch"
    assert mint[mint.index("--aud") + 1] == "cabal-core"
    assert mint[mint.index("--sub") + 1] == "service:liminal-team"
    assert "--persona" not in mint


def test_an_agent_that_isnt_a_fate_gets_the_commit_hooks(tmp_path):
    """ergon issue 61: core.hooksPath through git's environment, at an installed loader."""
    import dataclasses

    from ergon import githooks

    suite, _ = team(tmp_path, "linux")
    env = suite.agent_env(suite.s.agents[2], "tok")
    hooks = suite.state.root / "git-hooks"
    assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_0"] == str(hooks)
    assert sorted(p.name for p in hooks.iterdir()) == sorted(githooks.NAMES)
    fate = suite.agent_env(dataclasses.replace(suite.s.agents[2], fate="prudence"), "tok")
    assert "GIT_CONFIG_KEY_0" not in fate
