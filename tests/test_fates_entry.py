"""image/fates_entry.py: the Fates image's settings, set file, secrets and handoff to ergon."""
import importlib.util
import stat
import tomllib
from pathlib import Path

import pytest

from ergon import config

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fates_entry", ROOT / "image" / "fates_entry.py")
fe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fe)

ENV = {"FATES_REPOS": "tenishai/kobo, tenishai/bab tenishai/kobo", "FATES_AGENTS_DEFAULT": "v0.1.2",
       "GH_TOKEN": "ghp_test_not_real"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path))
    return tmp_path


def test_builtin_is_a_valid_agents_setting(home):
    s = fe.settings({**ENV, "FATES_AGENTS": "builtin"})
    assert s["agents"] == "builtin"
    text = fe.set_file(s, home)
    assert 'agents = "builtin"' in text
    assert str(home / "fates" / "agents-builtin" / "scripts" / "fates-dispatch.sh") in text


def test_settings_defaults_and_dedup():
    s = fe.settings(ENV)
    assert s == {"repos": ["tenishai/bab", "tenishai/kobo"], "label": "ready-for-review",
                 "post": True, "poll": 60, "agents": "v0.1.2"}
    assert fe.settings({**ENV, "FATES_AGENTS": "v0.2.0", "FATES_POST": "0", "FATES_LABEL": "fates",
                        "FATES_POLL": "30"}) == {
        "repos": ["tenishai/bab", "tenishai/kobo"], "label": "fates", "post": False, "poll": 30,
        "agents": "v0.2.0"}


@pytest.mark.parametrize("override, says", [
    ({"FATES_REPOS": ""}, "FATES_REPOS"),
    ({"FATES_REPOS": "kobo"}, "not owner/name"),
    ({"FATES_REPOS": "a/b/c"}, "not owner/name"),
    ({"FATES_POST": "yes"}, "FATES_POST"),
    ({"FATES_AGENTS": "main"}, "release tag"),
    ({"FATES_POLL": "29"}, "FATES_POLL"),
    ({"FATES_POLL": "1.5"}, "FATES_POLL"),
    ({"FATES_POLL": ""}, "FATES_POLL"),
    ({"FATES_LABEL": 'a"b'}, "FATES_LABEL"),
])
def test_bad_settings_are_refused(override, says):
    with pytest.raises(fe.Refused, match=says):
        fe.settings({**ENV, **override})


def test_set_file_is_valid_toml_with_merge_off_and_three_claude_code_fates(home):
    raw = tomllib.loads(fe.set_file(fe.settings(ENV), home / "fates"))
    review = raw["cabal"]["review"]
    assert review["enabled"] is True and review["label"] == "ready-for-review"
    # cabal's own default is 300 s, so a labelled PR sat for up to 5 minutes (issue 71).
    assert review["watch_poll_seconds"] == 60
    assert review["github_token_env"] == "GH_TOKEN"
    assert review["repos"] == {"tenishai/bab": {"merge": False}, "tenishai/kobo": {"merge": False}}
    assert review["prepare_command"][2] == str(home / "fates/fates/agents-v0.1.2/scripts/fates-dispatch.sh")
    assert review["prepare_command"][1] == f"FATES_WORKSPACES={home / 'fates/workspaces'}"
    assert raw["cabal"]["github_token_secret"] == "github-token"
    assert raw["fates"] == {"agents": "v0.1.2", "post": True}
    assert [(a["fate"], a["engine"]) for a in raw["agent"]] == [
        ("constance", "claude-code"), ("temperance", "claude-code"), ("prudence", "claude-code")]
    # cabal hands Prudence the last passing pre-pass seat's reply; it must be Temperance's.
    assert review["seats_default"] == ["constance", "temperance", "prudence"]


@pytest.mark.parametrize("post,kind", [("1", "github_review"), ("0", "reply_review")])
def test_prudences_seat_kind_follows_posting(home, post, kind):
    # Posting off, a github_review seat waits for a review that is never posted (issue 68).
    env = {**ENV, "FATES_POST": post}
    raw = tomllib.loads(fe.set_file(fe.settings(env), home / "fates"))
    assert raw["cabal"]["review"]["seat_kinds"] == {"constance": "prepass", "temperance": "prepass",
                                                   "prudence": kind}
    path = home / "fates.toml"
    path.write_text(fe.set_file(fe.settings(env), home / "fates"))
    assert config.load(path).fates.post is (post == "1")


def test_a_set_that_doesnt_post_but_waits_for_a_posted_review_is_refused(home):
    path = home / "fates.toml"
    text = fe.set_file(fe.settings({**ENV, "FATES_POST": "0"}), home / "fates")
    path.write_text(text.replace('prudence = "reply_review"', 'prudence = "github_review"'))
    with pytest.raises(config.ConfigError, match='post = false.*"reply_review"'):
        config.load(path)


def test_set_file_loads_in_ergon(home):
    path = home / "fates.toml"
    path.write_text(fe.set_file(fe.settings(ENV), home / "fates"))
    s = config.load(path)
    assert s.name == "fates" and s.fate_seats() == {
        "temperance": "claude-code", "constance": "claude-code", "prudence": "claude-code"}
    assert s.cabal_review["repos"]["tenishai/kobo"] == {"merge": False}


def test_set_file_hands_the_fates_the_image_runner_only_when_given_one(home):
    # agents issue 208: the image's sudo rule makes the entrypoint pass the prefix on.
    without = tomllib.loads(fe.set_file(fe.settings(ENV), home / "fates"))
    assert "runner" not in without["fates"]
    text = fe.set_file(fe.settings(ENV), home / "fates", fe.RUNNER)
    assert tomllib.loads(text)["fates"]["runner"] == list(fe.RUNNER)
    path = home / "fates.toml"
    path.write_text(text)
    assert config.load(path).fates.runner == fe.RUNNER


def test_older_agents_releases_are_not_given_the_prepass_dir_flag(home):
    # Their fates-dispatch.sh refuses a flag it doesn't know, which would end every review.
    for agents, given in (("builtin", True), ("v0.1.4", False), ("v0.1.5", True), ("v0.10.0", True)):
        s = tomllib.loads(fe.set_file(fe.settings({**ENV, "FATES_AGENTS": agents}), home / "fates"))
        assert ("--prepass-dir" in s["cabal"]["review"]["prepare_command"]) is given, agents


def test_image_runner_follows_runner_exec(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "RUNNER_EXEC", tmp_path / "runner-exec")
    assert fe.image_runner() is None
    (tmp_path / "runner-exec").write_text("#!/bin/sh\n")
    assert fe.image_runner() == fe.RUNNER


def test_up_writes_the_token_at_600_and_never_hands_it_to_ergon(home, monkeypatch):
    calls = []
    monkeypatch.setattr(fe.subprocess, "run", lambda argv, env, check: calls.append(("run", argv, env))
                        or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(fe.os, "execvpe", lambda f, argv, env: calls.append(("exec", argv, env)))
    fe.main(["up"], dict(ENV))
    for name in ("github-token", "prudence-gh-token"):
        p = home / "fates" / "secrets" / name
        assert p.read_text() == "ghp_test_not_real\n"
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert [c[1][:2] for c in calls] == [["ergon", "fates"], ["ergon", "up"]]
    # The render clones the private agents release, so it alone gets the token, through gh.
    render_env, up_env = calls[0][2], calls[1][2]
    assert render_env["GH_TOKEN"] == "ghp_test_not_real" and render_env["GIT_CONFIG_VALUE_0"] == "!gh auth git-credential"
    assert "GH_TOKEN" not in up_env and "GIT_CONFIG_COUNT" not in up_env
    assert (home / "fates" / "workspaces").is_dir()


def test_up_without_a_token_is_refused_and_writes_nothing(home, capsys):
    env = {k: v for k, v in ENV.items() if k != "GH_TOKEN"}
    assert fe.main(["up"], env) == 2
    assert "GH_TOKEN" in capsys.readouterr().err
    assert not (home / "fates" / "secrets").exists()


def test_login_needs_no_token_and_clones_nothing(home, monkeypatch):
    calls, renders = [], []
    monkeypatch.setattr(fe.subprocess, "run", lambda argv, env, check: renders.append(argv)
                        or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(fe.os, "execvpe", lambda f, argv, env: calls.append(argv))
    env = {k: v for k, v in ENV.items() if k != "GH_TOKEN"}
    fe.main(["login"], env)
    assert calls and calls[0][:2] == ["ergon", "login"]
    assert renders == []  # no `ergon fates`: the agents clone needs the token


def test_a_failed_render_stops_before_up(home, monkeypatch):
    calls = []
    monkeypatch.setattr(fe.subprocess, "run", lambda argv, env, check: type("R", (), {"returncode": 78})())
    monkeypatch.setattr(fe.os, "execvpe", lambda f, argv, env: calls.append(argv))
    assert fe.main(["up"], dict(ENV)) == 78
    assert calls == []


def test_an_unknown_command_is_usage(home):
    assert fe.main(["frobnicate"], dict(ENV)) == 2
