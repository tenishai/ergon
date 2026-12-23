"""ergon issue 61: an agent's commits run the repo's own commit checks."""
from __future__ import annotations

import os
import subprocess

from ergon import githooks


def _git(repo, *args, env=None, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=env, check=check)


def _repo(tmp_path, checks=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "w")
    _git(repo, "config", "user.email", "w@example.invalid")
    for name, body in (checks or {}).items():
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / name).write_text(body)
    (repo / "f.txt").write_text("x\n")
    _git(repo, "add", "-A")
    return repo


def _env(hooks):
    return {**os.environ, **githooks.env(hooks)}


def test_install_writes_the_loader_under_each_name_executable(tmp_path):
    d = githooks.install(tmp_path / "h")
    assert sorted(p.name for p in d.iterdir()) == sorted(githooks.NAMES)
    assert all(os.access(d / n, os.X_OK) and (d / n).read_text() == githooks.LOADER for n in githooks.NAMES)


def test_a_failing_repo_check_refuses_the_commit(tmp_path):
    hooks = githooks.install(tmp_path / "h")
    repo = _repo(tmp_path, {"check_comment_blocks.sh": "echo 'too long a comment' >&2; exit 1\n"})
    r = _git(repo, "commit", "-q", "-m", "m", env=_env(hooks), check=False)
    assert r.returncode != 0 and "too long a comment" in r.stderr
    assert _git(repo, "rev-parse", "--verify", "HEAD", check=False).returncode != 0  # nothing committed


def test_a_repo_without_the_checks_commits(tmp_path):
    hooks = githooks.install(tmp_path / "h")
    repo = _repo(tmp_path)
    assert _git(repo, "commit", "-q", "-m", "m", env=_env(hooks), check=False).returncode == 0


def test_the_message_check_gets_the_message_file(tmp_path):
    hooks = githooks.install(tmp_path / "h")
    out = tmp_path / "seen"
    repo = _repo(tmp_path, {"check_commit_msg_paths.sh": f'cp "$1" {out}\n'})
    _git(repo, "commit", "-q", "-m", "names f.txt", env=_env(hooks))
    assert out.read_text().startswith("names f.txt")


def test_a_hook_the_repo_installed_still_runs(tmp_path):
    hooks = githooks.install(tmp_path / "h")
    repo = _repo(tmp_path)
    own = repo / ".git" / "hooks" / "pre-commit"
    own.write_text("#!/bin/sh\necho 'repo hook says no' >&2\nexit 1\n")
    own.chmod(0o755)
    r = _git(repo, "commit", "-q", "-m", "m", env=_env(hooks), check=False)
    assert r.returncode != 0 and "repo hook says no" in r.stderr


def test_check_warns_about_a_bundle_whose_engine_drops_the_hooks_path(tmp_path):
    from types import SimpleNamespace

    from ergon.cli import hooks_unpassed

    def agent(name, engine, env, fate=None):
        b = tmp_path / name
        b.mkdir()
        key = "claude_code" if engine == "claude-code" else engine
        lines = f"name: {name}\nengine:\n  {key}:\n    model: m\n" + (f"    env: {env}\n" if env else "")
        (b / "agent.yaml").write_text(lines)
        return SimpleNamespace(name=name, engine=engine, fate=fate, bundle=b)

    passes = "[GIT_CONFIG_COUNT, GIT_CONFIG_KEY_0, GIT_CONFIG_VALUE_0]"
    s = SimpleNamespace(agents=[agent("ok", "pi", passes), agent("drops", "claude-code", "[GH_HOST]"),
                                agent("seat", "claude-code", None, fate="prudence"),
                                agent("talker", "litellm", None)])
    (w,) = hooks_unpassed(s)
    assert w.startswith("[[agent]] drops: engine.claude_code.env") and "GIT_CONFIG_COUNT" in w


def test_check_skips_an_agent_with_no_shell_like_the_primus():
    from types import SimpleNamespace

    from ergon.cli import hooks_unpassed
    from ergon.fates import archetype_dir

    s = SimpleNamespace(agents=[SimpleNamespace(name="primus", engine="claude-code", fate=None,
                                                bundle=archetype_dir("primus"))])
    assert hooks_unpassed(s) == []


def test_the_wright_archetype_passes_the_hooks_path_to_both_engines():
    from types import SimpleNamespace

    from ergon.cli import hooks_unpassed
    from ergon.fates import archetype_dir

    bundle = archetype_dir("wright")
    s = SimpleNamespace(agents=[SimpleNamespace(name="w", engine=e, fate=None, bundle=bundle)
                                for e in ("pi", "claude-code")])
    assert hooks_unpassed(s) == []
