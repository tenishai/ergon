"""`ergon init <repo>` (ergon issue 77): a set file and a starter brief for someone else's repo."""
import socket
import subprocess
import tomllib

import pytest

from ergon import EX_CONFIG
from ergon.cli import main
from ergon.config import load, parse_brief

from test_archetypes import HOUSE

REMOTE = "git@github.com:acme/widgets.git"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ERGON_HOME", str(tmp_path / "ergon-home"))
    return tmp_path


def git_repo(path, remote=REMOTE, files=None):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    for name, text in (files or {}).items():
        (path / name).write_text(text)
    return path


def init(home, repo, *extra):
    out = home / "set"
    return main(["init", str(repo), "--dir", str(out), "--yes", *extra]), out


def test_init_writes_a_set_ergon_check_accepts_and_a_brief_ergon_run_accepts(home, capsys):
    repo = git_repo(home / "src" / "Widgets", files={"pyproject.toml": "[project]\nname='w'\n"})
    rc, out = init(home, repo)
    assert rc == 0
    s = load(out / "ergon.toml")
    assert s.name == "widgets"
    assert [(a.name, a.engine) for a in s.agents] == [
        ("primus", "claude-code"), ("wright", "claude-code"), ("constance", "claude-code"),
        ("temperance", "claude-code"), ("prudence", "claude-code")]
    assert s.fates.tag == "builtin" and s.fates.post is False
    review = s.cabal_review
    assert review["repos"] == {"acme/widgets": {"merge": False}}
    assert review["seat_kinds"]["prudence"] == "reply_review"
    assert review["seats_default"] == ["constance", "temperance", "prudence"]
    assert s.github_token_secret == "github-token"
    b = parse_brief((out / "brief.md").read_bytes())
    assert b.agent == "primus" and b.done_repo == repo and b.done_check == "python -m pytest"
    assert main(["check", str(out / "ergon.toml")]) == 0
    said = capsys.readouterr().out
    assert "ergon login" in said and "github-token" in said and "ergon fates" in said and "--brief" in said


def test_post_and_merge_when_asked(home):
    repo = git_repo(home / "r", files={"go.mod": "module x\n"})
    rc, out = init(home, repo, "--post", "--merge", "--watch", "acme/widgets", "--watch", "acme/gears")
    assert rc == 0
    raw = tomllib.loads((out / "ergon.toml").read_text())
    assert raw["fates"]["post"] is True
    assert raw["cabal"]["review"]["seat_kinds"]["prudence"] == "github_review"
    assert raw["cabal"]["review"]["repos"] == {"acme/gears": {"merge": True}, "acme/widgets": {"merge": True}}
    assert parse_brief((out / "brief.md").read_bytes()).done_check == "go test ./..."


def test_a_repo_not_on_github_gets_no_review_and_no_fates(home):
    repo = git_repo(home / "r", remote="https://git.example.com/a/b.git", files={"Cargo.toml": ""})
    rc, out = init(home, repo)
    assert rc == 0
    s = load(out / "ergon.toml")
    assert [a.name for a in s.agents] == ["primus", "wright"]
    assert s.cabal_review is None and s.fates is None and s.github_token_secret is None


@pytest.mark.parametrize("files,check", [
    ({"Makefile": "build:\n\ttrue\ntest:\n\ttrue\n"}, "make test"),
    ({"Makefile": "build:\n\ttrue\n", "package.json": "{}"}, "npm test"),  # no test target: next marker
])
def test_the_check_is_detected(home, files, check):
    repo = git_repo(home / "r", files=files)
    rc, out = init(home, repo)
    assert rc == 0 and parse_brief((out / "brief.md").read_bytes()).done_check == check


def test_no_detectable_check_and_no_flag_is_refused(home, capsys):
    repo = git_repo(home / "r")
    rc, out = init(home, repo)
    assert rc == EX_CONFIG and "--check" in capsys.readouterr().err
    assert not out.exists()


def test_an_existing_set_is_refused_and_left_alone(home, capsys):
    repo = git_repo(home / "r", files={"go.mod": ""})
    assert init(home, repo)[0] == 0
    before = (home / "set" / "ergon.toml").read_text()
    rc, out = init(home, repo, "--check", "make check", "--post")
    assert rc == EX_CONFIG and "already exists" in capsys.readouterr().err
    assert (out / "ergon.toml").read_text() == before


def test_not_a_git_repo_is_refused(home, capsys):
    (home / "plain").mkdir()
    rc, _ = init(home, home / "plain", "--check", "true")
    assert rc == EX_CONFIG and "isn't a git repository" in capsys.readouterr().err


def test_a_bad_watch_is_refused(home, capsys):
    repo = git_repo(home / "r", files={"go.mod": ""})
    rc, _ = init(home, repo, "--watch", "not a repo")
    assert rc == EX_CONFIG and "not owner/name" in capsys.readouterr().err


def test_questions_are_asked_in_a_terminal(home, monkeypatch):
    repo = git_repo(home / "r", files={"go.mod": ""})
    replies = iter(["make ci", "acme/widgets, acme/gears", "y", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(replies))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["init", str(repo), "--dir", str(home / "set")]) == 0
    raw = tomllib.loads((home / "set" / "ergon.toml").read_text())
    assert raw["fates"]["post"] is True
    assert raw["cabal"]["review"]["repos"] == {"acme/gears": {"merge": False}, "acme/widgets": {"merge": False}}
    assert parse_brief((home / "set" / "brief.md").read_bytes()).done_check == "make ci"


def test_what_init_writes_names_nothing_of_ours(home):
    # The generated set and brief carry the user's paths, never ours (issue 77, item 4).
    repo = git_repo(home / "r", files={"go.mod": ""})
    rc, out = init(home, repo, "--name", "widgets")
    assert rc == 0
    for f in ("ergon.toml", "brief.md"):
        text = (out / f).read_text().replace(str(home), "<tmp>")
        hits = sorted({m.group(0) for m in HOUSE.finditer(text)} | {w for w in ("techne-next",) if w in text})
        assert not hits, f"{f} carries {hits}"


def test_the_review_script_the_set_names_is_where_ergon_fates_puts_it(home):
    repo = git_repo(home / "r", files={"go.mod": ""})
    rc, out = init(home, repo)
    assert rc == 0 and main(["fates", str(out / "ergon.toml")]) == 0
    prepare = load(out / "ergon.toml").cabal_review["prepare_command"]
    from pathlib import Path
    assert Path(prepare[2]).is_file() and Path(prepare[2]).name == "fates-dispatch.sh"


# --- --bento: the Fates in a bento's k3s -------------------------------------------------

IMAGE = "ghcr.io/tenishai/ergon:v0.2.0"


def bento(home, *extra):
    out = home / "bento-set"
    return main(["init", "--bento", IMAGE, "--dir", str(out), "--yes", *extra]), out


def test_bento_writes_the_guides_first_install_set_and_it_renders(home, monkeypatch):
    rc, out = bento(home, "--watch", "acme/widgets", "--reviewer", "acme-reviewer")
    assert rc == 0
    s = load(out / "ergon.toml")
    assert s.name == "fates" and s.deploy.image == IMAGE and s.deploy.api_server is None
    assert s.fates.post is True and s.fates.runner_pod
    assert s.github_token_secret == "gh-token"
    r = s.cabal_review
    assert r["review_logins"] == {"prudence": "acme-reviewer"}
    assert r["seat_kinds"]["prudence"] == "github_review"
    assert r["repos"] == {"acme/widgets": {"merge": False}}
    assert r["prepare_command"][2] == "/data/fates/fates/agents-builtin/scripts/fates-dispatch.sh"
    assert r["cleanup_command"][2] == "/data/fates/fates/agents-builtin/scripts/fates-cleanup.sh"
    assert [(a.name, a.fate, a.engine) for a in s.agents] == [
        ("constance", "constance", "claude-code"), ("temperance", "temperance", "claude-code"),
        ("prudence", "prudence", "claude-code")]
    from test_k8s_apply import SliceKubectl, ep_slice
    from ergon import k8s_apply
    from ergon.k8s import Render
    s = k8s_apply.with_api_server(s, "fates", SliceKubectl([ep_slice(["10.0.0.9"])]))
    assert Render(s, "fates").files()  # renders with nothing left to fill in


def test_check_passes_a_rendered_set_whose_ports_are_taken_here(home, capsys):
    # Its ports belong to pods in the cluster, so a local holder isn't a problem (issue 53).
    rc, out = bento(home, "--watch", "acme/widgets", "--reviewer", "acme-reviewer")
    assert rc == 0
    s = load(out / "ergon.toml")
    with socket.socket() as held:
        try:  # hold liminal's port, unless something on this machine already does
            held.bind(("127.0.0.1", s.ports()["liminal"]))
            held.listen()
        except OSError:
            pass
        assert main(["check", str(out / "ergon.toml")]) == 0
    assert "namespace fates" in capsys.readouterr().out


def test_bento_without_posting_reads_her_verdict_and_needs_no_login(home):
    rc, out = bento(home, "--watch", "acme/widgets", "--no-post")
    assert rc == 0
    raw = tomllib.loads((out / "ergon.toml").read_text())
    assert raw["fates"]["post"] is False
    assert raw["cabal"]["review"]["seat_kinds"]["prudence"] == "reply_review"
    assert "review_logins" not in raw["cabal"]["review"]


@pytest.mark.parametrize("extra,says", [
    ((), "at least one repo"),
    (("--watch", "acme/widgets"), "--reviewer"),
    (("--watch", "acme/widgets", "--reviewer", "bad login!"), "isn't a GitHub login"),
    (("--watch", "acme/widgets", "--check", "make test", "--no-post"), "review-only"),
])
def test_bento_refusals(home, capsys, extra, says):
    rc, out = bento(home, *extra)
    assert rc == EX_CONFIG and says in capsys.readouterr().err and not out.exists()


def test_bento_needs_a_tagged_image(home, capsys):
    rc = main(["init", "--bento", "ghcr.io/tenishai/ergon", "--watch", "a/b", "--no-post", "--yes",
               "--dir", str(home / "x")])
    assert rc == EX_CONFIG and "name a tag" in capsys.readouterr().err


def test_bento_set_names_nothing_of_ours(home):
    rc, out = bento(home, "--watch", "acme/widgets", "--reviewer", "acme-reviewer")
    text = (out / "ergon.toml").read_text()
    hits = sorted({m.group(0) for m in HOUSE.finditer(text)})
    assert rc == 0 and not hits and "techne-next" not in text
