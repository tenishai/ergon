"""Nemesis: the findings store, the masking, the scanners' reports and her tools."""
import dataclasses
import json
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from ergon import nemesis as n
from ergon import nemesis_dispatch, nemesis_mcp
from ergon.cli import main
from ergon.fates import archetype_dir
from ergon.state import StateDir

KEY = b"k" * 32
# Built at run time, so a secret scanner reading this repository finds nothing.
AWS = "AKIA" + "Q3EGRT5YUI9OPLK2"
WHY = "a made-up key in the redaction test, line 3"


@pytest.fixture
def store(tmp_path):
    s = n.Store(tmp_path / "nemesis")
    s.set_repos([("acme/pub", "PUBLIC", False), ("acme/priv", "PRIVATE", False)])
    return s


def finding(rule="r", path="a.py", identity="1", severity="high", line=3):
    return n.Finding(rule, severity, path, line, "t", identity)


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                    "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clone(store):
    c = store.clones / "acme/priv"
    c.mkdir(parents=True)
    git(c, "init", "-q")
    (c / "app.py").write_text(f"import os\nkey = '{AWS}'\nprint(key)\n")
    (c / "out").symlink_to("/etc/passwd")
    git(c, "add", "-A")
    git(c, "commit", "-q", "-m", "x")
    return c


# -- masking

@pytest.mark.parametrize("text", [
    f"key = {AWS}", "postgres://me:" + "s3cr" + "@db/x", 'password = "' + "correct horse" + '"',
    "API_TOKEN=" + "plainword", "password: " + "hunt3r!", "-----BEGIN RSA PRIVATE KEY-----\nabc\ndef\n-----END RSA PRIVATE KEY-----",
    "Authorization: Bearer " + "ab12" * 8,
])
def test_nothing_shaped_like_a_credential_survives_masking(text):
    out = n.mask(text)
    assert "<masked" in out
    for value in (AWS, "s3cr", "correct horse", "plainword", "hunt3r", "abc\n", "ab12ab12"):
        assert value not in out


@pytest.mark.parametrize("text", [
    "info!(agent = %agent.name, token_id, \"token accepted\");", "def test_a_token_is_never_logged(self, api_token: str):",
    "crates/techned/src/auth.rs", "token = get_token(request)", "the_refresh_token_for_this_caller",
])
def test_code_stays_readable(text):
    assert n.mask(text) == text


# -- the store

def test_a_verdict_outlives_a_rescan_and_a_new_finding_in_the_group_does_not_inherit_it(store):
    assert store.record("acme/pub", "gitleaks", [finding()]) == 1
    (g,) = store.groups()
    assert store.decide(g["grp"], "fixture", WHY, "nemesis") == 1
    assert store.record("acme/pub", "gitleaks", [finding(line=9), finding(identity="2")]) == 1
    assert sorted(r["verdict"] for r in store.groups()) == ["fixture", "new"]
    assert {r["line"] for r in store.groups(verdicts=["fixture"])} == {9}


def test_her_severity_replaces_the_scanners_and_survives_a_rescan(store):
    store.record("acme/pub", "semgrep", [finding(severity="high")])
    grp = store.groups()[0]["grp"]
    with pytest.raises(n.NemesisError, match="severity"):
        store.decide(grp, "real", WHY, "nemesis", "awful")
    store.decide(grp, "real", WHY, "nemesis", "low")
    store.record("acme/pub", "semgrep", [finding(severity="high")])
    assert [r["severity"] for r in store.groups()] == ["low"]


def test_a_finding_that_goes_away_and_comes_back_keeps_its_verdict(store):
    store.record("acme/pub", "semgrep", [finding()])
    store.decide(store.groups()[0]["grp"], "real", WHY, "nemesis")
    store.record("acme/pub", "semgrep", [])
    assert store.groups() == []
    assert store.record("acme/pub", "semgrep", [finding()]) == 0
    assert store.groups()[0]["verdict"] == "real"


def test_one_repos_scan_leaves_the_others_alone(store):
    store.record("acme/pub", "semgrep", [finding()])
    store.record("acme/priv", "semgrep", [])
    store.record("acme/pub", "gitleaks", [])
    assert len(store.groups()) == 1


def test_the_agent_cannot_change_a_persons_verdict_or_accept_a_risk(store):
    store.record("acme/pub", "semgrep", [finding()])
    grp = store.groups()[0]["grp"]
    with pytest.raises(n.NemesisError, match="must be one of"):
        store.decide(grp, "accepted", WHY, "nemesis")
    store.decide(grp, "accepted", "the owner says this is fine until March", "person:me")
    with pytest.raises(n.NemesisError, match="a person settled it"):
        store.decide(grp, "false_alarm", WHY, "nemesis")
    with pytest.raises(n.NemesisError, match="say why"):
        store.decide(grp, "real", "yes", "person:me")


def test_a_known_path_is_settled_by_the_config_file(store):
    known = [n.Known("acme/pub", "tests/fixtures/*", "generated keys")]
    assert store.record("acme/pub", "gitleaks", [finding(path="tests/fixtures/a.json"), finding(path="src/a.py")],
                        known=known) == 1
    assert [r["path"] for r in store.groups(verdicts=["new"])] == ["src/a.py"]


@pytest.mark.parametrize(("tool", "visibility", "want"), [
    ("gitleaks", "private", "private"), ("trufflehog", "public", "private"), ("semgrep", "public", "private"),
    ("semgrep", "private", "issue"), ("nemesis", "internal", "issue"), ("semgrep", None, "private"),
])
def test_what_may_be_written_down_where(tool, visibility, want):
    assert n.route(tool, visibility) == want


def test_the_store_is_only_the_owners(store):
    assert store.home.stat().st_mode & 0o777 == 0o700
    assert (store.home / "findings.db").stat().st_mode & 0o777 == 0o600
    assert store.value_key() == store.value_key() and len(store.value_key()) == 32


# -- the scanners' reports

def test_a_secrets_value_never_reaches_the_store(store):
    leaks = json.dumps([{"RuleID": "aws", "File": "a.py", "StartLine": 2, "Commit": "c" * 40, "Secret": AWS,
                         "Match": f"key={AWS}", "Description": "AWS key"}])
    hogs = json.dumps({"DetectorName": "AWS", "Raw": AWS, "SecretParts": {"key": AWS},
                       "SourceMetadata": {"Data": {"Git": {"file": "a.py", "line": 2, "commit": "c" * 40}}}})
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(leaks, KEY))
    store.record("acme/pub", "trufflehog", n.parse_trufflehog('{"level":"info"}\n' + hogs, KEY))
    assert len(store.groups()) == 2
    dump = "\n".join(store.db.iterdump())
    assert AWS not in dump
    assert store.group(store.groups()[0]["grp"])[0]["detail"]["length"] == 20


def test_the_same_secret_in_two_commits_is_one_finding(store):
    row = {"RuleID": "aws", "File": "a.py", "StartLine": 2, "Secret": AWS, "Description": "AWS key"}
    found = n.parse_gitleaks(json.dumps([{**row, "Commit": "a" * 40}, {**row, "Commit": "b" * 40, "StartLine": 8}]), KEY)
    assert store.record("acme/pub", "gitleaks", found) == 1


@pytest.mark.parametrize("empty", ["", "[]", "null"])
def test_a_clean_gitleaks_report_is_no_findings(empty):
    assert n.parse_gitleaks(empty, KEY) == []


def semgrep(path, line, severity="WARNING"):
    return {"check_id": "python.lang.shell-true", "path": path, "start": {"line": line}, "end": {"line": line},
            "extra": {"severity": severity, "message": "m", "metadata": {}}}


def test_a_code_finding_survives_moving_down_the_file(store, clone):
    def scan(line):
        found, errors = n.parse_semgrep(json.dumps({"results": [semgrep("/src/acme/priv/app.py", line)], "errors": [{"path": "/src/acme/priv/big.py"}, {"message": "no path"}]}),
                                        "/src", store.clones)
        assert errors == {"acme/priv": {"big.py"}}
        return store.record("acme/priv", "semgrep", found["acme/priv"])
    assert scan(3) == 1
    (clone / "app.py").write_text("\n\n" + (clone / "app.py").read_text())
    assert scan(5) == 0
    assert store.groups()[0]["line"] == 5


@pytest.mark.parametrize("cwe, title", [(["CWE-798: Hard-coded Credentials"], "shell true; CWE-798: Hard-coded Credentials"),
                                        ("CWE-798", "shell true; CWE-798"), (None, "shell true")])
def test_the_code_semgrep_quotes_in_a_message_is_not_kept(store, clone, cwe, title):
    # Too plain for mask(), and semgrep 1.189.0 puts it in the message as is.
    row = semgrep("/src/acme/priv/app.py", 3)
    row["extra"] |= {"message": 'hard-coded login "Tr0ub4dor-plain" here', "metadata": {"cwe": cwe} if cwe else {}}
    found, _ = n.parse_semgrep(json.dumps({"results": [row]}), "/src", store.clones)
    (f,) = found["acme/priv"]
    store.record("acme/priv", "semgrep", [dataclasses.replace(f, title='kept by an older scan "Tr0ub4dor-plain"')])
    assert store.record("acme/priv", "semgrep", [f]) == 0
    assert store.groups()[0]["title"] == title
    assert "Tr0ub4dor" not in "\n".join(store.db.iterdump())


def test_an_osv_report_becomes_one_finding_per_advisory():
    raw = {"results": [{"source": {"path": "/src/acme/priv/ui/package-lock.json"}, "packages": [{
        "package": {"name": "ws", "version": "8.21.3"}, "groups": [{"ids": ["GHSA-1"], "aliases": ["CVE-1"], "max_severity": "7.5"}],
        "vulnerabilities": [{"id": "GHSA-1", "summary": "bad", "affected": [{"ranges": [{"events": [{"introduced": "0"}, {"fixed": "8.21.4"}]}]}]}]}]}]}
    (f,) = n.parse_osv(json.dumps(raw), "/src")["acme/priv"]
    assert (f.rule, f.severity, f.path, f.detail["fixed_in"]) == ("ws", "high", "ui/package-lock.json", ["8.21.4"])
    assert n.parse_osv("", "/src") == {}


# -- a scan

def config(store, text='repos = ["acme/priv"]\n'):
    (store.home / "nemesis.toml").write_text(text)
    return n.load_config(store.home / "nemesis.toml")


def test_a_scanner_that_fails_marks_nothing_absent(store, clone, monkeypatch):
    store.record("acme/priv", "semgrep", [finding()])
    store.record("acme/priv", "gitleaks", [finding()], digest="old")

    def broken(cfg, tool, *_):
        if tool in ("semgrep", "gitleaks"):
            raise n.NemesisError("exited 2")
        return ""
    monkeypatch.setattr(n, "run_tool", broken)
    new, problems = n.scan(store, config(store), refresh=False)
    assert new == 0 and len(problems) == 3  # both, and the repository with no copy here
    assert len(store.groups()) == 2


def test_history_that_has_not_changed_is_not_read_again(store, clone, monkeypatch):
    git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    ran = []
    monkeypatch.setattr(n, "run_tool", lambda cfg, tool, source, timeout, inside="/src": ran.append(tool) or
                        ('{"results": []}' if tool == "semgrep" else ""))
    cfg = config(store, 'repos = ["acme/priv"]\nexclude = ["acme/pub"]\n')
    assert n.scan(store, cfg, refresh=False) == (0, [])
    n.scan(store, cfg, refresh=False)
    assert ran.count("gitleaks") == ran.count("trufflehog") == 1 and ran.count("semgrep") == ran.count("osv-scanner") == 2
    n.scan(store, cfg, refresh=False, full=True)
    assert ran.count("gitleaks") == 2


def test_an_archived_repository_is_checked_only_for_secrets(store, clone, monkeypatch):
    git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    store.set_repos([("acme/priv", "PRIVATE", True)])
    monkeypatch.setattr(n, "run_tool", lambda cfg, tool, source, timeout, inside="/src": "")
    monkeypatch.setattr(n, "parse_gitleaks", lambda text, key: [finding(rule="key")])
    monkeypatch.setattr(n, "parse_semgrep", lambda *a: ({"acme/priv": [finding(rule="code")]}, 0))
    n.scan(store, config(store, 'repos = ["acme/priv"]\nexclude = ["acme/pub"]\n'), refresh=False)
    assert [r["rule"] for r in store.groups()] == ["key"]


@pytest.mark.parametrize(("code", "out", "ok"), [(1, "[]", True), (1, "", False), (2, "[]", False)])
def test_an_exit_code_is_a_failure_unless_the_scanner_finished(tmp_path, monkeypatch, code, out, ok):
    monkeypatch.setattr(n, "argv", lambda *a: ["sh", "-c", f"printf '{out}'; exit {code}"])
    if ok:
        assert n.run_tool(n.Config(), "gitleaks", tmp_path, 5) == out
    else:
        with pytest.raises(n.NemesisError, match=f"exited {code}"):
            n.run_tool(n.Config(), "gitleaks", tmp_path, 5)


def test_a_scanner_is_not_given_the_github_token(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "t0ken")
    monkeypatch.setattr(n, "argv", lambda *a: ["sh", "-c", "echo ${GH_TOKEN-none} $GIT_CONFIG_KEY_0"])
    assert n.run_tool(n.Config(), "gitleaks", tmp_path, 5) == "none safe.directory\n"


def test_the_secret_scanners_get_no_network_and_test_no_key(tmp_path):
    cfg = n.Config(runner="docker")
    for tool in n.SECRET_TOOLS:
        cmd = n.argv(cfg, tool, tmp_path)
        assert cmd[cmd.index("--network") + 1] == "none" and f"{tmp_path}:/src:ro" in cmd
    assert "--no-verification" in n.argv(cfg, "trufflehog", tmp_path)
    assert "--metrics=off" in n.argv(cfg, "semgrep", tmp_path)


def test_fetch_takes_pull_request_heads_and_checks_out_the_default_branch(store, tmp_path):
    up = tmp_path / "up"
    up.mkdir()
    git(up, "init", "-q", "-b", "trunk")
    (up / "f").write_text("one")
    git(up, "add", "-A")
    git(up, "commit", "-q", "-m", "x")
    git(up, "update-ref", "refs/pull/7/head", "HEAD")
    n.fetch(store, "acme/pub", str(up))
    (up / "f").write_text("two")
    git(up, "commit", "-q", "-am", "y")
    n.fetch(store, "acme/pub")
    assert (store.clones / "acme/pub/f").read_text() == "two"
    assert "refs/remotes/pr/7" in n._git(store.clones / "acme/pub", "for-each-ref")
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    n.fetch(store, "acme/priv", str(empty))


@pytest.mark.parametrize("text", ["", 'owner = "a"\nrepos = ["a/b"]', 'repos = ["../x"]', 'repos = ["--upload-pack=x/y"]',
                                  'owner = "a"\nrunner = "ssh"', 'owner = "a"\nextra = 1', 'owner = "a"\n[[known]]\nrepo = "a/b"'])
def test_a_bad_config_is_refused(store, text):
    with pytest.raises(n.NemesisError):
        config(store, text)


# -- her tools

def ask(tools, name, **args):
    r = nemesis_mcp.handle(tools, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return r["result"]["content"][0]["text"], r["result"]["isError"]


def commit(clone, **files):
    for name, text in files.items():
        (clone / f"{name}.py").write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "y")


def flagged(store, tool="semgrep", path="app.py"):
    store.record("acme/priv", tool, [finding(path=path)], tree=n.head(store, "acme/priv"))
    return next(g["grp"] for g in store.groups() if g["tool"] == tool)


@pytest.mark.parametrize("verdict", ["fixture", "false_alarm"])
@pytest.mark.parametrize("tool", ["semgrep", "gitleaks", "osv-scanner"])
def test_she_cannot_dismiss_what_she_has_not_opened(store, clone, tool, verdict):
    t, grp = nemesis_mcp.Tools(store), flagged(store, tool)
    out, bad = ask(t, "decide", group=grp, verdict=verdict, reason=WHY)
    assert bad and "read app.py first" in out
    assert ask(t, "decide", group=grp, verdict="unsure", reason=WHY)[1] is False
    ask(t, "read", repo="acme/priv", path="app.py", start=500)  # past the end: she saw nothing
    assert ask(t, "decide", group=grp, verdict=verdict, reason=WHY)[1]
    ask(t, "search", repo="acme/priv", pattern="import os")
    assert ask(t, "decide", group=grp, verdict=verdict, reason=WHY)[1] is False


def test_having_read_an_older_version_is_not_enough_for_code(store, clone):
    t = nemesis_mcp.Tools(store)
    ask(t, "read", repo="acme/priv", path="app.py")
    commit(clone, app="eval(input())\n")
    assert ask(t, "decide", group=flagged(store), verdict="false_alarm", reason=WHY)[1]


def test_a_secret_in_a_commit_message_has_no_file_to_open(store, clone):
    grp = flagged(store, "trufflehog", n.NO_FILE)
    assert n.judge(store, grp, "false_alarm", WHY) == 1


def test_a_dismissal_comes_back_when_a_file_it_relied_on_changes(store, clone):
    t = nemesis_mcp.Tools(store)
    commit(clone, guard="def check(): raise PermissionError\n", other="x = 1\n")
    grp = flagged(store)
    args = {"group": grp, "verdict": "false_alarm", "reason": WHY, "relied_on": "guard.py"}
    assert ask(t, "decide", **args)[1]  # not opened yet
    assert ask(t, "decide", **{**args, "relied_on": "nowhere.py"})[1]
    ask(t, "read", repo="acme/priv", path="guard.py")
    assert ask(t, "decide", **args)[1] is False
    commit(clone, other="x = 2\n")
    assert store.reopen("acme/priv", n.head(store, "acme/priv")) == 0
    commit(clone, guard="def check(): pass\n")
    assert store.reopen("acme/priv", n.head(store, "acme/priv")) == 1
    (g,) = store.groups(verdicts=["new"])
    assert "guard.py changed" in g["reason"] and "false_alarm" in g["reason"] and WHY in g["reason"]
    ask(t, "read", repo="acme/priv", path="app.py")
    assert ask(t, "decide", group=grp, verdict="real", reason=WHY)[1] is False
    commit(clone, app="pass\n")
    assert store.reopen("acme/priv", n.head(store, "acme/priv")) == 0  # the scanner watches a real one


def test_a_persons_verdict_and_one_on_a_secret_are_not_reopened(store, clone):
    t = nemesis_mcp.Tools(store)
    ask(t, "read", repo="acme/priv", path="app.py")
    code, key = flagged(store), flagged(store, "gitleaks")
    for grp in (code, key):
        assert ask(t, "decide", group=grp, verdict="false_alarm", reason=WHY, relied_on="app.py")[1] is False
    store.decide(code, "accepted", "fine until the rewrite lands", "person:me")
    commit(clone, app="pass\n")
    assert store.reopen("acme/priv", n.head(store, "acme/priv")) == 0


def test_a_problem_she_found_is_looked_at_again_and_can_be_fixed(store, clone):
    t = nemesis_mcp.Tools(store)
    found = {"repo": "acme/priv", "path": "app.py", "line": 3, "quote": "print(key)", "title": "prints the key", "severity": "high", "reason": WHY}
    grp = json.loads(ask(t, "report", **found)[0])["group"]
    commit(clone, app="import os\n")
    assert store.reopen("acme/priv", n.head(store, "acme/priv")) == 1
    fixed = {"group": grp, "verdict": "fixed", "reason": "app.py no longer prints anything"}
    assert ask(t, "decide", **fixed)[1]  # not until she has read it again
    ask(t, "read", repo="acme/priv", path="app.py")
    assert ask(t, "decide", **fixed)[1] is False
    assert store.groups() == []
    assert ask(t, "report", **found)[1] and store.groups() == []  # the code she quotes is gone
    commit(clone, app="import os\nkey = 1\nprint(key)\n")
    ask(t, "report", **found)
    assert [g["verdict"] for g in store.groups()] == ["real"]


def test_only_a_rescan_clears_what_a_scanner_still_finds(store, clone):
    with pytest.raises(n.NemesisError, match="still finds"):
        store.decide(flagged(store), "fixed", WHY, "person:me")


def test_a_finding_that_vanished_for_no_reason_is_kept_as_unchecked(store, clone):
    def rescan(found=(), **kw):
        store.record("acme/priv", "semgrep", found, tree=n.head(store, "acme/priv"), **kw)
        return [g["unchecked"] for g in store.groups()]
    grp = flagged(store)
    assert rescan() == [1] and store.summary()["unchecked_groups"] == 1  # an empty report, the same file
    assert rescan([finding(path="app.py")]) == [0]
    commit(clone, app="pass\n")
    assert rescan(skipped={"app.py"}) == [1]  # changed, but the scanner didn't read it all
    assert rescan() == []  # changed, read, and gone
    assert rescan([finding(path="app.py")]) == [0] and rescan() == [1]
    store.decide(grp, "fixed", "the rule was dropped upstream", "person:me")
    assert store.groups() == []
    rescan([finding(path="app.py")])
    (g,) = store.groups()
    assert g["verdict"] == "new" and g["reason"] == n.CAME_BACK + "the rule was dropped upstream" and n.due_again(g)
    n.read(store, "acme/priv", "app.py")
    assert n.judge(store, grp, "false_alarm", WHY) == 1  # a person called it fixed, and she may still judge it


def test_a_secret_leaves_only_when_its_commit_does(store):
    f = n.Finding("r", "high", "a.py", 1, "t", "1", "c0ffee1")
    store.record("acme/priv", "gitleaks", [f])
    store.record("acme/priv", "gitleaks", [], commits={"c0ffee1"})
    assert [g["unchecked"] for g in store.groups()] == [1]
    store.record("acme/priv", "gitleaks", [], commits={"other"})
    assert store.groups() == []


def test_a_scan_reopens_and_notes_what_semgrep_skipped(store, clone, monkeypatch):
    grp = flagged(store)
    n.read(store, "acme/priv", "app.py")
    n.judge(store, grp, "false_alarm", WHY)
    commit(clone, app="import os\neval(os.environ['X'])\n")
    root = str(store.clones)
    report = json.dumps({"results": [], "errors": [{"path": f"{root}/acme/priv/app.py"}, {"message": "no path"}]})
    monkeypatch.setattr(n, "run_tool", lambda cfg, tool, source, timeout, inside="/src": report if tool == "semgrep" else "")
    n.scan(store, config(store), refresh=False)
    (g,) = store.groups()
    assert (g["verdict"], g["unchecked"]) == ("new", 1)
    assert store.db.execute("SELECT note FROM scans WHERE repo = 'acme/priv' AND tool = 'semgrep'").fetchone()[0].startswith("1 files")


def test_she_can_go_from_a_finding_to_a_verdict(store, clone):
    store.record("acme/priv", "gitleaks", [finding(path="app.py", line=2)])
    t = nemesis_mcp.Tools(store)
    (g,) = json.loads(ask(t, "pending")[0])["groups"]
    assert json.loads(ask(t, "group", group=g["group"])[0])["findings"][0]["line"] == 2
    text, bad = ask(t, "read", repo="acme/priv", path="app.py")
    assert not bad and "3: print(key)" in text and AWS not in text
    assert ask(t, "search", repo="acme/priv", pattern="print")[0] == "app.py:3:print(key)"
    assert ask(t, "decide", group=g["group"], verdict="real", reason=f"line 2 holds {AWS} and line 3 prints it")[1] is False
    assert json.loads(ask(t, "pending")[0]) == {"groups": [], "left": 0}
    assert AWS not in "\n".join(store.db.iterdump())


def test_she_can_record_what_no_scanner_named_and_a_rescan_keeps_it(store, clone):
    t = nemesis_mcp.Tools(store)
    args = {"repo": "acme/priv", "path": "app.py", "line": 3, "quote": "print(key)", "title": "prints the key", "severity": "high", "reason": "x reads the log"}
    assert ask(t, "report", **args)[1] is False
    assert ask(t, "report", **{**args, "path": "no.py"})[1] is True
    assert store.opened("acme/priv") == set()  # reporting on a file isn't reading it
    for tool in n.TOOLS:
        store.record("acme/priv", tool, [])
    assert [r["verdict"] for r in store.groups()] == ["real"]


@pytest.mark.parametrize(("name", "args"), [
    ("read", {"repo": "acme/other", "path": "x"}), ("read", {"repo": "../..", "path": "x"}),
    ("read", {"repo": "acme/priv", "path": "../../../../etc/passwd"}),
    ("read", {"repo": "acme/priv", "path": "app.py", "commit": "--output=/tmp/x"}),
    ("search", {"repo": "acme/priv", "pattern": "("}), ("decide", {"group": "x"}), ("scan", {}),
    ("pending", {"limit": "9"}), ("group", {"group": "nope"}),
])
def test_her_tools_refuse(store, clone, name, args):
    assert ask(nemesis_mcp.Tools(store), name, **args)[1] is True


def test_a_link_in_a_repository_leads_nowhere(store, clone):
    assert ask(nemesis_mcp.Tools(store), "read", repo="acme/priv", path="out")[0] == "1: /etc/passwd"


def test_a_pattern_is_never_an_option(store, clone):
    text, bad = ask(nemesis_mcp.Tools(store), "search", repo="acme/priv", pattern="--open-files-in-pager=id")
    assert (text, bad) == ("no match", False)


# -- the bundle and the set

def test_the_bundle_has_only_her_tools_and_nothing_that_acts():
    raw = yaml.safe_load((archetype_dir("nemesis") / "agent.yaml").read_text())
    assert sorted(raw["tools"]["allow"]) == sorted("findings." + t["name"] for t in nemesis_mcp.TOOLS)
    assert raw["tools"]["servers"][0]["command"][1:] == ["-m", "ergon.nemesis_mcp"]
    assert raw["approvals"]["ceiling"] == {"write": False, "exec": False}
    cc = raw["engine"]["claude_code"]
    assert cc["builtin_tools"] == [] and cc["permission_mode"] == "dontAsk"
    assert raw["model"]["id"].split(":-")[1] == cc["model"].split(":-")[1]


def nemesis_set(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "home"))
    p = tmp_path / "ergon.toml"
    p.write_text('[set]\nname = "s"\n[[agent]]\nname = "nemesis"\narchetype = "nemesis"\nport = 19790\nengine = "claude-code"\n')
    return p


def test_a_set_gives_her_the_findings_and_never_coding_work(tmp_path, monkeypatch):
    from ergon.config import is_wright, load
    from ergon.suite import Suite
    s = load(nemesis_set(tmp_path, monkeypatch))
    assert not is_wright(s.agents[0])
    env = Suite(s, StateDir("s"), None).agent_env(s.agents[0])
    assert env["ERGON_STORE"] == str(tmp_path / "home/s/nemesis") and env["ERGON_PYTHON"]


def test_the_command_lists_and_settles(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path))
    s = n.Store(tmp_path / "s/nemesis")
    s.set_repos([("acme/pub", "PUBLIC", False)])
    s.record("acme/pub", "semgrep", [finding()])
    grp = s.groups()[0]["grp"]
    assert main(["nemesis", "--set", "s", "decide", grp, "accepted", "fine until the rewrite lands"]) == 0
    assert main(["nemesis", "--set", "s", "list", "--verdict", "accepted", "--json"]) == 0
    row = json.loads(capsys.readouterr().out.split("\n", 1)[1])[0]
    assert row["route"] == "private" and row["decided_by"].startswith("person:")
    assert main(["nemesis", "--set", "s", "scan"]) == 1
    assert "nemesis.toml" in capsys.readouterr().err


def test_the_list_shows_a_fixed_finding_that_came_back(tmp_path, monkeypatch, capsys):
    nemesis_set(tmp_path, monkeypatch)
    store = n.Store(StateDir("s").nemesis)
    store.set_repos([("acme/priv", "PRIVATE", False)])
    same = {"tree": {"app.py": "same"}}
    store.record("acme/priv", "semgrep", [finding(path="app.py")], **same)
    store.record("acme/priv", "semgrep", [], **same)
    store.decide(store.groups()[0]["grp"], "fixed", WHY, "person:me")
    store.record("acme/priv", "semgrep", [finding(path="app.py"), finding(path="new.py")], **same)
    assert main(["nemesis", "--set", "s", "list"]) == 0
    out = capsys.readouterr().out
    assert "app.py" in out and "Came back" in out and "new.py" not in out


def test_the_list_still_shows_a_problem_she_is_due_to_look_at_again(tmp_path, monkeypatch, capsys):
    nemesis_set(tmp_path, monkeypatch)
    store = n.Store(StateDir("s").nemesis)
    store.set_repos([("acme/priv", "PRIVATE", False)])
    store.record("acme/priv", "semgrep", [finding(path="new.py")])
    store.report("acme/priv", "app.py", 3, "prints the key", "high", WHY, "old")
    store.reopen("acme/priv", {"app.py": "changed"})
    assert main(["nemesis", "--set", "s", "list"]) == 0
    out = capsys.readouterr().out
    assert "app.py" in out and "Reopened" in out and "new.py" not in out


# -- one repository, and her two dispatch scripts

def test_one_repositorys_scan_looks_only_there(store, clone, monkeypatch):
    cfg, seen = config(store, 'owner = "acme"\nexclude = ["acme/old"]\nrunner = "docker"\n'), []
    monkeypatch.setattr(n, "run_tool", lambda cfg, tool, source, timeout, inside="/src": seen.append((tool, source, inside)) or "")
    store.set_repos([("acme/other", "PRIVATE", False)])
    store.record("acme/other", "osv-scanner", [finding()])
    n.scan(store, cfg, refresh=False, only="ACME/priv")
    assert {s for _, s, _ in seen} == {clone} and dict((t, i) for t, _, i in seen)["semgrep"] == "/src/acme/priv"
    assert [r["repo"] for r in store.groups()] == ["acme/other"]
    assert f"{clone}:/src/acme/priv:ro" in n.argv(cfg, "semgrep", clone, "/src/acme/priv")
    for name, asked in [("Acme/priv", True), ("acme/old", False), ("other/priv", False)]:
        assert n.covers(cfg, name) is asked
    with pytest.raises(n.NemesisError, match="doesn't cover other/priv"):
        n.discover(cfg, "other/priv")


def test_a_value_a_scanner_found_is_hidden_wherever_she_looks(store, clone):
    plain = "sunflower" + "-meadow"  # nothing about its shape gives it away
    (clone / "db.py").write_text(f'connect("db", "{plain}")\nx = "{plain}s"\nopen("sunflower")\n')
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "y")
    t = nemesis_mcp.Tools(store)
    assert plain in ask(t, "read", repo="acme/priv", path="db.py")[0]
    report = json.dumps([{"RuleID": "r", "File": "old.py", "StartLine": 1, "Commit": "c", "Secret": plain, "Description": "d"}])
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(report, store.value_key()))
    shown = ask(t, "read", repo="acme/priv", path="db.py")[0]
    assert shown == f'1: connect("db", "<masked:16>")\n2: x = "{plain}s"\n3: open("sunflower")'  # a longer word is another word
    assert plain + '"' not in ask(t, "search", repo="acme/priv", pattern="connect")[0]
    assert store.mask(f'"a\\n{plain}"') == '"a\\n<masked:16>"'
    grp = store.groups()[0]["grp"]
    with store.db:  # written before anyone knew the value
        store.db.execute("UPDATE findings SET reason = ?", (f"the password is {plain}",))
    assert plain not in ask(t, "group", group=grp)[0]
    store.decide(grp, "real", f"db.py line 1 still uses {plain} to sign in", "nemesis")
    assert plain not in "\n".join(store.db.iterdump())


@pytest.mark.parametrize(("line", "quote", "at"), [
    (3, "print(key)", 3), (1, "print( key )", None), (1, "print(key)", 3), (2, "import os", 1), (9, "print(key)", None),
    (3, "print(token)", None), (3, "key", None), (1, "import os\nkey = ", 1), (-5, "import os", None),
])
def test_a_problem_she_reports_is_where_she_says(store, clone, line, quote, at):
    args = {"repo": "acme/priv", "path": "app.py", "line": line, "quote": quote, "title": "t", "severity": "low", "reason": WHY}
    out, bad = ask(nemesis_mcp.Tools(store), "report", **args)
    assert bad is (at is None)
    assert [g["line"] for g in store.groups()] == ([at] if at else [])
    assert at or "quote" in out


def test_a_line_keeps_its_number_below_a_secret_that_spans_lines(store, clone):
    pem = "-----BEGIN RSA PRIVATE KEY-----\n" + "abcd\n" * 5 + "-----END RSA PRIVATE KEY-----\n"
    plain = "first words\nsecond words\nthird words"
    (clone / "conf.py").write_text(f'a = """{pem}"""\nb = """{plain}"""\neval(request)\n')
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "y")
    report = json.dumps([{"RuleID": "r", "File": "old.py", "StartLine": 1, "Commit": "c", "Secret": plain, "Description": "d"}])
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(report, store.value_key()))
    t = nemesis_mcp.Tools(store)
    assert ask(t, "search", repo="acme/priv", pattern="eval")[0] == "conf.py:12:eval(request)"
    shown = ask(t, "read", repo="acme/priv", path="conf.py")[0]
    assert "12: eval(request)" in shown and "abcd" not in shown and "words" not in shown
    assert "words" not in ask(t, "search", repo="acme/priv", pattern="second")[0]  # one line of it is part of it
    args = {"repo": "acme/priv", "path": "conf.py", "line": 12, "quote": "eval(request)", "title": "t", "severity": "low", "reason": WHY}
    assert ask(t, "report", **args)[1] is False
    assert [g["line"] for g in store.groups(repo="acme/priv")] == [12]


def test_a_known_value_never_uncovers_the_rest_of_a_longer_one(store):
    report = json.dumps([{"RuleID": "r", "File": "a", "StartLine": 1, "Commit": "c", "Secret": "sunflower", "Description": "d"}])
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(report, store.value_key()))
    tail = "a8f3k2" + "m9x1"
    for text in (f'f("sunflower-{tail}")', f"Bearer sunflower-{tail}", f"f('{tail}/sunflower')"):
        assert tail not in store.mask(text) and "sunflower" not in store.mask(text), text
    assert store.mask("API_KEY=" + tail * 2).startswith("API_KEY=<masked:")


def test_values_that_overlap_are_hidden_whole(store):
    report = json.dumps([{"RuleID": "r", "File": "a", "StartLine": i, "Commit": "c", "Secret": s, "Description": "d"}
                         for i, s in enumerate(["alpha-bravo", "bravo-charlie"])])
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(report, store.value_key()))
    assert store.mask('x("alpha-bravo-charlie")') == 'x("<masked:19>")'


@pytest.mark.parametrize("line", [2, 4, 7])
def test_a_quote_wrapped_her_own_way_is_placed_where_it_starts(store, clone, line):
    commit(clone, app="a = 1\nb = 2\nc = 3\nd = 4\nrun(first, second, third)\n")
    assert n.find_quote(store, "acme/priv", "app.py", line, "run(first,\n    second,\n    third)") == 5
    with pytest.raises(n.NemesisError, match="within 3 lines"):
        n.find_quote(store, "acme/priv", "app.py", 1, "run(first,\n    second,\n    third)")


def test_blank_lines_are_masked_quickly():
    began = time.monotonic()
    n.mask("a = 1\n" + "\n" * 5000 + "API_TOKEN=plainword\n")
    assert time.monotonic() - began < 2


def test_a_file_name_that_is_not_text_does_not_end_a_search(store, clone, monkeypatch):
    real = n._git
    monkeypatch.setattr(n, "_git", lambda c, *a, **k: real(c, *a, **k) + ("HEAD:b\ufffd.py\x001\x00print(1)\n" if a[0] == "grep" else ""))
    out, bad = ask(nemesis_mcp.Tools(store), "search", repo="acme/priv", pattern="print")
    assert not bad and "app.py:3:print(key)" in out and "b\ufffd.py:1:(not shown" in out


def test_the_queue_hides_a_value_found_after_the_title_was_written(store, clone):
    store.report("acme/priv", "app.py", 3, "logs sunflower to stdout", "low", WHY, "old")
    store.reopen("acme/priv", n.head(store, "acme/priv"))
    report = json.dumps([{"RuleID": "r", "File": "a", "StartLine": 1, "Commit": "c", "Secret": "sunflower", "Description": "d"}])
    store.record("acme/pub", "gitleaks", n.parse_gitleaks(report, store.value_key()))
    out = ask(nemesis_mcp.Tools(store), "pending", repo="acme/priv")[0]
    assert "logs <masked:9> to stdout" in out and "sunflower" not in out


def test_a_path_with_a_colon_can_be_searched(store, clone):
    (clone / "a:7:b.py").write_text("x = 1\nneedle()\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "y")
    assert ask(nemesis_mcp.Tools(store), "search", repo="acme/priv", pattern="needle")[0] == "a:7:b.py:2:needle()"


def test_a_quote_may_hold_what_was_masked(store, clone):
    t = nemesis_mcp.Tools(store)
    shown = ask(t, "read", repo="acme/priv", path="app.py", start=2, lines=1)[0].removeprefix("2: ")
    assert "<masked" in shown
    assert ask(t, "report", repo="acme/priv", path="app.py", line=2, quote=shown, title="t", severity="low", reason=WHY)[1] is False


def test_a_group_with_several_severities_is_listed_once_at_the_worst(store):
    store.record("acme/priv", "osv-scanner", [finding(identity=str(i), severity=s) for i, s in enumerate(["medium", "high", "low"])])
    [row] = store.groups()
    assert (row["severity"], row["findings"]) == ("high", 3) and "worst" not in row
    store.decide(row["grp"], "false_alarm", "the vulnerable part isn't used", "nemesis")
    assert store.settled("") == [{"grp": row["grp"], "severity": "high", "verdict": "false_alarm"}]
    store.decide(row["grp"], "real", "the vulnerable part is used", "nemesis", "low")
    assert [r["severity"] for r in store.groups()] == ["low"]


def test_an_excluded_repository_is_left_out_however_it_is_written(store, clone, monkeypatch):
    monkeypatch.setattr(n, "run_tool", lambda *_: "")
    with pytest.raises(n.NemesisError, match="no repositories"):
        n.scan(store, config(store, 'owner = "acme"\nexclude = ["Acme/*"]\n'), refresh=False)


def test_two_scans_at_once_are_refused(store, clone, monkeypatch):
    cfg = config(store)

    def second(*_):
        with pytest.raises(n.NemesisError, match="another scan"):
            n.scan(store, cfg, refresh=False)
        return ""
    monkeypatch.setattr(n, "run_tool", second)
    n.scan(store, cfg, refresh=False)
    assert store.scanned("acme/priv", "gitleaks")


@pytest.fixture
def scripts(store, clone, tmp_path, monkeypatch):
    """prepare and collect over a set whose scan finds `found`. (run(step, target, reply, **options), found)"""
    home = tmp_path / "ergon/s"
    home.mkdir(parents=True)
    store.home.rename(home / "nemesis")
    monkeypatch.setenv("ERGON_HOME", str(home.parent))
    monkeypatch.setenv("ERGON_SET", "s")
    work, found = tmp_path / "work", []
    work.mkdir()
    monkeypatch.chdir(work)
    config(n.Store(home / "nemesis"))
    monkeypatch.setattr(n, "missing_tools", lambda cfg: [])

    def scan(store, cfg, *, full, only):
        store.record("acme/priv", "semgrep", found)
        return len(found), ["acme/priv: gitleaks: took too long"]
    monkeypatch.setattr(n, "scan", scan)

    def run(step, target="set:s", reply="", full=False, look_for="nothing"):
        (work / "reply.md").write_text(reply)
        (work / "in.json").write_text(json.dumps({
            "target": target, "options": {"full": full, "look_for": look_for}, "out": "out.json",
            "reply": "reply.md" if reply else ""}))
        return nemesis_dispatch.main([step, "in.json"])
    return run, found


def out():
    return json.loads(Path("out.json").read_text())


def test_nothing_new_wakes_nobody_and_still_says_what_was_missed(scripts):
    run, _ = scripts
    assert run("prepare") == 3 and not Path("brief.md").exists()
    assert run("collect") == 0
    assert out()["not_checked"] == ["acme/priv: gitleaks: took too long"] and out()["findings"] == []
    assert out()["complete"] is False


def test_a_run_that_covered_everything_is_complete(scripts, monkeypatch):
    run, _ = scripts
    monkeypatch.setattr(n, "scan", lambda *_, **__: (0, []))
    assert run("prepare") == 3 and run("collect") == 0
    assert (out()["not_checked"], out()["complete"]) == ([], True)


def test_files_a_scanner_skipped_are_counted_and_do_not_fail_the_run(scripts, monkeypatch, tmp_path):
    run, _ = scripts
    monkeypatch.undo()  # the real scan, with the scanners stubbed
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "ergon"))
    monkeypatch.setenv("ERGON_SET", "s")
    monkeypatch.chdir(tmp_path / "work")
    root = tmp_path / "ergon/s/nemesis/clones"
    report = json.dumps({"results": [], "errors": [{"path": f"{root}/acme/priv/app.py"}]})
    monkeypatch.setattr(n, "missing_tools", lambda cfg: [])
    monkeypatch.setattr(n, "discover", lambda cfg, only="": [("acme/priv", "PRIVATE", False)])
    monkeypatch.setattr(n, "fetch", lambda *_: None)
    monkeypatch.setattr(n, "run_tool", lambda cfg, tool, *_: report if tool == "semgrep" else "")
    assert run("prepare", "repo:acme/priv") == 3 and run("collect", "repo:acme/priv") == 0
    assert (out()["not_checked"], out()["complete"]) == (["acme/priv: semgrep: 1 files not checked in full"], True)


def test_a_run_reports_ids_and_verdicts_and_never_what_she_wrote(scripts, tmp_path):
    run, found = scripts
    found += [finding(path="a.py"), finding(path="b.py")]
    assert run("prepare", "repo:ACME/priv") == 0
    assert "2 groups" in Path("brief.md").read_text() and '"acme/priv"' in Path("brief.md").read_text()
    store = n.Store(tmp_path / "ergon/s/nemesis")
    grp = store.groups()[0]["grp"]
    store.decide(grp, "real", "anyone can send this request", "nemesis", "critical")
    assert run("collect", "repo:acme/priv", reply="anyone can send this request") == 0
    got = out()
    assert got["findings"] == [{"id": grp, "severity": "critical", "status": "real"}] and len(got["commit"]) == 40
    assert "1 groups still have no verdict" in got["not_checked"] and "anyone can" not in json.dumps(got)
    saved = store.home / "last-reply.md"
    assert saved.read_text() == "anyone can send this request" and saved.stat().st_mode & 0o777 == 0o600


def test_a_flaw_to_look_for_wakes_her_with_nothing_new(scripts):
    run, _ = scripts
    assert run("prepare", "repo:acme/priv", look_for="missing-checks") == 0
    assert Path("brief.md").read_text().startswith("Read the repository acme/priv for one kind of flaw.")
    raw = yaml.safe_load((archetype_dir("nemesis") / "dispatch.yaml").read_text())
    assert raw["options"]["look_for"]["choices"] == ["nothing", *nemesis_dispatch.LOOK_FOR]


def test_another_sets_findings_are_refused(scripts, capsys):
    run, _ = scripts
    assert run("prepare", "set:other") == 1
    assert "set s, not other" in capsys.readouterr().err


def test_the_scan_image_has_the_versions_the_docker_runner_pins():
    scanners = Path(__file__).parents[1] / "image/scanners"
    script, locked = (scanners / "install.sh").read_text(), (scanners / "requirements.txt").read_text()
    pins = {name: image.rsplit(":", 1)[1].removeprefix("v") for name, image in n.IMAGES.items()}
    assert f"\nGITLEAKS={pins['gitleaks']}\n" in script and f"\nTRUFFLEHOG={pins['trufflehog']}\n" in script
    assert f"\nOSV_SCANNER={pins['osv-scanner']}\n" in script and f"\nsemgrep=={pins['semgrep']} " in locked
