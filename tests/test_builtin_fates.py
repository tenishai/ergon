"""The Fates ergon ships (ergon issue 178): `[fates] agents = "builtin"`, or no `agents`."""
import os
import re
import shutil
import subprocess
import sys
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
    "scripts/check_review_verdict.sh", "scripts/runner-exec", "scripts/runner_mcp.py",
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
    assert f"at {tag}, commit {sha}" in text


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
        assert text.startswith("# RENDERED by `ergon fates` from ergon's built-in Fates "
                               f"(from tenishai/agents {fates.BUILTIN_FROM[0]}")
        bundle = yaml.safe_load(text)
        assert bundle["persona"] == str(co / seat / "persona.md")
        assert bundle["card"] == str(co / seat / "agent-card.json")
        assert str(home / "wright" / "workspaces") in bundle["tools"]["workspace"]["parent"]
    assert (home / "wright" / "workspaces").is_dir()  # a seat won't start without it (issue 143)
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


PROBES = ("temperance", "constance")


def rendered_runner(home, seat):
    """The seat's tool server as daedalus starts it: its argv and environment, defaults filled in."""
    spec = yaml.safe_load((home / "wright" / "fates" / seat / "agent.yaml").read_text())
    (server,) = spec["tools"]["servers"]
    fill = lambda v: re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", v)  # noqa: E731
    return spec, [fill(a) for a in server["command"]], {k: fill(v) for k, v in server["env"].items()}


@pytest.mark.parametrize("seat", PROBES)
def test_a_probe_runs_through_the_runner_and_nowhere_else(tmp_path, home, seat):
    # agents issue 266: Temperance's and Constance's probes can run a pull request's code (python3 is
    # on their list), so they must run as the runner user, not as the seat, which holds the model key.
    log, fake = tmp_path / "calls", tmp_path / "runner"
    fake.write_text(f"#!/bin/sh\ncat > /dev/null\nprintf '%s\\n' \"$*\" >> {log}\n")
    fake.chmod(0o755)
    assert main(["fates", str(set_file(tmp_path, f'runner = ["{fake}"]'))]) == 0
    spec, argv, env = rendered_runner(home, seat)
    # No tool runs a command as the seat itself: no exec tool, in the list or allowed.
    assert "exec" not in spec["tools"]["builtin"] and spec["approvals"]["ceiling"]["exec"] is False
    assert spec["tools"]["allow"] == ["files.read", "files.list", "files.search", "runner.run"]
    assert argv[0] == sys.executable and Path(argv[1]).resolve().is_file()
    src = home / "wright" / "workspaces" / "w.1" / "src"
    src.mkdir(parents=True)
    (src / "a.py").write_text("print('from the pull request')\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from runner_mcp import Runner; "
            "print(Runner(sys.argv[2]).run(['python3', 'a.py'], workspace='w.1'))")
    done = subprocess.run([sys.executable, "-c", code, str(Path(argv[1]).resolve().parent), argv[2]],
                          env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, check=True)
    assert "from the pull request" not in done.stdout  # the fake runner ran it; the seat didn't
    calls = log.read_text().splitlines()
    assert len(calls) == 2 and calls[0].startswith(f"--ws ws-{seat} init ") and "--reap" not in calls[0]
    assert calls[1].startswith(f"--ws ws-{seat} run ") and calls[1].endswith("-- python3 a.py")


def test_the_seats_tool_servers_start_with_ergon_s_own_python_by_default(tmp_path, home):
    # A bare `python3` often has no mcp package, and without one a seat has no command tool.
    assert main(["fates", str(set_file(tmp_path, "post = false"))]) == 0
    for seat in fates.SEATS:
        _, argv, _ = rendered_runner(home, seat)
        assert argv[0] == sys.executable


def test_prudence_stamps_the_instructions_she_ran_under(tmp_path):
    """tenishai/agents issue 338: a set has no launcher to pass the sha, so her tool computes it."""
    root = tmp_path / "fates"
    shutil.copytree(fates.builtin_root(), root)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRUDENCE_")}

    def stamp():
        return subprocess.run([sys.executable, "-c", "import review_mcp; print(review_mcp.persona_sha('review-only'))"],
                              cwd=root / "prudence", env=env, capture_output=True, text=True, check=True).stdout.strip()

    before = stamp()
    assert re.fullmatch(r"[0-9a-f]{12}", before)
    for name in ("persona.md", "review-only.md"):
        f = root / "prudence" / name
        f.write_text(f.read_text() + "\nA new rule.\n")
        after = stamp()
        assert re.fullmatch(r"[0-9a-f]{12}", after) and after != before
        before = after
