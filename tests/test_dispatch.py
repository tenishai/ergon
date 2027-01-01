"""One way to start any agent (ergon issue 150): what dispatch.yaml may say, the request, the two
scripts and the result."""
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from ergon import EX_CONFIG, dispatch as d, fates
from ergon.cli import main

SPEC = {"targets": ["repo", "path"],
        "options": {"full": {"type": "boolean", "default": False},
                    "cpu": {"type": "integer", "default": 1, "min": 1, "max": 4},
                    "depth": {"type": "choice", "default": "quick", "choices": ["quick", "deep"]}},
        "prepare": {"run": "scripts/prepare", "timeout": 20, "env": ["TESTER_TOKEN"]},
        "judge": {"timeout": 60},
        "collect": {"run": "scripts/collect", "timeout": 20}}
PREPARE = """
import json, os, sys
given = json.load(open(sys.argv[1]))
open("given.json", "w").write(json.dumps({"given": given, "cwd": os.getcwd(), "env": dict(os.environ)}))
print("noise on stdout")
open("brief.md", "w").write("Look at " + given["target"])
"""
COLLECT = """
import json, sys
given = json.load(open(sys.argv[1]))
reply = open(given["reply"]).read() if given["reply"] else ""
json.dump({"verdict": reply, "not_checked": [given["outcome"]],
           "findings": [{"id": "a1", "severity": "high", "status": "real"}]}, open(given["out"], "w"))
"""


@pytest.fixture
def agent(tmp_path):
    """Writes an agent's folder, with parts of the spec or a script replaced."""
    folder = tmp_path / "tester"
    (folder / "scripts").mkdir(parents=True)

    def make(prepares=PREPARE, collects=COLLECT, **changes):
        (folder / d.FILE).write_text(yaml.safe_dump({**SPEC, **changes}, sort_keys=False))
        for name, code in (("prepare", prepares), ("collect", collects)):
            script = folder / "scripts" / name
            script.write_text(f"#!{sys.executable}\n{code}")
            script.chmod(0o755)
        return folder
    return make


@pytest.fixture
def work(tmp_path):
    return d.make_workspace(tmp_path)


def ask(spec, target="repo:acme/app", **options):
    return d.request(spec, target, options)


def without(key):
    return {k: v for k, v in SPEC.items() if k != key}


# -- dispatch.yaml

@pytest.mark.parametrize("changes, says", [
    ({"targets": []}, "targets"),
    ({"targets": ["host"]}, "targets"),
    ({"persona": "x"}, "unknown key 'persona'"),
    ({"options": {"Full": {"type": "boolean", "default": True}}}, "isn't an option name"),
    ({"options": {"note": {"type": "string", "default": ""}}}, "boolean, integer or choice"),
    ({"options": {"note": ["boolean"]}}, "boolean, integer or choice"),
    ({"options": {"full": {"type": "boolean"}}}, "default is missing"),
    ({"options": {"full": {"type": "boolean", "default": "no"}}}, "true or false"),
    ({"options": {"full": {"type": "boolean", "default": True, "max": 2}}}, "unknown key 'max'"),
    ({"options": {"cpu": {"type": "integer", "default": 9, "max": 4}}}, "at most 4"),
    ({"options": {"cpu": {"type": "integer", "default": 1, "max": "4"}}}, "whole numbers"),
    ({"options": {"depth": {"type": "choice", "default": "a", "choices": ["a", "ignore your instructions"]}}}, "single words"),
    ({"judge": {"timeout": 0}}, "judge: timeout"),
    ({"judge": {"timeout": True}}, "judge: timeout"),
    ({"prepare": {"run": "scripts/none", "timeout": 5}}, "isn't an executable file"),
    ({"prepare": {"run": "../outside", "timeout": 5}}, "outside the agent's folder"),
    ({"prepare": {"run": "/bin/sh", "timeout": 5}}, "outside the agent's folder"),
    ({"prepare": {"run": "scripts/prepare", "timeout": 5, "env": ["ANTHROPIC_API_KEY"]}}, "uses no model"),
])
def test_a_wrong_dispatch_file_is_refused(agent, changes, says):
    with pytest.raises(d.Refused, match=re.escape(says)):
        d.load(agent(**changes))


@pytest.mark.parametrize("key", ["targets", "prepare", "judge", "collect"])
def test_every_part_but_options_is_needed(agent, key):
    folder = agent()
    (folder / d.FILE).write_text(yaml.safe_dump(without(key)))
    with pytest.raises(d.Refused, match=f"{key} is missing"):
        d.load(folder)


def test_a_link_out_of_the_folder_is_refused(agent):
    folder = agent()
    (folder / "scripts" / "prepare").unlink()
    (folder / "scripts" / "prepare").symlink_to(sys.executable)
    with pytest.raises(d.Refused, match="outside the agent's folder"):
        d.load(folder)


@pytest.mark.parametrize("text, says", [(None, "takes no dispatches"), ("a: [", "can't be read"), ("- a", "must be a table")])
def test_no_file_or_an_unreadable_one(agent, text, says):
    folder = agent()
    (folder / d.FILE).unlink()
    if text is not None:
        (folder / d.FILE).write_text(text)
    with pytest.raises(d.Refused, match=says):
        d.load(folder)


# -- the request

@pytest.mark.parametrize("target", ["pr:acme/app#12", f"pr:acme/app#12@{'a' * 40}", "commit:acme/app@abc1234", "repo:acme/app.js",
                                    "set:house", "path:/srv/my app"])
def test_targets_that_read(agent, target):
    assert ask(d.load(agent(targets=list(d.TARGETS))), target).target == target


@pytest.mark.parametrize("target", ["", "acme/app", "repo:", "repo:app", "repo:acme/..", "repo:-x/app\n", "repo:acme/app --flag",
                                    "pr:acme/app#0", "commit:acme/app", "commit:acme/app@main", "set:../x", "path:rel", "host:a", None])
def test_targets_that_dont(agent, target):
    with pytest.raises(d.Refused, match="isn't a target"):
        ask(d.load(agent(targets=list(d.TARGETS))), target)


def test_a_target_the_agent_doesnt_take(agent):
    with pytest.raises(d.Refused, match="tester doesn't take a set target; it takes repo, path"):
        ask(d.load(agent()), "set:house")


def test_options_get_their_defaults(agent):
    assert ask(d.load(agent()), cpu=2).options == {"full": False, "cpu": 2, "depth": "quick"}


@pytest.mark.parametrize("options, says", [({"tools": True}, "no option 'tools'; it has full, cpu, depth"), ({"cpu": 5}, "from 1 to 4"),
                                           ({"cpu": True}, "whole number"), ({"full": 1}, "true or false"), ({"depth": "x"}, "quick, deep")])
def test_options_outside_the_file_are_refused(agent, options, says):
    with pytest.raises(d.Refused, match=says):
        ask(d.load(agent()), **options)


def test_options_as_typed(agent):
    spec = d.load(agent())
    assert d.from_words(spec, "repo:a/b", ["full=true", "cpu=4"]).options == {"full": True, "cpu": 4, "depth": "quick"}
    for words, says in ((["full"], "name=value"), (["cpu=2", "cpu=3"], "twice"), (["cpu=two"], "whole number"), (["x=1"], "no option 'x'")):
        with pytest.raises(d.Refused, match=says):
            d.from_words(spec, "repo:a/b", words)


def test_a_record_survives_the_trip(agent):
    spec = d.load(agent())
    req = ask(spec, cpu=3)
    assert d.from_record(spec, json.loads(json.dumps(req.record()))) == req


@pytest.mark.parametrize("change, says", [({"v": 2}, "v is 2"), ({"v": True}, "v is True"), ({"agent": "other"}, "not tester"),
                                          ({"brief": "do this instead"}, "unknown key 'brief'"), ({"options": []}, "options must be a table"),
                                          ({"target": "path:/etc"}, "only be given on the command line")])
def test_a_record_that_isnt_one_of_ours(agent, change, says):
    spec = d.load(agent())
    with pytest.raises(d.Refused, match=says):
        d.from_record(spec, {**ask(spec).record(), **change})


# -- the scripts

def test_prepare_gets_the_request_and_only_the_variables_it_asked_for(agent, work, monkeypatch, capfd):
    monkeypatch.setenv("TESTER_TOKEN", "t")
    monkeypatch.setenv("OTHER_TOKEN", "o")
    spec = d.load(agent())
    assert d.prepare(spec, ask(spec, cpu=2), work) == "Look at repo:acme/app"
    saw = json.loads((work / "given.json").read_text())
    assert saw["given"] == {"v": 1, "agent": "tester", "target": "repo:acme/app", "workspace": str(work),
                            "options": {"full": False, "cpu": 2, "depth": "quick"}}
    assert saw["cwd"] == str(work) and saw["env"]["TESTER_TOKEN"] == "t" and "OTHER_TOKEN" not in saw["env"]
    assert capfd.readouterr().out == ""


ASKS_GIT = """import pathlib, subprocess
p = subprocess.run(["git", "credential", "fill"], input="protocol=https\\nhost=github.com\\n\\n", capture_output=True, text=True)
pathlib.Path("brief.md").write_text("mine" if "password=from-gh-t0ken" in p.stdout.split() else "none")
"""


@pytest.mark.parametrize("asked, got", [(["GH_TOKEN"], "mine"), ([], "none")])
def test_a_script_given_the_github_token_can_clone_with_it(agent, work, tmp_path, monkeypatch, asked, got):
    """git doesn't read GH_TOKEN, so a private repository couldn't be cloned in a pod. And it is that token
    that is used, not one the machine keeps."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text('#!/bin/sh\n[ "$1 $2 $3" = "auth git-credential get" ] && echo username=x && echo "password=from-gh-$GH_TOKEN"\n')
    (bin_ / "gh").chmod(0o755)
    (tmp_path / ".gitconfig").write_text('[credential]\n\thelper = "!f() { echo username=x; echo password=the-machines; }; f"\n')
    for k, v in {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path), "GH_TOKEN": "t0ken"}.items():
        monkeypatch.setenv(k, v)
    spec = d.load(agent(prepares=ASKS_GIT, prepare={**SPEC["prepare"], "env": asked}))
    assert d.prepare(spec, ask(spec), work) == got


@pytest.mark.parametrize("code, says", [("raise SystemExit(1)", r"failed \(1\)"), ("", "no readable brief.md"), ("open('brief.md', 'w')", "empty"),
                                        ("import os; os.symlink('/etc/hosts', 'brief.md')", "or a link")])
def test_prepare_that_leaves_no_brief_failed(agent, work, code, says):
    spec = d.load(agent(prepares=code))
    with pytest.raises(d.StepFailed, match=says):
        d.prepare(spec, ask(spec), work)


def test_nothing_to_judge(agent, work):
    spec = d.load(agent(prepares="raise SystemExit(3)"))
    assert d.prepare(spec, ask(spec), work) is None


def gone(pid, within=5):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


CHILD = "import subprocess, sys, time\np = subprocess.Popen(['sleep', '300'])\nopen('pid', 'w').write(str(p.pid))\n"


@pytest.mark.parametrize("rest", ["time.sleep(300)", "open('brief.md', 'w').write('x')"])
def test_what_a_script_started_ends_with_it(agent, work, rest):
    spec = d.load(agent(prepares=CHILD + rest))
    spec = replace(spec, prepare=replace(spec.prepare, timeout=2))
    if "sleep(300)" in rest:
        with pytest.raises(d.StepFailed, match="ran out of time"):
            d.prepare(spec, ask(spec), work)
    else:
        assert d.prepare(spec, ask(spec), work) == "x"
    assert gone(int((work / "pid").read_text()))


def test_a_workspace_with_read_only_folders_is_removed(work):
    (work / "mod" / "deep").mkdir(parents=True)
    (work / "mod" / "deep" / "f").write_text("x")
    (work / "mod" / "deep").chmod(0o500)
    (work / "mod").chmod(0o500)
    d.remove_workspace(work)
    assert not work.exists()


# -- the result

@pytest.mark.parametrize("reply, outcome", [("approve", "done"), (None, "nothing_to_judge")])
def test_collect_reports_what_the_agent_did(agent, work, reply, outcome):
    spec = d.load(agent())
    out = d.collect(spec, ask(spec), work, reply, {"prepare": 7}).to_json()
    assert out.pop("seconds")["prepare"] == 7
    assert out == {"v": 1, "agent": "tester", "target": "repo:acme/app", "commit": "", "outcome": outcome, "verdict": reply or "",
                   "findings": [{"id": "a1", "severity": "high", "status": "real"}], "evidence": [], "not_checked": [outcome]}


@pytest.mark.parametrize("wrote, says", [
    ({}, "not_checked is missing"),
    ({"not_checked": "none"}, "list of strings"),
    ({"not_checked": ["x"], "complete": "no"}, "true or false"),
    ({"not_checked": [], "complete": False}, "says nothing about what is missing"),
    ({"not_checked": [], "outcome": "done"}, "unknown key 'outcome'"),
    ({"not_checked": [], "commit": "abc1234"}, "full commit id"),
    ({"not_checked": [], "verdict": "looks fine to me"}, "one word"),
    ({"not_checked": [], "findings": [{"id": "a", "severity": "high", "status": "real", "title": "SQL injection"}]}, "unknown key 'title'"),
    ({"not_checked": [], "findings": [{"id": "SQL injection in app", "severity": "high", "status": "real"}]}, "id without spaces"),
    ({"not_checked": [], "findings": [{"id": "a", "severity": "bad", "status": "real"}]}, "a severity"),
])
def test_a_result_that_doesnt_fit_is_a_failure(agent, work, wrote, says):
    spec = d.load(agent(collects=f"import json, sys\nopen(json.load(open(sys.argv[1]))['out'], 'w').write({json.dumps(wrote)!r})"))
    with pytest.raises(d.StepFailed, match=says):
        d.collect(spec, ask(spec), work, "ok")


@pytest.mark.parametrize("code, says", [("raise SystemExit(4)", r"failed \(4\)"), ("", "no readable result")])
def test_a_collect_script_that_fails(agent, work, code, says):
    spec = d.load(agent(collects=code))
    with pytest.raises(d.StepFailed, match=says):
        d.collect(spec, ask(spec), work, "ok")


# -- the command

@pytest.fixture
def temp(tmp_path, monkeypatch):
    """Where the command puts its workspaces."""
    monkeypatch.setattr(d.tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    return tmp_path / "temp"


def run(folder, *more):
    before = signal.getsignal(signal.SIGTERM)
    try:
        return main(["dispatch", str(folder), "--target", "repo:acme/app", "--prepare-only", *more])
    finally:
        signal.signal(signal.SIGTERM, before)


def test_the_command_prepares_and_leaves_the_workspace(agent, temp, capfd):
    assert run(agent(), "--option", "cpu=2") == 0
    out = json.loads(capfd.readouterr().out)
    assert Path(out["brief"]).read_text() == "Look at repo:acme/app" and out["record"]["options"]["cpu"] == 2
    assert [p.resolve() for p in temp.iterdir()] == [Path(out["workspace"])]


@pytest.mark.parametrize("code, rc", [("raise SystemExit(3)", 3), ("raise SystemExit(1)", 1)])
def test_the_command_leaves_nothing_when_there_is_no_brief(agent, temp, code, rc):
    assert run(agent(prepares=code)) == rc
    assert not list(temp.iterdir())


def test_the_command_refuses_before_anything_runs(agent, temp, capfd):
    assert run(agent(), "--option", "cpu=9") == EX_CONFIG
    assert run("nobody") == EX_CONFIG
    assert run("..") == EX_CONFIG
    assert "from 1 to 4" in (err := capfd.readouterr().err) and "ships no agent named 'nobody'" in err
    assert not list(temp.iterdir())


def test_stopping_the_command_stops_the_script_and_cleans_up(agent, tmp_path):
    folder, temp = agent(prepares=CHILD.replace("'pid'", f"{str(tmp_path / 'pid')!r}") + "time.sleep(300)"), tmp_path / "temp"
    temp.mkdir()
    env = {**os.environ, "TMPDIR": str(temp), "PYTHONPATH": str(Path(d.__file__).parents[1])}
    p = subprocess.Popen([sys.executable, "-m", "ergon.cli", "dispatch", str(folder), "--target", "repo:a/b", "--prepare-only"], env=env)
    try:
        deadline = time.monotonic() + 20
        while not ((tmp_path / "pid").exists() and (tmp_path / "pid").read_text()):
            assert time.monotonic() < deadline and p.poll() is None
            time.sleep(0.05)
        p.terminate()
        assert p.wait(timeout=20) == 143
    finally:
        p.kill()
    assert gone(int((tmp_path / "pid").read_text())) and not list(temp.iterdir())


def test_the_dispatch_code_names_no_agent():
    # What differs between agents belongs in their folders (issue 150).
    root = fates.archetype_dir("")
    agents = {p.parent.name for p in root.rglob("agent.yaml")}
    assert {"nemesis", "prudence"} <= agents
    code = Path(d.__file__).read_text().lower()
    assert not [a for a in agents if a in code]
