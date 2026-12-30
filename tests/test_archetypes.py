"""The archetypes ergon ships (ergon issue 178, step 4): the primus and the wright bundles,
and the no-house-details rule over every archetype."""
import json
import re
import tomllib
import shutil

import pytest
import yaml

from ergon import fates
from ergon.cli import main

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s_wright import wright_set

ROOT = fates.builtin_root().parent
LEDGER = ["ledger." + n for n in ("create_task", "outcome", "review", "inbox", "answer", "ask", "brief",
                                   "finish", "consult", "wait_for", "propose_plan",
                                   "plan", "record_pr", "run_check", "block_issue")]
LEDGER_ENV = ["ERGON_CABAL_URL", "ERGON_LEDGER_TOKEN", "ERGON_RUN_ID", "ERGON_PRIMUS", "ERGON_ROOT_TASK",
              "ERGON_ROOT_TASK_FILE", "ERGON_FINISH_FILE", "ERGON_PRIMUS_SUB",
              "ERGON_CONSULT_TIMEOUT_S"]
A2A = {"kind": "a2a", "host": "127.0.0.1", "port": "${ERGON_A2A_PORT}",
       "auth": {"jwks_url": "${ERGON_JWKS_URL}", "issuer": "${ERGON_ISSUER}", "audience": "${ERGON_AUDIENCE}"}}
# What must never ship in a public package: our hosts, home paths, LAN addresses, people.
HOUSE = re.compile(r"mash\d|dev0\d|prinkle|storage1|/Users/|/home/[a-z]|~/working|dimartin|"
                   r"DiMartino|gmail|192\.168\.|\.lan\b|\bpoe[1-4]\b", re.I)


def bundle(name):
    return yaml.safe_load((ROOT / name / "agent.yaml").read_text())


def every_file():
    return sorted(f for f in ROOT.rglob("*") if f.is_file() and "__pycache__" not in f.parts)


@pytest.mark.parametrize("path", every_file(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_archetype_file_names_a_house_detail(path):
    hits = sorted({m.group(0) for m in HOUSE.finditer(path.read_text())})
    assert not hits, f"{path.relative_to(ROOT)} carries {hits}"


@pytest.mark.parametrize("name", ["primus", "wright", "nemesis"])
def test_each_bundle_has_its_card_and_persona(name):
    raw = bundle(name)
    assert (ROOT / name / raw["card"]).is_file() and (ROOT / name / raw["persona"]).is_file()
    json.loads((ROOT / name / raw["card"]).read_text())
    assert raw["transports"] == [A2A]


def test_the_primus_has_only_the_ledger():
    raw = bundle("primus")
    tools = raw["tools"]
    assert tools["provider"] == "mcp" and sorted(tools["allow"]) == sorted(LEDGER)
    (server,) = tools["servers"]
    assert server["command"][0].startswith("${PRIMUS_PYTHON:-") and server["command"][1:] == ["-m", "ergon.ledger_mcp"]
    assert server["env"] == {k: "${" + k + ":-}" for k in LEDGER_ENV}
    # Every pass-through is one the ledger server reads (ERGON_RUN_BUDGET went in issue 109).
    source = (ROOT.parent / "ledger_mcp.py").read_text()
    assert all(f'"{k}"' in source for k in LEDGER_ENV)
    cc = raw["engine"]["claude_code"]
    assert cc["builtin_tools"] == [] and cc["permission_mode"] == "dontAsk"
    assert raw["approvals"]["ceiling"] == {"write": False, "exec": False}
    assert {"match": "claude.*"} in raw["approvals"]["gates"]
    assert raw["model"]["id"].split(":-")[1] == cc["model"].split(":-")[1]


def test_the_primus_ledger_server_is_importable():
    import ergon.ledger_mcp  # noqa: F401  (the module the bundle starts)


def test_the_wright_serves_both_engines():
    raw = bundle("wright")
    assert raw["tools"] == {"provider": "none", "allow": [], "max_steps": "${WRIGHT_MAX_STEPS:-300}"}
    pi, cc = raw["engine"]["pi"], raw["engine"]["claude_code"]
    assert pi["builtin_tools"] == ["read", "bash", "edit", "write"]
    assert "Bash" in cc["builtin_tools"] and cc["permission_mode"] == "acceptEdits"
    assert raw["model"]["id"].split(":-")[1] == cc["model"].split(":-")[1]


def test_the_wright_and_the_primus_agree_on_how_a_question_is_asked():
    from ergon.ledger_mcp import REPLY_MAX
    wright = (ROOT / "wright" / "persona.md").read_text()
    primus = (ROOT / "primus" / "persona.md").read_text()
    assert re.findall(r"^    STATUS: (\w+)", wright, re.M) == ["done", "blocked", "question"]
    assert "`STATUS: question`" in primus
    # The status is the reply's last line, so the length the wright is held to must fit in what outcome returns.
    (limit,) = re.findall(r"under ([\d,]+) characters", wright)
    assert int(limit.replace(",", "")) < REPLY_MAX


def test_the_wright_renders_as_a_pod_seat(tmp_path, release, home):  # noqa: F811
    p = wright_set(tmp_path, release, bundle=(ROOT / "wright" / "agent.yaml").read_text())
    for f in ("agent-card.json", "persona.md"):
        shutil.copy(ROOT / "wright" / f, tmp_path / "wright" / f)
    out = tmp_path / "out"
    assert main(["render", str(p), "-o", str(out), "--profile", "wrights"]) == 0
    assert (out / "20-seat-wright.yaml").is_file()


def test_the_wright_names_no_working_dir_that_ergon_up_would_not_create():
    raw = bundle("wright")
    assert "cwd" not in raw["engine"]["pi"] and "cwd" not in raw["engine"]["claude_code"]


def archetype_set(tmp_path, *agents):
    p = tmp_path / "ergon.toml"
    p.write_text('[set]\nname = "wright"\n' + "".join(
        f'[[agent]]\nname = "{n}"\n{line}\nport = {19731 + i}\n' for i, (n, line) in enumerate(agents)))
    return p


@pytest.mark.parametrize("name", ["primus", "wright", "nemesis"])
def test_archetype_names_a_bundle_ergon_ships(tmp_path, home, name):  # noqa: F811
    from ergon.config import load
    (a,) = load(archetype_set(tmp_path, ("x", f'archetype = "{name}"'))).agents
    assert a.bundle == ROOT / name and a.fate is None


def test_archetype_naming_a_fate_is_the_same_as_fate(tmp_path, home):  # noqa: F811
    from ergon.config import load
    by_archetype = load(archetype_set(tmp_path, ("p", 'archetype = "prudence"\nengine = "claude-code"'))).agents[0]
    by_fate = load(archetype_set(tmp_path, ("p", 'fate = "prudence"\nengine = "claude-code"'))).agents[0]
    assert by_archetype == by_fate and by_archetype.fate == "prudence"


@pytest.mark.parametrize(("line", "why"), [
    ('archetype = "clotho"', "archetype must be one of"),
    ('archetype = "wright"\nbundle = "b"', "give one of archetype, fate or bundle"),
    ('archetype = "prudence"\nfate = "prudence"', "give one of archetype, fate or bundle"),
])
def test_bad_archetypes_are_refused(tmp_path, home, line, why):  # noqa: F811
    from ergon.config import ConfigError, load
    with pytest.raises(ConfigError, match=re.escape(why)):
        load(archetype_set(tmp_path, ("x", line)))


def test_the_render_job_keeps_a_fate_named_by_archetype():
    from ergon.k8s import fates_only
    text = ('[set]\nname = "s"\n[[agent]]\nname = "p"\narchetype = "prudence"\nport = 1\n'
            '[[agent]]\nname = "w"\narchetype = "wright"\nport = 2\n')
    kept = tomllib.loads(fates_only(text))["agent"]
    assert [(a["name"], a["archetype"]) for a in kept] == [("p", "prudence")]
