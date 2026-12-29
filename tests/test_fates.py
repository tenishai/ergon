"""A set's own Fates from a pinned agents release (ergon issue 37).

The release is a local git repo built from copies of tenishai/agents' real seat bundles
(tests/fixtures/agents, from agents main cf86a45), so rendering is checked against the
files it will actually meet.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ergon import EX_CONFIG, fates
from ergon.cli import main
from ergon.config import ConfigError, check_bundle_binds_loopback, load
from ergon.state import StateDir
from ergon.suite import Suite

FIXTURES = Path(__file__).parent / "fixtures" / "agents"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def release(tmp_path, monkeypatch):
    """A tenishai/agents stand-in with a v0.1.0 tag; returns its URL."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    repo = tmp_path / "agents-src"
    shutil.copytree(FIXTURES, repo)
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "release", cwd=repo)
    git("tag", "v0.1.0", cwd=repo)
    return repo


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def set_file(tmp_path, release, extra="post = true", agents=None):
    agents = agents if agents is not None else """
[[agent]]
name = "prudence"
fate = "prudence"
port = 19733
engine = "claude-code"
[[agent]]
name = "temperance"
fate = "temperance"
port = 19731
engine = "claude-code"
"""
    p = tmp_path / "ergon.toml"
    p.write_text(f"""
[set]
name = "wright"
[fates]
agents = "v0.1.0"
repo = "{release}"
python = "/venv/bin/python"
{extra}
{agents}
""")
    return p


def test_a_set_loads_before_its_fates_are_rendered_and_up_refuses_until_they_are(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release)
    s = load(p)
    assert s.fate_seats() == {"prudence": "claude-code", "temperance": "claude-code"}
    assert s.agents[0].bundle == home / "wright" / "fates" / "prudence"
    assert main(["up", str(p)]) == EX_CONFIG
    assert "run `ergon fates <set file>`" in capsys.readouterr().err


def test_fates_renders_each_seat_from_the_pinned_checkout(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    assert "rendered from agents v0.1.0" in capsys.readouterr().out
    state = StateDir("wright")
    co = fates.checkout_dir(state, "v0.1.0")
    sha = git("rev-parse", "HEAD", cwd=release)
    assert fates.read_record(state) == {"tag": "v0.1.0", "sha": sha, "repo": str(release),
                                        "seats": ["prudence", "temperance"]}
    text = (fates.bundle_dir(state, "prudence") / "agent.yaml").read_text()
    assert text.startswith(f"# RENDERED by `ergon fates` from tenishai/agents v0.1.0 ({sha[:7]})")
    spec = yaml.safe_load(text)
    assert spec["card"] == str(co / "prudence" / "agent-card.json")
    assert spec["persona"] == str(co / "prudence" / "persona.md")
    (a2a,) = spec["transports"]
    assert a2a["kind"] == "a2a" and a2a["host"] == "127.0.0.1"
    # Defaults change; the variable stays, so the environment can still override.
    assert spec["memory"]["personal"] == "${PRUDENCE_MEMORY:-techne}"
    assert f"${{PRUDENCE_HOME:-{co / 'prudence'}}}/review_mcp.py" in text
    assert "${PRUDENCE_PYTHON:-/venv/bin/python}" in text
    assert "${PRUDENCE_POST:-1}" in text
    assert f"${{PRUDENCE_GH_TOKEN_FILE:-{state.secrets / 'prudence-gh-token'}}}" in text
    assert "${PRUDENCE_MODEL:-claude-opus-5-6}" in text and "${PRUDENCE_ENGINE:-claude-code}" in text
    # What the claude-code engine actually runs (model.id is only recorded).
    assert spec["engine"]["claude_code"]["model"] == "${PRUDENCE_CLAUDE_MODEL:-claude-opus-5-6}"
    assert f"${{PRUDENCE_WORKSPACES:-{state.root / 'workspaces'}}}" in text
    assert str(Path.home() / "working") not in text  # never the operator's checkout
    tem = yaml.safe_load((fates.bundle_dir(state, "temperance") / "agent.yaml").read_text())
    assert tem["memory"]["personal"] == "${TEMPERANCE_MEMORY:-techne}"
    assert tem["model"]["id"] == "${TEMPERANCE_MODEL:-claude-sonnet-5-6}"
    assert tem["engine"]["claude_code"]["model"] == "${TEMPERANCE_CLAUDE_MODEL:-claude-sonnet-5-6}"
    # A rendered bundle passes the set's own checks, so a load after `ergon fates` reads it.
    s = load(p)
    for a in s.agents:
        check_bundle_binds_loopback(a.bundle, a.name)
    assert fates.check(state, s.fates, s.fate_seats()) == sha


def test_the_checkout_is_the_tag_not_the_branch_tip(tmp_path, release, home):
    """main has moved past the tag before the first clone; the set still gets the tag."""
    tagged = git("rev-parse", "v0.1.0", cwd=release)
    (release / "prudence" / "after.txt").write_text("on main after the release\n")
    git("add", "-A", cwd=release)
    git("commit", "-q", "-m", "after the release", cwd=release)
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    state = StateDir("wright")
    co = fates.checkout_dir(state, "v0.1.0")
    assert git("rev-parse", "HEAD", cwd=co) == tagged
    assert not (co / "prudence" / "after.txt").exists()


@pytest.mark.parametrize("damage", ["move", "dirty", "record"])
def test_up_refuses_a_checkout_or_record_that_no_longer_matches_the_pin(tmp_path, release, home, capsys, damage):
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    state = StateDir("wright")
    co = fates.checkout_dir(state, "v0.1.0")
    if damage == "move":
        (co / "x").write_text("x")
        git("add", "x", cwd=co)
        git("commit", "-q", "-m", "moved", cwd=co)
        want = "not v0.1.0"
    elif damage == "dirty":
        (co / "prudence" / "persona.md").write_text("edited in place\n")
        want = "local changes"
    else:
        rec = fates.fates_dir(state) / fates.RECORD
        rec.write_text(rec.read_text().replace("v0.1.0", "v0.0.9"))
        want = "aren't rendered for agents v0.1.0"
    assert main(["up", str(p)]) == EX_CONFIG
    assert want in capsys.readouterr().err


def test_a_set_with_a_new_seat_must_render_again(tmp_path, release, home, capsys):
    one = """
[[agent]]
name = "prudence"
fate = "prudence"
port = 19733
engine = "claude-code"
"""
    p = set_file(tmp_path, release, agents=one)
    assert main(["fates", str(p)]) == 0
    p = set_file(tmp_path, release)  # temperance added
    assert main(["up", str(p)]) == EX_CONFIG
    assert "run `ergon fates" in capsys.readouterr().err


@pytest.mark.parametrize(("fates_table", "agent", "why"), [
    ('agents = "main"', 'fate = "prudence"', "release tag"),
    ('agents = "v0.1.0"\nmodels = { prudence = 5 }', 'fate = "prudence"', "models must map"),
    ('agents = "v0.1.0"\npost = "yes"', 'fate = "prudence"', "post must be"),
    ('agents = "v0.1.0"\nseats = ["prudence"]', 'fate = "prudence"', "unknown key 'seats'"),
    ('agents = "v0.1.0"\nrunner = "sudo -u runner"', 'fate = "prudence"', "runner must be"),
    ('agents = "v0.1.0"\nrunner = []', 'fate = "prudence"', "runner must be"),
    ('agents = "v0.1.0"\nrunner = ["sudo", "/opt/x}y"]', 'fate = "prudence"', "can't contain"),
    ('agents = "v0.1.0"', 'fate = "clotho"', "fate must be one of"),
    ('agents = "v0.1.0"', 'fate = "prudence"\nbundle = "b"', "either fate or bundle"),
])
def test_bad_fates_config_is_refused(tmp_path, home, fates_table, agent, why):
    p = tmp_path / "ergon.toml"
    table = f"[fates]\n{fates_table}\n" if fates_table else ""
    p.write_text(f'[set]\nname = "wright"\n{table}[[agent]]\nname = "p"\n{agent}\nport = 19733\n')
    with pytest.raises(ConfigError, match=re.escape(why)):
        load(p)


GATEWAY = '[models.gw]\napi_base = "http://gw.example:4000/v1"\nkey_file = "gw.key"\n'


@pytest.mark.parametrize("engine", ['engine = "litellm"\n', ""])
@pytest.mark.parametrize(("source", "model", "named"), [
    ("", "", 'temperance = "openai/<model id>"'),
    (GATEWAY, 'model = "gw/qwen-3"\n', 'temperance = "openai/qwen-3"'),
])
@pytest.mark.parametrize("models", ["", 'models = { prudence = "openai/other" }\n', 'models = { temperance = "" }\n'])
def test_a_fate_off_claude_code_with_no_model_is_refused(tmp_path, home, capsys, engine, source, model, named, models):
    # Issue 100: its bundle would keep a Claude model id, and every review would call Anthropic with no key.
    p = tmp_path / "ergon.toml"
    p.write_text(f'[set]\nname = "s"\n{source}[fates]\n{models}[[agent]]\nname = "t"\nfate = "temperance"\n'
                 f'port = 19741\n{engine}{model}')
    assert main(["check", str(p)]) == EX_CONFIG
    said = capsys.readouterr().err
    assert "[fates] models must name its model" in said and named in said


@pytest.mark.parametrize(("fates_table", "source", "agent"), [
    ('models = { temperance = "openai/qwen-3" }\n', GATEWAY, 'model = "gw/qwen-3"\n'),
    ("", '[models.anthropic]\nkey_file = "a.key"\n', 'model = "anthropic/claude-sonnet-5-5"\n'),
    ("", "", 'engine = "claude-code"\n'),
])
def test_a_fate_with_a_model_it_can_reach_loads(tmp_path, home, fates_table, source, agent):
    p = tmp_path / "ergon.toml"
    p.write_text(f'[set]\nname = "s"\n{source}[fates]\n{fates_table}[[agent]]\nname = "t"\nfate = "temperance"\n'
                 f'port = 19741\n{agent}')
    assert load(p).agents[0].fate == "temperance"


def test_a_seat_bundle_that_moved_on_is_refused_not_half_rendered(tmp_path, release, home, capsys):
    text = (release / "prudence" / "agent.yaml").read_text().replace("${PRUDENCE_MEMORY:-none}", "none")
    (release / "prudence" / "agent.yaml").write_text(text)
    git("commit", "-qam", "memory moved", cwd=release)
    git("tag", "-f", "v0.1.0", cwd=release)
    assert main(["fates", str(set_file(tmp_path, release))]) == EX_CONFIG
    assert "no ${PRUDENCE_MEMORY:-...} to set" in capsys.readouterr().err


def test_a_runner_reaches_prudence_as_a_json_prefix(tmp_path, release, home):
    # agents issue 208: the prefix is JSON inside a double-quoted YAML string.
    p = set_file(tmp_path, release,
                 extra='post = true\nrunner = ["sudo", "-n", "-u", "runner", "/opt/ergon-fates/runner-exec"]')
    assert main(["fates", str(p)]) == 0
    spec = yaml.safe_load((fates.bundle_dir(StateDir("wright"), "prudence") / "agent.yaml").read_text())
    (server,) = spec["tools"]["servers"]
    value = server["env"]["PRUDENCE_RUNNER"]
    assert value.startswith("${PRUDENCE_RUNNER:-") and value.endswith("}")
    assert json.loads(value[len("${PRUDENCE_RUNNER:-"):-1]) == [
        "sudo", "-n", "-u", "runner", "/opt/ergon-fates/runner-exec"]


def test_without_a_runner_prudence_keeps_the_release_default(tmp_path, release, home):
    assert main(["fates", str(set_file(tmp_path, release))]) == 0
    text = (fates.bundle_dir(StateDir("wright"), "prudence") / "agent.yaml").read_text()
    assert '"${PRUDENCE_RUNNER:-}"' in text


def test_a_runner_with_a_release_that_cant_take_it_is_refused(tmp_path, release, home, capsys):
    text = (release / "prudence" / "agent.yaml").read_text().replace('        PRUDENCE_RUNNER: "${PRUDENCE_RUNNER:-}"\n', "")
    (release / "prudence" / "agent.yaml").write_text(text)
    git("commit", "-qam", "no runner", cwd=release)
    git("tag", "-f", "v0.1.0", cwd=release)
    p = set_file(tmp_path, release, extra='post = true\nrunner = ["sudo"]')
    assert main(["fates", str(p)]) == EX_CONFIG
    assert "no ${PRUDENCE_RUNNER:-...} to set" in capsys.readouterr().err


def test_a_release_whose_temperance_cant_take_the_runner_still_renders_and_says_so(tmp_path, release, home, caplog):
    # agents v0.1.4 and earlier (the fixture): Prudence takes the runner, the other two can't.
    p = set_file(tmp_path, release, extra='post = true\nrunner = ["sudo"]')
    with caplog.at_level("WARNING"):
        assert main(["fates", str(p)]) == 0
    assert "temperance can't use [fates] runner" in caplog.text and "prudence can't" not in caplog.text


def test_status_shows_the_pinned_release(tmp_path, release, home, capsys, monkeypatch):
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    capsys.readouterr()
    state = StateDir("wright")
    monkeypatch.setattr(StateDir, "holders", lambda self: [_Holder()])
    monkeypatch.setattr("ergon.cli._pid_alive", lambda pid: True)
    main(["status", "--set", "wright"])
    sha = git("rev-parse", "HEAD", cwd=release)
    assert f"fates: agents v0.1.0 ({sha[:7]}): prudence, temperance" in capsys.readouterr().out
    assert state.root.exists()


class _Holder:
    child, pid, port, started_at = "ergon", 1, None, 0.0


def test_a_set_without_post_leaves_prudence_unable_to_post(tmp_path, release, home):
    assert main(["fates", str(set_file(tmp_path, release, extra=""))]) == 0
    text = (fates.bundle_dir(StateDir("wright"), "prudence") / "agent.yaml").read_text()
    assert "${PRUDENCE_POST:-}" in text and "${PRUDENCE_GH_TOKEN_FILE:-}" in text


def test_models_choose_each_seats_model(tmp_path, release, home):
    extra = 'models = { prudence = "claude-sonnet-5-5" }'
    assert main(["fates", str(set_file(tmp_path, release, extra=extra))]) == 0
    spec = yaml.safe_load((fates.bundle_dir(StateDir("wright"), "prudence") / "agent.yaml").read_text())
    assert spec["engine"]["claude_code"]["model"] == "${PRUDENCE_CLAUDE_MODEL:-claude-sonnet-5-5}"
    assert spec["model"]["id"] == "${PRUDENCE_MODEL:-claude-sonnet-5-5}"


@pytest.mark.parametrize("extra, want", [
    ("", {"prudence": "high", "temperance": "medium"}),
    ('efforts = { prudence = "medium" }', {"prudence": "medium", "temperance": "medium"}),
])
def test_each_claude_code_seat_gets_its_effort(tmp_path, release, home, extra, want):
    s = load(set_file(tmp_path, release, extra=extra))
    suite = Suite(s, StateDir(s.name), None)
    assert {a.name: suite.agent_env(a)["CLAUDE_CODE_EFFORT_LEVEL"] for a in s.agents if a.fate in want} == want


def test_the_built_in_bundles_pass_the_effort_to_claude_code():
    for seat in fates.SEATS:
        spec = yaml.safe_load((fates.builtin_root() / seat / "agent.yaml").read_text())
        assert fates.EFFORT_VAR in spec["engine"]["claude_code"]["env"]


@pytest.mark.parametrize("value", ['{ prudence = "highest" }', '{ primus = "high" }', '"high"'])
def test_an_effort_claude_code_has_no_name_for_is_refused(tmp_path, release, home, value):
    with pytest.raises(ConfigError, match="efforts must map"):
        load(set_file(tmp_path, release, extra=f"efforts = {value}"))


@pytest.mark.parametrize("drift", ["post_off", "other_model", "other_python", "other_engine", "hand_edit"])
def test_up_refuses_a_bundle_that_drifted_from_the_set_file(tmp_path, release, home, capsys, drift):
    # A litellm Fate must name its model, so other_engine names one in both renders and only the engine differs.
    named = '\nmodels = { prudence = "claude-sonnet-5-5" }' if drift == "other_engine" else ""
    p = set_file(tmp_path, release, extra="post = true" + named)
    assert main(["fates", str(p)]) == 0
    if drift == "post_off":
        p = set_file(tmp_path, release, extra="")
    elif drift == "other_model":
        p = set_file(tmp_path, release, extra='post = true\nmodels = { prudence = "claude-sonnet-5-5" }')
    elif drift == "other_python":
        p.write_text(p.read_text().replace('python = "/venv/bin/python"', 'python = "/other/bin/python"'))
    elif drift == "other_engine":
        p.write_text(p.read_text().replace('engine = "claude-code"', 'engine = "litellm"', 1))
    else:
        f = fates.bundle_dir(StateDir("wright"), "prudence") / "agent.yaml"
        f.write_text(f.read_text() + "# edited\n")
    assert main(["up", str(p)]) == EX_CONFIG
    assert "isn't what the set file and agents v0.1.0 render now" in capsys.readouterr().err


def test_a_seat_missing_from_the_release_is_refused(tmp_path, release, home, capsys):
    agents = """
[[agent]]
name = "constance"
fate = "constance"
port = 19735
engine = "claude-code"
"""
    assert main(["fates", str(set_file(tmp_path, release, agents=agents))]) == EX_CONFIG
    assert "has no constance/agent.yaml" in capsys.readouterr().err


def test_a_changed_repo_is_refused_until_the_checkout_is_redone(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    fork = tmp_path / "fork"
    shutil.copytree(release, fork)
    p.write_text(p.read_text().replace(f'repo = "{release}"', f'repo = "{fork}"'))
    assert main(["up", str(p)]) == EX_CONFIG
    assert f"cloned from {release}, but the set file names {fork}" in capsys.readouterr().err
    assert main(["fates", str(p)]) == EX_CONFIG  # never silently keeps the old source
    shutil.rmtree(fates.checkout_dir(StateDir("wright"), "v0.1.0"))
    assert main(["fates", str(p)]) == 0
    assert fates.read_record(StateDir("wright"))["repo"] == str(fork)


def test_a_rendered_default_containing_a_brace_is_refused(tmp_path, release, monkeypatch, capsys):
    # Every default is rendered into ${NAME:-...}, which daedalus ends at the first "}" (ergon
    # issue 148); here it's the state path in PRUDENCE_WORKSPACES.
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "ho}me"))
    assert main(["fates", str(set_file(tmp_path, release))]) == EX_CONFIG
    assert "contains '}'" in capsys.readouterr().err


def test_a_checkout_with_no_origin_is_refused_with_the_remedy(tmp_path, release, home, capsys):
    p = set_file(tmp_path, release)
    assert main(["fates", str(p)]) == 0
    co = fates.checkout_dir(StateDir("wright"), "v0.1.0")
    subprocess.run(["git", "remote", "remove", "origin"], cwd=co, check=True)
    assert main(["fates", str(p)]) == EX_CONFIG
    err = capsys.readouterr().err
    assert "has no origin remote" in err and "remove it and run `ergon fates` again" in err


def test_an_insteadof_rewrite_doesnt_make_the_checkout_look_foreign(tmp_path, release, home, monkeypatch):
    """git's url.<base>.insteadOf rewrites what `get-url` shows; the stored origin is still
    the set file's repo (PR 40 round 3)."""
    alias = "https://example.invalid/agents.git"
    cfg = tmp_path / "gitconfig"
    cfg.write_text(f'[url "{release}"]\n\tinsteadOf = {alias}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    p = set_file(tmp_path, release)
    p.write_text(p.read_text().replace(f'repo = "{release}"', f'repo = "{alias}"'))
    assert main(["fates", str(p)]) == 0
    s = load(p)
    fates.check(StateDir("wright"), s.fates, s.fate_seats())
