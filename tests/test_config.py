import logging
import socket

import pytest

from ergon import EX_CONFIG
from ergon.cli import main
from ergon.config import ConfigError, load


def bundle(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    (d / "agent.yaml").write_text("name: x\n")
    return d


def write(tmp_path, text):
    p = tmp_path / "ergon.toml"
    p.write_text(text)
    return p


def lab(tmp_path, extra_agent="", models=""):
    bundle(tmp_path, "a")
    bundle(tmp_path, "b")
    return write(tmp_path, f"""
[set]
name = "lab"
# tables
{models}
[[agent]]
name = "agent-a"
bundle = "a"
port = 19201
group = "lab"
[[agent]]
name = "agent-b"
bundle = "b"
port = 19202
{extra_agent}
""")


def test_lab_set_loads(tmp_path):
    s = load(lab(tmp_path))
    assert s.name == "lab"
    assert [a.name for a in s.agents] == ["agent-a", "agent-b"]
    assert s.agents[0].bundle == (tmp_path / "a").resolve()
    assert s.ports() == {"cabal": 7400, "agent-a": 19201, "agent-b": 19202}


@pytest.mark.parametrize("table", ["[cabal]", "[models.grip]"])
def test_a_host_key_is_refused(tmp_path, table):
    p = lab(tmp_path)
    p.write_text(f'{table}\nhost = "0.0.0.0"\n' + p.read_text())
    with pytest.raises(ConfigError, match="binds to 127.0.0.1"):
        load(p)


def test_an_agent_host_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="'host' isn't allowed"):
        load(lab(tmp_path, extra_agent='host = "192.0.2.14"'))


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.14", "${ERGON_A2A_HOST}"])
def test_a_bundle_binding_off_loopback_is_refused(tmp_path, host):
    p = lab(tmp_path)
    (tmp_path / "b" / "agent.yaml").write_text(f"name: b\ntransports:\n  - kind: a2a\n    host: '{host}'\n    port: 1\n")
    with pytest.raises(ConfigError, match="binds .* ergon runs every agent on 127.0.0.1"):
        load(p)


def test_a_bundle_on_loopback_or_default_host_loads(tmp_path):
    p = lab(tmp_path)
    (tmp_path / "a" / "agent.yaml").write_text("name: a\ntransports:\n  - kind: a2a\n    host: 127.0.0.1\n")
    (tmp_path / "b" / "agent.yaml").write_text("name: b\ntransports:\n  - kind: a2a\n  - kind: cli\n")
    load(p)


def test_shared_port_is_refused(tmp_path):
    p = lab(tmp_path)
    p.write_text(p.read_text().replace("19202", "19201"))
    with pytest.raises(ConfigError, match="share a port"):
        load(p)


def test_model_must_name_a_declared_source(tmp_path):
    (tmp_path / "1").mkdir()
    (tmp_path / "2").mkdir()
    with pytest.raises(ConfigError, match="models.<source>"):
        load(lab(tmp_path / "1", extra_agent='model = "grip/mimo"'))
    s = load(lab(tmp_path / "2", extra_agent='model = "grip/mimo"',
                 models='[models.grip]\napi_base = "http://192.0.2.202:8000/v1"\ntunnel = "u@h"'))
    assert s.agents[1].model_source == "grip"
    assert s.models["grip"].tunnel == "u@h"


def test_tunnel_needs_an_api_base(tmp_path):
    with pytest.raises(ConfigError, match="needs 'api_base'"):
        load(lab(tmp_path, models='[models.grip]\ntunnel = "u@h"'))


def test_bundle_without_agent_yaml_is_refused(tmp_path):
    p = lab(tmp_path)
    (tmp_path / "b" / "agent.yaml").unlink()
    with pytest.raises(ConfigError, match="no agent.yaml"):
        load(p)


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


def test_check_exits_ex_config_and_names_the_holder(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    cabal, a, b = free_ports(3)
    p = lab(tmp_path)
    p.write_text(p.read_text().replace("19201", str(a)).replace("19202", str(b))
                 .replace("# tables", f"[cabal]\nport = {cabal}"))
    assert main(["check", str(p)]) == 0
    with socket.socket() as held:
        held.bind(("127.0.0.1", a))
        held.listen()
        assert main(["check", str(p)]) == EX_CONFIG
    assert f"agent-a: port {a} is held by another process" in capsys.readouterr().err


def test_check_on_a_broken_file_exits_ex_config(tmp_path):
    assert main(["check", str(write(tmp_path, "[set\n"))]) == EX_CONFIG


def test_the_packaged_lab_set_loads_and_has_no_models():
    from ergon.cli import resolve_set_file

    s = load(resolve_set_file(None))
    assert s.name == "lab-6b"
    assert [(a.name, a.group, a.model) for a in s.agents] == [
        ("agent-a", "lab", None), ("agent-b", "lab", None), ("agent-c", "other", None)]


def test_an_agent_can_run_on_the_claude_code_engine_with_a_tiers_file(tmp_path):
    """ergon issue 22: engine and tiers per agent; tiers resolves against the set file."""
    (tmp_path / "tiers.yaml").write_text("tiers: {}\n")
    s = load(lab(tmp_path, extra_agent='engine = "claude-code"\ntiers = "tiers.yaml"'))
    assert (s.agents[0].engine, s.agents[0].tiers) == ("litellm", None)
    assert (s.agents[1].engine, s.agents[1].tiers) == ("claude-code", (tmp_path / "tiers.yaml").resolve())


@pytest.mark.parametrize("extra, words", [
    ('engine = "codex"', "engine must be one of"),
    ('tiers = "missing.yaml"', "doesn't exist"),
])
def test_a_bad_engine_or_tiers_file_is_refused(tmp_path, extra, words):
    with pytest.raises(ConfigError, match=words):
        load(lab(tmp_path, extra_agent=extra))


def test_a_claude_code_agent_naming_a_model_is_refused(tmp_path):
    models = '[models.anthropic]\n'
    with pytest.raises(ConfigError, match="takes its model from its bundle"):
        load(lab(tmp_path, extra_agent='engine = "claude-code"\nmodel = "anthropic/claude-opus-5-5"', models=models))


@pytest.mark.parametrize("value, ok", [(43200, True), (2.5, True), (0, False), (-1, False), ('"60"', False),
                                       ("true", False), ("inf", False)])
def test_cabal_dispatch_timeout(tmp_path, value, ok):
    p = lab(tmp_path)
    p.write_text(p.read_text().replace("# tables", f"[cabal]\ndispatch_timeout_s = {value}"))
    if ok:
        assert load(p).dispatch_timeout_s == float(value)
    else:
        with pytest.raises(ConfigError, match="dispatch_timeout_s"):
            load(p)


def test_without_a_dispatch_timeout_the_set_holds_none_and_up_supplies_the_default(tmp_path):
    assert load(lab(tmp_path)).dispatch_timeout_s is None


def with_claude_code(tmp_path, table, engine='engine = "claude-code"'):
    p = lab(tmp_path, extra_agent=engine)
    p.write_text(p.read_text().replace("# tables", f"[claude_code]\n{table}"))
    return p


def test_claude_code_config_resolves_against_the_set_file(tmp_path):
    """ergon issue 26: the set's own Claude Code files, copied into its config dir at `up`."""
    (tmp_path / "claude-files").mkdir()
    s = load(with_claude_code(tmp_path, 'config = "claude-files"'))
    assert s.claude_config == (tmp_path / "claude-files").resolve()
    assert s.has_claude_code


def test_without_a_claude_code_table_there_are_no_files_to_copy(tmp_path):
    assert load(lab(tmp_path)).claude_config is None


@pytest.mark.parametrize("table, engine, words", [
    ('config = "missing"', 'engine = "claude-code"', "isn't a directory"),
    ('config_dir = "x"', 'engine = "claude-code"', "unknown key 'config_dir'"),
    ('config = "claude-files"', "", "no agent has engine"),
    ('config = "with-login"', 'engine = "claude-code"', "is a login file"),
])
def test_a_bad_claude_code_table_is_refused(tmp_path, table, engine, words):
    (tmp_path / "claude-files").mkdir()
    (tmp_path / "with-login").mkdir()
    (tmp_path / "with-login" / ".credentials.json").write_text("{}")
    with pytest.raises(ConfigError, match=words):
        load(with_claude_code(tmp_path, table, engine))


@pytest.mark.parametrize("engine, yaml_text, ok", [
    ('engine = "claude-code"', "engine:\n  claude_code:\n    config_dir: ~/.config/x/claude\n", False),
    ('engine = "claude-code"', "engine:\n  claude_code:\n    model: claude-sonnet-5-5\n", True),
    ("", "engine:\n  claude_code:\n    config_dir: ~/.config/x/claude\n", True),  # litellm ignores it
])
def test_a_claude_code_bundle_naming_its_own_config_dir_is_refused(tmp_path, engine, yaml_text, ok):
    """ergon issue 29: daedalus puts the bundle's config_dir in the SDK env, which beats the set's
    CLAUDE_CONFIG_DIR, so the set's dir, login check and files would be bypassed."""
    p = lab(tmp_path, extra_agent=engine)
    (tmp_path / "b" / "agent.yaml").write_text("name: x\n" + yaml_text)
    if ok:
        load(p)
    else:
        with pytest.raises(ConfigError, match="engine.claude_code.config_dir"):
            load(p)


@pytest.mark.parametrize("value, ok", [(604800, True), (60, True), (59, False), (0, False), ('"3600"', False),
                                       ("true", False), (3600.5, False)])
def test_cabal_operator_token_ttl(tmp_path, value, ok):
    p = lab(tmp_path)
    p.write_text(p.read_text().replace("# tables", f"[cabal]\noperator_token_ttl_s = {value}"))
    if ok:
        assert load(p).operator_token_ttl_s == value
    else:
        with pytest.raises(ConfigError, match="operator_token_ttl_s"):
            load(p)


def test_the_operator_login_lasts_30_days_by_default(tmp_path):
    """ergon issue 24: cabal's own default is an hour, and its login code is one-shot."""
    assert load(lab(tmp_path)).operator_token_ttl_s == 30 * 24 * 3600


def _with_limits(tmp_path, table, name="lab"):
    p = lab(tmp_path)
    p.write_text(p.read_text().replace('name = "lab"', f'name = "{name}"', 1) + "\n[limits]\n" + table)
    return load(p)


def test_limits_default_to_two_runs_of_4_cpus_and_16g(tmp_path):
    s = _with_limits(tmp_path, "")
    assert (s.limits.runs, s.limits.cpus, s.limits.memory) == (2, 4.0, "16g")
    assert s.limits.env("lab") == {"MASH_RUN_SET": "lab", "MASH_SET_SLOTS": "2",
                                   "MASH_RUN_CPUS": "4", "MASH_RUN_MEMORY": "16g"}


def test_no_limits_table_means_no_limits(tmp_path):
    assert load(lab(tmp_path)).limits is None


@pytest.mark.parametrize(("table", "why"), [
    ("runs = 0", "runs must be"), ("runs = true", "runs must be"), ("cpus = -1", "cpus must be"),
    ("cpus = nan", "cpus must be"), ("cpus = inf", "cpus must be"),
    ('memory = "lots"', "memory must be"), ('memory = "16 GB"', "memory must be"),
    ("slots = 2", "unknown key 'slots'"),
])
def test_bad_limits_are_refused(tmp_path, table, why):
    with pytest.raises(ConfigError, match=why):
        _with_limits(tmp_path, table)


def test_limits_need_a_set_name_mash_run_can_use(tmp_path):
    with pytest.raises(ConfigError, match="lowercase"):
        _with_limits(tmp_path, "runs = 1", name="Lab_1")


@pytest.mark.parametrize("line, msg", [
    ('review = "on"', "must be a table"),
    ('github_token_secret = "../escape"', "github_token_secret must name a file"),
    ('github_token_secret = ".hidden"', "github_token_secret must name a file"),
    ("github_token_secret = 3", "github_token_secret must name a file"),
    ("review = { github_token_env = 3 }", "github_token_env must name an environment variable"),
    ('review = { github_token_env = "" }', "github_token_env must name an environment variable"),
    ('review = { github_token_env = "A=B" }', "github_token_env must name an environment variable"),
])
def test_bad_review_settings_are_refused(tmp_path, line, msg):
    bundle(tmp_path, "a")
    path = write(tmp_path, f'[set]\nname = "lab"\n[cabal]\n{line}\n[[agent]]\nname = "a"\nbundle = "a"\nport = 19201\n')
    with pytest.raises(ConfigError, match=msg):
        load(path)


@pytest.mark.parametrize("group", ['["a"]', '""', "3"])
def test_a_bad_group_is_refused(tmp_path, group):
    bundle(tmp_path, "a")
    path = write(tmp_path, f'[set]\nname = "lab"\n[[agent]]\nname = "a"\nbundle = "a"\nport = 19201\ngroup = {group}\n')
    with pytest.raises(ConfigError, match="'group' must be a non-empty string"):
        load(path)


# ---- [[schedule]] notify (issue 57) ---------------------------------------------------


def notify_set(tmp_path, notify: str):
    extra = f'[[schedule]]\nname = "n"\nat = "17:00"\nagents = ["agent-a"]\nmessage = "m"\nnotify = {notify}\n'
    return lab(tmp_path, extra_agent=extra)


def test_schedule_notify_naming_a_set_agent_loads(tmp_path):
    [sc] = load(notify_set(tmp_path, '"agent-b"')).schedules
    assert sc.notify == "agent-b"


def test_schedule_notify_defaults_to_none(tmp_path):
    extra = '[[schedule]]\nname = "n"\nat = "17:00"\nagents = ["agent-a"]\nmessage = "m"\n'
    [sc] = load(lab(tmp_path, extra_agent=extra)).schedules
    assert sc.notify is None


@pytest.mark.parametrize("value, msg", [
    ('"nobody"', "notify: no \\[\\[agent\\]\\] named 'nobody'"),
    ('"command:x"', "the set file can't name a cabal notify command"),
    ("3", "'notify' must be a non-empty string"),
    ('["agent-b"]', "'notify' must be a non-empty string"),
])
def test_schedule_notify_is_refused(tmp_path, value, msg):
    with pytest.raises(ConfigError, match=msg):
        load(notify_set(tmp_path, value))


def _with_run(tmp_path, table):
    p = lab(tmp_path)
    p.write_text(p.read_text() + "\n[run]\n" + table)
    return load(p)


def test_run_table_defaults_to_no_commands_and_a_day(tmp_path):
    (tmp_path / "x").mkdir()
    for s in (load(lab(tmp_path)), _with_run(tmp_path / "x", "")):
        assert (s.run.ask_command, s.run.ask_fallback_command, s.run.ask_deadline_h) == (None, None, 24.0)
        assert s.run.ask_max_open == 5


def test_run_table_reads_the_ask_commands_and_deadline(tmp_path):
    s = _with_run(tmp_path, 'ask_command = ["notify", "--to", "{for_whom}", "{question}"]\n'
                            'ask_fallback_command = ["mail", "{id}"]\nask_deadline_h = 0.5\n')
    assert s.run.ask_command == ("notify", "--to", "{for_whom}", "{question}")
    assert s.run.ask_fallback_command == ("mail", "{id}") and s.run.ask_deadline_h == 0.5
    (tmp_path / "y").mkdir()
    assert _with_run(tmp_path / "y", "ask_max_open = 2\n").run.ask_max_open == 2


@pytest.mark.parametrize(("table", "why"), [
    ('ask = "x"', "unknown key 'ask'"),
    ('ask_command = "notify {id}"', "ask_command must be a non-empty list"),
    ("ask_command = []", "ask_command must be a non-empty list"),
    ('ask_command = ["a", 3]', "ask_command must be a non-empty list"),
    ('ask_fallback_command = [""]', "ask_fallback_command must be a non-empty list"),
    ("ask_deadline_h = 0", "ask_deadline_h must be a positive number"),
    ("ask_deadline_h = -1", "ask_deadline_h must be a positive number"),
    ("ask_deadline_h = true", "ask_deadline_h must be a positive number"),
    ('ask_deadline_h = "24"', "ask_deadline_h must be a positive number"),
    ("ask_deadline_h = inf", "ask_deadline_h must be a positive number"),
    ("ask_max_open = 0", "ask_max_open must be a whole number"),
    ("ask_max_open = 2.5", "ask_max_open must be a whole number"),
    ("ask_max_open = true", "ask_max_open must be a whole number"),
])
def test_bad_run_tables_are_refused(tmp_path, table, why):
    with pytest.raises(ConfigError, match=why):
        _with_run(tmp_path, table)


def test_an_old_liminal_table_is_ignored_with_a_warning(tmp_path, caplog):
    """ergon starts no liminal (issue 80); a set file written before still loads."""
    p = lab(tmp_path)
    p.write_text(p.read_text() + '\n[liminal]\nport = 9100\nknowledge = ["archivist"]\n')
    with caplog.at_level(logging.WARNING, logger="ergon.config"):
        s = load(p)
    assert s.ports() == {"cabal": 7400, "agent-a": 19201, "agent-b": 19202}
    assert "[liminal] is ignored" in caplog.text
