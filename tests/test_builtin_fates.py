"""The Fates ergon ships (ergon issue 178): `[fates] agents = "builtin"`, or no `agents`."""
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml

from ergon import EX_CONFIG, fates
from ergon.cli import main
from ergon.config import ConfigError, load
from ergon.state import StateDir

FILES = {
    "SOURCE.md",
    "prudence/agent.yaml", "prudence/agent-card.json", "prudence/persona.md",
    "prudence/review-only.md", "prudence/review_mcp.py",
    "temperance/agent.yaml", "temperance/agent-card.json", "temperance/persona.md",
    "temperance/prepass-only.md",
    "constance/agent.yaml", "constance/agent-card.json", "constance/persona.md",
    "constance/audit-only.md",
    "scripts/fates-dispatch.sh", "scripts/fates-pr.sh", "scripts/fates-cleanup.sh",
    "scripts/check_review_verdict.sh",
}
# What must never ship in a public package: our hosts, home paths, LAN addresses, people.
HOUSE = re.compile(r"mash\d|dev0\d|prinkle|storage1|/Users/|/home/[a-z]|~/working|dimartin|"
                   r"DiMartino|gmail|192\.168\.|\.lan\b|\bpoe[123]\b", re.I)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def set_file(tmp_path, fates_table='agents = "builtin"\npython = "/venv/bin/python"'):
    p = tmp_path / "ergon.toml"
    seats = "".join(f'[[agent]]\nname = "{s}"\nfate = "{s}"\nport = {19731 + i}\nengine = "claude-code"\n'
                    for i, s in enumerate(fates.SEATS))
    p.write_text(f'[set]\nname = "wright"\n[fates]\n{fates_table}\n{seats}')
    return p


def test_the_package_holds_exactly_the_daedalus_files():
    root = fates.builtin_root()
    have = {f.relative_to(root).as_posix() for f in root.rglob("*")
            if f.is_file() and "__pycache__" not in f.parts}
    assert have == FILES


def test_source_md_names_the_tag_and_commit_the_code_does():
    text = (fates.builtin_root() / "SOURCE.md").read_text()
    tag, sha = fates.BUILTIN_FROM
    assert f"tag {tag}" in text and sha in text


@pytest.mark.parametrize("name", sorted(FILES))
def test_no_house_details_ship(name):
    text = (fates.builtin_root() / name).read_text()
    hits = sorted({m.group(0) for m in HOUSE.finditer(text)})
    assert not hits, f"{name} carries {hits}"


@pytest.mark.parametrize("table", ['agents = "builtin"', 'python = "/venv/bin/python"'])
def test_builtin_or_no_agents_key_renders_every_seat_from_the_package(tmp_path, home, table):
    p = set_file(tmp_path, table)
    assert load(p).fates.tag == fates.BUILTIN
    assert main(["fates", str(p)]) == 0
    co = home / "wright" / "fates" / "agents-builtin"
    for seat in fates.SEATS:
        text = (home / "wright" / "fates" / seat / "agent.yaml").read_text()
        assert text.startswith("# RENDERED by `ergon fates` from ergon's built-in Fates (from tenishai/agents v0.1.4")
        bundle = yaml.safe_load(text)
        assert bundle["persona"] == str(co / seat / "persona.md")
        assert bundle["card"] == str(co / seat / "agent-card.json")
    for script in (co / "scripts").glob("*.sh"):
        assert os.access(script, os.X_OK), script
    assert main(["fates", str(p)]) == 0  # unpacking again replaces the copy in place


def test_an_edited_unpacked_copy_is_refused_until_ergon_fates_runs_again(tmp_path, home, capsys):
    p = set_file(tmp_path)
    assert main(["fates", str(p)]) == 0
    s = load(p)
    seats = s.fate_seats()
    state = StateDir(s.name)
    assert fates.check(state, s.fates, seats) == fates.verify_builtin(fates.checkout_dir(state, "builtin"))
    persona = fates.checkout_dir(state, "builtin") / "prudence" / "persona.md"
    persona.write_text(persona.read_text() + "\nA new rule.\n")
    with pytest.raises(fates.FatesError, match=r"prudence/persona\.md.*run `ergon fates"):
        fates.check(state, s.fates, seats)
    assert main(["up", str(p)]) == EX_CONFIG
    assert "isn't this ergon's built-in Fates" in capsys.readouterr().err
    assert main(["fates", str(p)]) == 0
    fates.check(state, s.fates, seats)


def test_a_set_with_no_fates_table_runs_the_built_in_fates(tmp_path, home):
    p = tmp_path / "ergon.toml"
    p.write_text('[set]\nname = "wright"\n[[agent]]\nname = "p"\nfate = "prudence"\nport = 19733\n'
                 'engine = "claude-code"\n')
    assert load(p).fates == fates.Fates()
    assert main(["fates", str(p)]) == 0
    assert (home / "wright" / "fates" / "prudence" / "agent.yaml").is_file()


def test_a_dispatch_script_that_lost_its_x_bit_is_refused(tmp_path, home):
    p = set_file(tmp_path)
    assert main(["fates", str(p)]) == 0
    s = load(p)
    state = StateDir(s.name)
    script = fates.checkout_dir(state, "builtin") / "scripts" / "fates-dispatch.sh"
    script.chmod(0o644)
    with pytest.raises(fates.FatesError, match="fates-dispatch.sh not executable"):
        fates.check(state, s.fates, s.fate_seats())


def test_unpacking_again_swaps_the_copy_in_whole(tmp_path, home):
    p = set_file(tmp_path)
    assert main(["fates", str(p)]) == 0
    co = home / "wright" / "fates" / "agents-builtin"
    (co / "stray.txt").write_text("x")
    (co.with_name("agents-builtin.new")).mkdir()  # left by an interrupted run
    assert main(["fates", str(p)]) == 0
    assert not (co / "stray.txt").exists()
    assert sorted(d.name for d in co.parent.iterdir() if d.name.startswith("agents-builtin")) == ["agents-builtin"]


def test_repo_with_the_builtin_fates_is_refused(tmp_path, home):
    with pytest.raises(ConfigError, match="repo applies only with a release tag"):
        load(set_file(tmp_path, 'agents = "builtin"\nrepo = "https://example.com/agents.git"'))


def test_the_dispatch_script_sits_where_cabal_s_prepare_command_looks(tmp_path, home):
    p = set_file(tmp_path)
    assert main(["fates", str(p)]) == 0
    dispatch = home / "wright" / "fates" / "agents-builtin" / "scripts" / "fates-dispatch.sh"
    assert dispatch.is_file() and "--prepare-only" in dispatch.read_text()
    assert (Path(fates.builtin_root()) / "scripts" / "fates-cleanup.sh").is_file()


@pytest.mark.skipif(shutil.which("uv") is None, reason="building the wheel needs uv")
def test_the_wheel_carries_the_built_in_fates(tmp_path):
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run(["uv", "build", "--wheel", "-q", "-o", str(tmp_path), str(root)],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        names = set(z.namelist())
    assert {f"ergon/archetypes/fates/{f}" for f in FILES} <= names
