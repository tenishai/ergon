"""Worktree receipts and `ergon carry` (ergon issue 56; design section 4.5).

Real git: a bare repo stands in for the server, a clone for the operator's checkout. The PR lookup
is stubbed through worktrees.pull_requests, the one place ergon asks gh; git itself is never faked.
"""
import sqlite3
import subprocess
from pathlib import Path

import pytest

from ergon import worktrees
from ergon.cli import main
from ergon.state import StateDir
from ergon.worktrees import CARRIED, UNCARRIED, UNKNOWN, PullRequest, Receipts

SET = "t-set"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Keep the operator's git config and ~/.ergon out of it, and fail loudly if gh is reached."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1",
                 "ERGON_HOME": str(tmp_path / "home")}.items():
        monkeypatch.setenv(k, v)

    def no_gh(repo, branch):
        raise AssertionError("a test reached the PR lookup without stubbing it")
    monkeypatch.setattr(worktrees, "pull_requests", no_gh)


@pytest.fixture
def prs(monkeypatch):
    """Set what the PR lookup answers: prs(PullRequest(...), ...) or prs(raises=Unknown(...))."""
    asked = []

    def set_answer(*answer, raises=None):
        def lookup(repo, branch):
            asked.append((Path(repo), branch))
            if raises:
                raise raises
            return list(answer)
        monkeypatch.setattr(worktrees, "pull_requests", lookup)
        return asked
    return set_answer


@pytest.fixture
def server(tmp_path):
    srv = tmp_path / "server.git"
    git("init", "-q", "--bare", "-b", "main", str(srv), cwd=tmp_path)
    seed = tmp_path / "seed"
    git("clone", "-q", str(srv), str(seed), cwd=tmp_path)
    (seed / "README").write_text("hello\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return srv


@pytest.fixture
def repo(tmp_path, server):
    """The operator's checkout, at <tmp>/src/proj, so worktrees land beside it."""
    (tmp_path / "src").mkdir()
    r = tmp_path / "src" / "proj"
    git("clone", "-q", str(server), str(r), cwd=tmp_path)
    return r


@pytest.fixture
def state():
    return StateDir(SET)


def scratch(tmp_path, server, name):
    """Another clone of the server, for changes made elsewhere (merges, rebases, other pushes)."""
    c = tmp_path / name
    git("clone", "-q", str(server), str(c), cwd=tmp_path)
    return c


def commit(wt, name, text="x\n"):
    (Path(wt) / name).write_text(text)
    git("add", name, cwd=wt)
    git("commit", "-q", "-m", f"add {name}", cwd=wt)
    return git("rev-parse", "HEAD", cwd=wt)


def make(state, repo, key="t1", branch="feat/t1"):
    return worktrees.new(state, repo, branch, key)


def verdict(state, key):
    return worktrees.check(Receipts(state).by_key(key))


# Receipts ------------------------------------------------------------------------------------

def test_receipt_written_and_bound(state, repo, server, capsys):
    base = git("rev-parse", "origin/main", cwd=repo)
    assert main(["worktree", "new", "--set", SET, "--repo", str(repo), "--branch", "feat/a", "--key", "a"]) == 0
    path = (repo.parent / "proj-wt-a").resolve()
    assert capsys.readouterr().out.strip() == str(path)
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "feat/a"
    assert git("rev-parse", "HEAD", cwd=path) == base

    assert state.worktrees_db == state.root / "worktrees.db"
    with sqlite3.connect(state.worktrees_db) as db:
        db.row_factory = sqlite3.Row
        row = dict(db.execute("SELECT * FROM receipts").fetchone())
    assert row["repo"] == str(repo.resolve()) and row["path"] == str(path.resolve())
    assert (row["branch"], row["base_sha"], row["key"], row["task_id"]) == ("feat/a", base, "a", None)
    assert row["created_at"] and row["carry_state"] is None

    assert main(["worktree", "bind", "--set", SET, "a", "task-123"]) == 0
    assert Receipts(state).by_key("a").task_id == "task-123"
    assert main(["worktree", "bind", "--set", SET, "a", "task-123"]) == 0  # same task again is fine
    assert main(["worktree", "bind", "--set", SET, "a", "task-999"]) == 1  # another task is refused
    assert main(["worktree", "bind", "--set", SET, "nope", "task-1"]) == 1
    assert Receipts(state).by_key("a").task_id == "task-123"
    capsys.readouterr()
    assert main(["worktree", "list", "--set", SET]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and out[0].startswith("a  task task-123  feat/a  ") and "not checked" in out[0]


def test_first_bind_returns_the_bound_row_and_the_cli_names_the_task(state, repo, capsys):
    made = make(state, repo, key="a", branch="feat/a")
    assert made.task_id is None
    r = Receipts(state).bind("a", "task-7")
    assert (r.key, r.path, r.task_id) == ("a", made.path, "task-7")

    make(state, repo, key="b", branch="feat/b")
    capsys.readouterr()
    assert main(["worktree", "bind", "--set", SET, "b", "task-8"]) == 0
    path = Receipts(state).by_key("b").path
    assert capsys.readouterr().out.strip() == f"ergon: b ({path}) is task task-8's worktree"


def test_key_or_path_in_use_is_refused(state, repo):
    make(state, repo, key="a", branch="feat/a")
    with pytest.raises(worktrees.WorktreeError, match="key a is already in use"):
        make(state, repo, key="a", branch="feat/other")
    # A directory already at the path (made by anyone) is refused before anything is written.
    (repo.parent / "proj-wt-b").mkdir()
    with pytest.raises(worktrees.WorktreeError, match="already in use"):
        make(state, repo, key="b", branch="feat/b")
    assert [r.key for r in Receipts(state).all()] == ["a"]
    with pytest.raises(worktrees.WorktreeError, match="key"):
        make(state, repo, key="../escape", branch="feat/c")


def test_failed_worktree_add_takes_the_receipt_back(state, repo):
    git("branch", "feat/taken", cwd=repo)
    with pytest.raises(worktrees.WorktreeError, match="worktree add failed"):
        make(state, repo, key="c", branch="feat/taken")
    assert Receipts(state).all() == []
    make(state, repo, key="c", branch="feat/free")  # the key is free again


# The carry rule ------------------------------------------------------------------------------

def test_clean_and_pushed_is_carried(state, repo):
    r = make(state, repo)
    sha = commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", cwd=r.path)
    code, lines = worktrees.carry(state, [r])
    assert code == 0 and lines == [f"ok t1: server has feat/t1 at {sha[:7]}"]
    got = Receipts(state).by_key("t1")
    assert got.carry_state == CARRIED and got.carried_at and got.carry_detail.startswith("server has")


def test_fresh_worktree_with_no_commits_is_carried(state, repo):
    r = make(state, repo)
    v = verdict(state, r.key)
    assert v.state == CARRIED and "no commit the server's branches lack" in v.detail


def test_dirty_is_uncarried(state, repo, capsys):
    r = make(state, repo)
    commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", cwd=r.path)
    (Path(r.path) / "new.txt").write_text("not added\n")
    assert main(["carry", "--set", SET, "--key", "t1"]) == 1
    assert "UNCARRIED t1: 1 uncommitted or new path(s): new.txt" in capsys.readouterr().out
    assert Receipts(state).by_key("t1").carry_state == UNCARRIED
    # A modified tracked file counts too.
    (Path(r.path) / "new.txt").unlink()
    (Path(r.path) / "a.txt").write_text("changed\n")
    assert verdict(state, "t1").state == UNCARRIED


def test_unpushed_with_no_pr_is_uncarried(state, repo, prs):
    asked = prs()
    r = make(state, repo)
    commit(r.path, "a.txt")
    v = verdict(state, r.key)
    assert v.state == UNCARRIED and "is not on the server and has no PR" in v.detail
    assert asked == [(repo.resolve(), "feat/t1")]


def test_pushed_then_more_commits_is_uncarried(state, repo, prs):
    prs()
    r = make(state, repo)
    commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", cwd=r.path)
    commit(r.path, "b.txt")
    assert verdict(state, r.key).state == UNCARRIED


def rebase_elsewhere(tmp_path, server, local_sha, pr_number=1):
    """Main moves on, and the branch is rebased onto it and pushed from another clone, with a PR
    head at the rebased commit. Returns the rebased sha."""
    other = scratch(tmp_path, server, "other")
    commit(other, "main-moved.txt")
    git("push", "-q", "origin", "HEAD:main", cwd=other)
    git("fetch", "-q", str(tmp_path / "src" / "proj"), "feat/t1", cwd=other)
    git("cherry-pick", local_sha, cwd=other)
    rebased = git("rev-parse", "HEAD", cwd=other)
    git("push", "-q", "origin", f"{rebased}:refs/heads/feat/t1", f"{rebased}:refs/pull/{pr_number}/head", cwd=other)
    return rebased


def test_rebased_then_pushed_is_carried_via_cherry(state, repo, server, tmp_path, prs):
    r = make(state, repo)
    local = commit(r.path, "a.txt")
    rebased = rebase_elsewhere(tmp_path, server, local)
    assert rebased != local
    prs(PullRequest(1, "OPEN", rebased))
    v = verdict(state, r.key)
    assert v.state == CARRIED and v.detail == "PR 1 (OPEN) holds every local commit of feat/t1"


def test_rebased_pr_missing_a_local_commit_is_uncarried(state, repo, server, tmp_path, prs):
    r = make(state, repo)
    first = commit(r.path, "a.txt")
    rebased = rebase_elsewhere(tmp_path, server, first)
    commit(r.path, "b.txt")  # made after the rebase, so no PR holds its patch
    prs(PullRequest(1, "OPEN", rebased))
    v = verdict(state, r.key)
    assert v.state == UNCARRIED and "PR 1 (OPEN) lacks 1" in v.detail


def test_squash_merged_and_branch_deleted_is_carried_via_the_pr_head(state, repo, server, tmp_path, prs):
    """The squash-merge trap (design section 4.5): after the merge the branch is gone from the
    server and none of its commits is on main by sha, yet the work is carried."""
    r = make(state, repo)
    commit(r.path, "a.txt")
    head = commit(r.path, "b.txt")
    git("push", "-q", "origin", "feat/t1", f"{head}:refs/pull/7/head", cwd=r.path)
    merger = scratch(tmp_path, server, "merger")
    git("fetch", "-q", "origin", "feat/t1", cwd=merger)
    git("merge", "-q", "--squash", "FETCH_HEAD", cwd=merger)
    git("commit", "-q", "-m", "feat/t1 (squashed)", cwd=merger)
    git("push", "-q", "origin", "HEAD:main", ":refs/heads/feat/t1", cwd=merger)

    # The naive check would call this lost: two commits not on main and no branch on the server.
    git("fetch", "-q", "origin", cwd=repo)
    assert len(git("rev-list", head, "--not", "origin/main", cwd=repo).split()) == 2
    assert git("ls-remote", "--heads", "origin", "feat/t1", cwd=repo) == ""

    prs(PullRequest(7, "MERGED", head))
    v = verdict(state, r.key)
    assert v.state == CARRIED and v.detail == "PR 7 (MERGED) holds every local commit of feat/t1"


def test_ls_remote_failure_is_unknown(state, repo, capsys):
    r = make(state, repo)
    commit(r.path, "a.txt")
    git("remote", "set-url", "origin", str(repo.parent / "no-such-server.git"), cwd=repo)
    assert main(["carry", "--set", SET, "--key", "t1"]) == 3
    assert "UNKNOWN t1: git ls-remote origin failed" in capsys.readouterr().out
    assert Receipts(state).by_key("t1").carry_state == UNKNOWN


def test_pr_lookup_failure_is_unknown(state, repo, prs):
    prs(raises=worktrees.Unknown("gh pr list failed: no network"))
    r = make(state, repo)
    commit(r.path, "a.txt")
    v = verdict(state, r.key)
    assert v == worktrees.Verdict(UNKNOWN, "gh pr list failed: no network")


def test_pr_head_not_in_clone_is_unknown(state, repo, prs):
    prs(PullRequest(3, "OPEN", "0" * 40))
    r = make(state, repo)
    commit(r.path, "a.txt")
    v = verdict(state, r.key)
    assert v.state == UNKNOWN and "PR 3 head 0000000 is not in this clone" in v.detail


def test_missing_worktree_is_unknown(state, repo):
    r = make(state, repo)
    git("worktree", "remove", r.path, cwd=repo)
    assert verdict(state, r.key) == worktrees.Verdict(UNKNOWN, f"worktree {r.path} is missing")


def test_fetch_failure_after_ls_remote_is_unknown(state, repo):
    r = make(state, repo)
    commit(r.path, "a.txt")
    # ls-remote works, but the fetch can't write carry's refs: a plain file sits where their directory goes.
    refs = repo / ".git" / "refs" / "ergon" / "carry"
    refs.mkdir(parents=True)
    (refs / "heads").write_text("in the way\n")
    v = verdict(state, r.key)
    assert v.state == UNKNOWN and v.detail.startswith("git fetch of the server's branches and PR heads failed")


def test_carry_by_task_and_exit_codes(state, repo, prs, capsys):
    prs()
    a = make(state, repo, key="a", branch="feat/a")
    b = make(state, repo, key="b", branch="feat/b")
    Receipts(state).bind("a", "T1")
    Receipts(state).bind("b", "T2")
    commit(a.path, "a.txt")
    git("push", "-q", "origin", "feat/a", cwd=a.path)
    commit(b.path, "b.txt")
    assert main(["carry", "--set", SET, "T1"]) == 0
    assert main(["carry", "--set", SET, "T2"]) == 1
    assert main(["carry", "--set", SET, "--all"]) == 1
    assert main(["carry", "--set", SET, "no-such-task"]) == 3
    out = capsys.readouterr()
    assert "no receipted worktree for task no-such-task" in out.err


def test_unreceipted_worktree_in_the_same_repo_is_never_listed(state, repo, prs, capsys):
    prs()
    make(state, repo)
    theirs = repo.parent / "someone-elses"
    git("worktree", "add", "-q", "-b", "theirs", str(theirs), "origin/main", cwd=repo)
    commit(theirs, "unpushed.txt")
    (theirs / "dirty.txt").write_text("dirty\n")
    assert main(["worktree", "list", "--set", SET]) == 0
    assert main(["carry", "--set", SET, "--all"]) == 0  # theirs is dirty and unpushed, and not ours
    out = capsys.readouterr().out
    assert "someone-elses" not in out and "theirs" not in out
    lines = out.splitlines()
    assert len(lines) == 2 and lines[0].startswith("t1  ") and lines[1].startswith("ok t1: ")
    assert [r.key for r in Receipts(state).all()] == ["t1"]


def test_local_rebase_onto_newer_main_after_push_is_carried(state, repo, server, tmp_path, prs):
    """Main's own commits never count against a PR: only commits the server lacks are compared."""
    r = make(state, repo)
    pushed = commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", f"{pushed}:refs/pull/2/head", cwd=r.path)
    other = scratch(tmp_path, server, "other")
    commit(other, "main-moved.txt")
    git("push", "-q", "origin", "HEAD:main", cwd=other)
    git("fetch", "-q", "origin", cwd=r.path)
    git("rebase", "-q", "origin/main", cwd=r.path)
    assert git("rev-parse", "HEAD", cwd=r.path) != pushed
    prs(PullRequest(2, "OPEN", pushed))
    v = verdict(state, r.key)
    assert v.state == CARRIED and "PR 2 (OPEN)" in v.detail


def test_branch_deleted_on_the_server_is_not_carried_by_a_stale_ref(state, repo, server, tmp_path, prs):
    """carry's fetch prunes, so a branch deleted on the server stops vouching for its commits."""
    prs()
    r = make(state, repo)
    first = commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", cwd=r.path)
    commit(r.path, "b.txt")
    assert verdict(state, r.key).state == UNCARRIED  # this run fetches feat/t1 into carry's refs
    git("reset", "-q", "--hard", first, cwd=r.path)
    git("push", "-q", "origin", ":refs/heads/feat/t1", cwd=r.path)
    v = verdict(state, r.key)
    assert v.state == UNCARRIED and "no PR" in v.detail


def test_an_uncomparable_pr_head_makes_it_unknown_not_uncarried(state, repo, prs):
    r = make(state, repo)
    sha = commit(r.path, "a.txt")
    git("push", "-q", "origin", f"{sha}:refs/pull/4/head", cwd=r.path)
    commit(r.path, "b.txt")
    prs(PullRequest(4, "OPEN", sha), PullRequest(5, "OPEN", "f" * 40))
    v = verdict(state, r.key)
    assert v.state == UNKNOWN and "PR 5 head fffffff" in v.detail


def test_uncarried_outranks_unknown_in_the_exit_code(state, repo, prs):
    prs()
    a = make(state, repo, key="a", branch="feat/a")
    b = make(state, repo, key="b", branch="feat/b")
    commit(a.path, "a.txt")
    git("worktree", "remove", b.path, cwd=repo)
    code, lines = worktrees.carry(state, Receipts(state).all())
    assert code == 1 and lines[0].startswith("UNCARRIED a:") and lines[1].startswith("UNKNOWN b:")
    code, _ = worktrees.carry(state, [Receipts(state).by_key("b")])
    assert code == 3


# The reaper ----------------------------------------------------------------------------------

def branch_exists(repo, branch):
    return subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=repo,
                          capture_output=True, check=False).returncode == 0


@pytest.fixture
def cabal(monkeypatch):
    """Set what cabal's running-tasks list answers: cabal("T1", ...) or cabal(raises=work.Unknown(...))."""
    from ergon import work

    def set_answer(*task_ids, raises=None):
        def running(state):
            if raises:
                raise raises
            return {"tasks": [{"task_id": t, "target_agent": "wright"} for t in task_ids]}
        monkeypatch.setattr(work, "running", running)
    return set_answer


def merged(state, repo, prs, key="t1", branch="feat/t1", pr=7):
    """A worktree with one pushed commit whose PR merged at that commit."""
    r = make(state, repo, key=key, branch=branch)
    head = commit(r.path, f"{key}.txt")
    git("push", "-q", "origin", branch, cwd=r.path)
    prs(PullRequest(pr, "MERGED", head))
    return r, head


def reap_lines(state, apply=False):
    code, lines = worktrees.reap(state, apply=apply)
    return code, lines


def test_reap_merged_and_clean_is_listed_then_removed_with_apply(state, repo, prs, capsys):
    r, head = merged(state, repo, prs)
    assert main(["reap", "--set", SET]) == 0
    out = capsys.readouterr()
    assert out.out.splitlines() == [f"remove t1: PR 7 merged at {head[:7]}, the worktree's tip, and it is clean"]
    assert "dry run" in out.err
    assert Path(r.path).is_dir() and branch_exists(repo, "feat/t1")  # only listed
    assert Receipts(state).by_key("t1").removing_at is None

    assert main(["reap", "--set", SET, "--apply"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"remove t1: PR 7 merged at {head[:7]}, the worktree's tip, and it is clean"]
    assert not Path(r.path).exists() and not branch_exists(repo, "feat/t1")
    assert str(Path(r.path).resolve()) not in git("worktree", "list", "--porcelain", cwd=repo)
    got = Receipts(state).by_key("t1")
    assert got.removed_at and got.removing_at  # marked removed, not deleted
    assert git("ls-remote", "--heads", "origin", "feat/t1", cwd=repo)  # the remote branch is left alone

    assert main(["worktree", "list", "--set", SET]) == 0
    assert "removed at" in capsys.readouterr().out
    assert main(["reap", "--set", SET, "--apply"]) == 0  # a removed receipt is no longer a candidate
    assert capsys.readouterr().out == ""
    assert main(["carry", "--set", SET, "--key", "t1"]) == 0


def test_reap_squash_merged_branch_is_deleted_with_capital_d(state, repo, server, tmp_path, prs):
    """After a squash merge, git branch -d refuses the branch; reap must still delete it."""
    merged(state, repo, prs)
    merger = scratch(tmp_path, server, "merger")
    git("fetch", "-q", "origin", "feat/t1", cwd=merger)
    git("merge", "-q", "--squash", "FETCH_HEAD", cwd=merger)
    git("commit", "-q", "-m", "squashed", cwd=merger)
    git("push", "-q", "origin", "HEAD:main", ":refs/heads/feat/t1", cwd=merger)
    git("fetch", "-q", "--prune", "origin", cwd=repo)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("remove t1: ")
    assert not branch_exists(repo, "feat/t1")


def test_reap_dirty_is_kept(state, repo, prs):
    r, _ = merged(state, repo, prs)
    (Path(r.path) / "notes.txt").write_text("not added\n")
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == ["keep t1: 1 uncommitted or new path(s): notes.txt"]
    assert Path(r.path).is_dir() and branch_exists(repo, "feat/t1")
    got = Receipts(state).by_key("t1")
    assert got.removing_at is None and got.removed_at is None


def test_reap_tip_that_differs_from_pr_head_is_salvaged_to_the_rescue_ref_then_removed(state, repo, prs):
    r, head = merged(state, repo, prs)
    tip = commit(r.path, "after-merge.txt")  # the only copy of this commit
    code, lines = reap_lines(state)
    assert code == 0 and lines == [(f"remove t1: PR 7 merged at {head[:7]} but the tip is {tip[:7]}; "
                                    "its commits are saved to wright/rescue/t1 first")]
    assert git("ls-remote", "origin", "refs/heads/wright/rescue/t1", cwd=repo) == ""  # a dry run saves nothing
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [(f"remove t1: PR 7 merged at {head[:7]} but the tip is {tip[:7]}; "
                                    "its commits are saved to origin wright/rescue/t1")]
    assert git("ls-remote", "origin", "refs/heads/wright/rescue/t1", cwd=repo).split()[0] == tip
    assert not Path(r.path).exists() and not branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removed_at


def test_reap_diverged_tip_is_salvaged_too(state, repo, prs):
    """A rebased branch: the tip is not a descendant of the merged PR head, and is still saved."""
    r, head = merged(state, repo, prs)
    git("reset", "-q", "--hard", "HEAD~1", cwd=r.path)
    tip = commit(r.path, "rebased.txt")
    assert subprocess.run(["git", "merge-base", "--is-ancestor", head, tip], cwd=r.path,
                          check=False).returncode == 1  # diverged, not past the PR head
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [(f"remove t1: PR 7 merged at {head[:7]} but the tip is {tip[:7]}; "
                                    "its commits are saved to origin wright/rescue/t1")]
    assert git("ls-remote", "origin", "refs/heads/wright/rescue/t1", cwd=repo).split()[0] == tip
    assert not Path(r.path).exists() and not branch_exists(repo, "feat/t1")


def test_reap_salvage_falls_back_to_a_bundle_when_the_push_fails(state, repo, prs, tmp_path):
    r, _ = merged(state, repo, prs)
    tip = commit(r.path, "after-merge.txt")
    git("remote", "set-url", "--push", "origin", str(tmp_path / "no-such-server.git"), cwd=repo)
    code, lines = reap_lines(state, apply=True)
    bundle = state.root / "rescue" / f"t1-{tip[:12]}.bundle"
    assert code == 0 and lines[0].endswith(f"its commits are saved to {bundle}")
    assert not Path(r.path).exists()
    heads = git("bundle", "list-heads", str(bundle), cwd=repo)
    assert heads.split() == [tip, "refs/heads/feat/t1"]


def test_reap_salvage_failure_keeps(state, repo, prs, tmp_path):
    r, head = merged(state, repo, prs)
    tip = commit(r.path, "after-merge.txt")
    git("remote", "set-url", "--push", "origin", str(tmp_path / "no-such-server.git"), cwd=repo)
    state.root.mkdir(parents=True, exist_ok=True)
    (state.root / "rescue").write_text("a file where the bundle directory goes\n")
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and len(lines) == 1
    assert lines[0].startswith(f"keep t1: PR 7 merged at {head[:7]} but the tip is {tip[:7]}, "
                               "and saving its commits failed: push to origin wright/rescue/t1 failed")
    assert "can't make" in lines[0]
    assert Path(r.path).is_dir() and git("rev-parse", "HEAD", cwd=r.path) == tip
    assert branch_exists(repo, "feat/t1")
    got = Receipts(state).by_key("t1")
    assert got.removing_at is None and got.removed_at is None


def test_reap_crash_after_removing_at_is_finished_on_the_next_run(state, repo, prs):
    r, _ = merged(state, repo, prs)
    # A run claimed it, then died partway through git's delete: some files and the .git file gone.
    assert Receipts(state).mark_removing("t1")
    (Path(r.path) / "t1.txt").unlink()
    (Path(r.path) / ".git").unlink()
    code, lines = reap_lines(state)
    assert code == 0 and lines[0].startswith("finish-remove t1: removal started at ")
    assert Path(r.path).is_dir()  # a dry run finishes nothing
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("finish-remove t1: ") and "finished" in lines[0]
    assert not Path(r.path).exists() and not branch_exists(repo, "feat/t1")
    assert str(Path(r.path).resolve()) not in git("worktree", "list", "--porcelain", cwd=repo)
    assert Receipts(state).by_key("t1").removed_at


def test_reap_crash_after_the_tree_was_deleted_prunes_and_drops_the_branch(state, repo, prs):
    import shutil
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    shutil.rmtree(r.path)  # deleted, but git's entry and the branch are left
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and "finished" in lines[0]
    assert str(Path(r.path).resolve()) not in git("worktree", "list", "--porcelain", cwd=repo)
    assert not branch_exists(repo, "feat/t1") and Receipts(state).by_key("t1").removed_at


def test_reap_finish_deletes_a_tree_whose_git_file_is_gone(state, repo, prs):
    """git worktree remove --force can't remove a tree it can't validate; finish-remove deletes it,
    because git worktree list still lists the path and its .git file is missing."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    (Path(r.path) / ".git").unlink()  # every other file is left
    assert (Path(r.path) / "t1.txt").is_file()
    # A repo above the tree: git -C <tree> would find it, so the missing .git must be seen first.
    git("init", "-q", str(Path(r.path).parent), cwd=Path(r.path).parent)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("finish-remove t1: ") and "finished" in lines[0]
    assert not Path(r.path).exists() and not branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removed_at


def test_reap_finish_keeps_a_tree_locked_after_the_claim(state, repo, prs):
    """A tree locked since removing_at was written is held by someone: kept, not deleted, and the
    claim is taken back."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    git("worktree", "lock", "--reason", "in use", r.path, cwd=repo)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [
        "keep t1: locked (in use); removal not finished, and the claim is taken back"]
    assert (Path(r.path) / ".git").is_file() and (Path(r.path) / "t1.txt").is_file()
    assert branch_exists(repo, "feat/t1")
    got = Receipts(state).by_key("t1")
    assert got.removing_at is None and got.removed_at is None
    assert reap_lines(state, apply=True)[1] == ["keep t1: locked (in use)"]  # back to the full checks


def test_reap_finish_skips_any_other_forced_remove_failure(state, repo, prs, monkeypatch):
    """A forced remove that fails on a tree git can still use is a skip: nothing is deleted and
    removing_at stays set, so the next run tries again."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    real = worktrees._git

    def refuse_remove(*args, **kw):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: refused for the test")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", refuse_remove)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == [("skip t1: git worktree remove --force failed: fatal: refused for the test; "
                                    "the next run tries again")]
    assert (Path(r.path) / ".git").is_file() and (Path(r.path) / "t1.txt").is_file()
    got = Receipts(state).by_key("t1")
    assert got.removing_at and got.removed_at is None


def test_reap_finish_skips_when_git_cannot_say_whether_it_is_still_a_tree(state, repo, prs, monkeypatch):
    """If the forced remove fails and git can't be run to check the tree, nothing is deleted."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    real = worktrees._git

    def no_git(*args, **kw):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: refused for the test")
        if args[:2] == ("rev-parse", "--git-dir"):
            return subprocess.CompletedProcess(args, 255, "", "git timed out for the test")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", no_git)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == [f"skip t1: git rev-parse in {r.path} failed: git timed out for the test; "
                                   f"the next run tries again"]
    assert (Path(r.path) / "t1.txt").is_file() and Receipts(state).by_key("t1").removing_at


def test_reap_finish_keeps_a_usable_tree_that_gained_work_after_the_claim(state, repo, prs):
    """--force would delete them, so a tree git can still use that has new or modified files since
    removing_at was written is kept, and the claim is taken back."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    (Path(r.path) / "precious.txt").write_text("work\n")
    (Path(r.path) / "t1.txt").write_text("changed\n")
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [
        "keep t1: 2 uncommitted or new path(s) appeared after it was judged: t1.txt precious.txt; "
        "removal not finished, and the claim is taken back"]
    assert (Path(r.path) / "precious.txt").read_text() == "work\n"
    assert (Path(r.path) / "t1.txt").read_text() == "changed\n" and branch_exists(repo, "feat/t1")
    got = Receipts(state).by_key("t1")
    assert got.removing_at is None and got.removed_at is None
    assert reap_lines(state, apply=True)[1][0].startswith("keep t1: 2 uncommitted or new path(s): ")


def test_reap_finish_forces_a_usable_tree_whose_only_changes_are_deleted_files(state, repo, prs):
    """A delete that stopped partway leaves tracked files missing and nothing new; their contents
    are in HEAD, so finish-remove still finishes."""
    r, _ = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1")
    (Path(r.path) / "t1.txt").unlink()
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("finish-remove t1: ") and "finished" in lines[0]
    assert not Path(r.path).exists() and Receipts(state).by_key("t1").removed_at


def test_reap_files_written_just_before_the_unforced_remove_survive_this_run_and_the_next(
        state, repo, prs, monkeypatch):
    """assess() saw a clean tree, then a file was written before git worktree remove ran. Git
    refuses and deletes nothing; the claim is taken back, so the next --apply doesn't force it."""
    r, _ = merged(state, repo, prs)
    real = worktrees._git
    precious = Path(r.path) / "precious.txt"

    def write_then_remove(*args, **kw):
        if args[:2] == ("worktree", "remove") and "--force" not in args:
            precious.write_text("work\n")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", write_then_remove)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and len(lines) == 1
    assert lines[0].startswith("keep t1: 1 uncommitted or new path(s) appeared after it was judged: "
                               "precious.txt; git worktree remove refused (")
    assert lines[0].endswith("), and the claim is taken back")
    assert precious.read_text() == "work\n" and branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removing_at is None

    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == ["keep t1: 1 uncommitted or new path(s): precious.txt"]
    assert precious.read_text() == "work\n" and Receipts(state).by_key("t1").removed_at is None


def test_reap_unforced_remove_that_deleted_files_keeps_the_claim(state, repo, prs, monkeypatch):
    """A remove that fails after deleting tracked files has started: removing_at stays set, and the
    next run finishes it."""
    r, _ = merged(state, repo, prs)
    real = worktrees._git

    def delete_then_fail(*args, **kw):
        if args[:2] == ("worktree", "remove") and "--force" not in args:
            (Path(r.path) / "t1.txt").unlink()
            return subprocess.CompletedProcess(args, 128, "", "fatal: stopped for the test")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", delete_then_fail)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == [
        "skip t1: git worktree remove failed partway (fatal: stopped for the test); the next run finishes it"]
    assert Receipts(state).by_key("t1").removing_at

    monkeypatch.setattr(worktrees, "_git", real)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and "finished" in lines[0] and not Path(r.path).exists()


def test_reap_failed_unforced_remove_takes_the_claim_back(state, repo, prs, monkeypatch):
    """If git refuses before deleting anything, removing_at is cleared, so the next run doesn't
    force through a removal whose checks it hasn't redone."""
    r, _ = merged(state, repo, prs)
    real = worktrees._git

    def refuse_remove(*args, **kw):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: refused for the test")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", refuse_remove)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == ["skip t1: git worktree remove failed: fatal: refused for the test"]
    assert Receipts(state).by_key("t1").removing_at is None and Path(r.path).is_dir()


def test_reap_commit_made_during_the_pr_lookup_is_kept(state, repo, prs, monkeypatch):
    """The tip is read before GitHub is asked. A commit made meanwhile leaves the tree clean."""
    r, head = merged(state, repo, prs)
    late = []

    def lookup(_repo, _branch):
        if not late:
            late.append(commit(r.path, "late.txt"))
        return [PullRequest(7, "MERGED", head)]
    monkeypatch.setattr(worktrees, "pull_requests", lookup)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [f"keep t1: feat/t1 moved from {head[:7]} to {late[0][:7]} after it was judged"]
    assert Path(r.path).is_dir() and git("rev-parse", "feat/t1", cwd=repo) == late[0]
    assert Receipts(state).by_key("t1").removing_at is None


def test_reap_commit_made_after_the_salvage_is_kept(state, repo, prs, monkeypatch):
    r, _ = merged(state, repo, prs)
    commit(r.path, "extra.txt")
    real, late = worktrees.salvage, []

    def salvage(st, receipt):
        out = real(st, receipt)
        late.append(commit(r.path, "late.txt"))
        return out
    monkeypatch.setattr(worktrees, "salvage", salvage)
    _, lines = reap_lines(state, apply=True)
    assert lines[0].startswith("keep t1: feat/t1 moved")
    assert Path(r.path).is_dir() and git("rev-parse", "feat/t1", cwd=repo) == late[0]


def commit_detached(path, name):
    git("checkout", "-q", "--detach", cwd=path)
    return commit(path, name)


def test_reap_commit_made_on_a_detached_head_during_the_pr_lookup_is_kept(state, repo, prs, monkeypatch):
    """It moves HEAD and not the branch, and HEAD's reflog goes with the worktree."""
    r, head = merged(state, repo, prs)
    late = []

    def lookup(_repo, _branch):
        if not late:
            late.append(commit_detached(r.path, "late.txt"))
        return [PullRequest(7, "MERGED", head)]
    monkeypatch.setattr(worktrees, "pull_requests", lookup)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [
        f"keep t1: the worktree's HEAD moved from {head[:7]} to {late[0][:7]} after it was judged"]
    assert git("rev-parse", "HEAD", cwd=r.path) == late[0] and branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removing_at is None


def test_reap_commit_made_after_the_claim_keeps_the_branch_and_is_not_carried(state, repo, prs, monkeypatch):
    """The last window: the claim is written, then a commit lands, then the worktree goes."""
    r, head = merged(state, repo, prs)
    real, late = Receipts.mark_removing, []

    def mark(self, key, tip=None):
        ok = real(self, key, tip)
        late.append(commit(r.path, "late.txt"))
        return ok
    monkeypatch.setattr(Receipts, "mark_removing", mark)
    _, lines = reap_lines(state, apply=True)
    assert lines == [f"keep t1: worktree removed, but feat/t1 moved from {head[:7]} to {late[0][:7]} after it was "
                     "judged, so the branch is kept"]
    assert not Path(r.path).exists() and git("rev-parse", "feat/t1", cwd=repo) == late[0]
    assert verdict(state, "t1").state == UNCARRIED
    git("branch", "-D", "feat/t1", cwd=repo)
    assert verdict(state, "t1").state == CARRIED
    git("branch", "feat/t1", "main", cwd=repo)  # a new branch that reuses the name
    assert verdict(state, "t1").state == CARRIED
    repo.rename(repo.with_name("moved-away"))
    assert verdict(state, "t1").state == UNKNOWN


@pytest.mark.parametrize("how", [commit, commit_detached])
def test_reap_finish_keeps_a_tree_that_gained_a_commit_after_the_claim(state, repo, prs, how):
    """A run died after its claim, then someone committed: nothing is removed, the claim is taken back."""
    r, head = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1", head)
    late = how(r.path, "late.txt")
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].endswith(f"moved from {head[:7]} to {late[:7]} after it was judged; "
                                           "removal not finished, and the claim is taken back")
    assert git("rev-parse", "HEAD", cwd=r.path) == late and branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removing_at is None


def test_reap_finish_keeps_a_branch_that_moved_after_the_tree_was_removed(state, repo, prs):
    """A run died after it removed the worktree, then the branch moved: the next run keeps the branch."""
    r, head = merged(state, repo, prs)
    assert Receipts(state).mark_removing("t1", head)
    git("worktree", "remove", r.path, cwd=repo)
    git("checkout", "-q", "feat/t1", cwd=repo)
    late = commit(repo, "late.txt")
    git("checkout", "-q", "main", cwd=repo)
    _, lines = reap_lines(state, apply=True)
    assert lines == [f"keep t1: worktree removed, but feat/t1 moved from {head[:7]} to {late[:7]} after it was "
                     "judged, so the branch is kept"]
    assert git("rev-parse", "feat/t1", cwd=repo) == late
    assert verdict(state, "t1").state == UNCARRIED


def test_reap_branch_that_cannot_be_re_read_is_skipped(state, repo, prs, monkeypatch):
    r, head = merged(state, repo, prs)

    def lookup(_repo, _branch):
        git("update-ref", "-d", "refs/heads/feat/t1", cwd=repo)
        return [PullRequest(7, "MERGED", head)]
    monkeypatch.setattr(worktrees, "pull_requests", lookup)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines[0].startswith("skip t1: git rev-parse feat/t1 failed")
    assert Path(r.path).is_dir()


def test_reap_failed_branch_drop_after_removal_keeps_the_claim_and_the_next_run_finishes(
        state, repo, prs, monkeypatch):
    """A skip under --apply can follow a deletion: the worktree is gone but git branch -D failed.
    removing_at stays set, so the next run finishes the removal."""
    r, _ = merged(state, repo, prs)
    real = worktrees._git

    def refuse_branch_drop(*args, **kw):
        if args[:2] == ("branch", "-D"):
            return subprocess.CompletedProcess(args, 1, "", "error: refused for the test")
        return real(*args, **kw)
    monkeypatch.setattr(worktrees, "_git", refuse_branch_drop)
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == [("skip t1: worktree removed, but git branch -D feat/t1 failed: "
                                    "error: refused for the test; the next run finishes it")]
    assert not Path(r.path).exists() and branch_exists(repo, "feat/t1")
    got = Receipts(state).by_key("t1")
    assert got.removing_at and got.removed_at is None

    monkeypatch.setattr(worktrees, "_git", real)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("finish-remove t1: ") and "finished" in lines[0]
    assert not branch_exists(repo, "feat/t1") and Receipts(state).by_key("t1").removed_at


def test_reap_running_task_worktree_is_kept(state, repo, prs, cabal):
    r, _ = merged(state, repo, prs)
    Receipts(state).bind("t1", "T1")
    cabal("T1")
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == ["keep t1: task T1 is running"]
    assert Path(r.path).is_dir()
    cabal("T2")  # once T1 is no longer running, it goes
    code, lines = reap_lines(state, apply=True)
    assert lines[0].startswith("remove t1: ") and not Path(r.path).exists()


def test_reap_bound_receipt_is_kept_when_cabal_cannot_be_asked(state, repo, prs, cabal):
    from ergon import work
    a, _ = merged(state, repo, prs, key="a", branch="feat/a")
    Receipts(state).bind("a", "T1")
    cabal(raises=work.Unsupported("this cabal has no running-tasks list"))
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == [
        "keep a: bound to task T1, and cabal can't say whether it is running: this cabal has no running-tasks list"]
    assert Path(a.path).is_dir()


def test_reap_unbound_receipt_needs_no_cabal(state, repo, prs):
    """The set has never been up, so cabal can't be asked; an unbound receipt is still reaped."""
    r, _ = merged(state, repo, prs)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines[0].startswith("remove t1: ") and not Path(r.path).exists()


def test_reap_git_failure_is_skipped(state, repo, prs, capsys):
    r, _ = merged(state, repo, prs)
    (Path(r.path) / ".git").write_text("gitdir: /no/such/admin/dir\n")
    assert main(["reap", "--set", SET, "--apply"]) == 3
    assert capsys.readouterr().out.startswith("skip t1: git status failed: ")
    assert Path(r.path).is_dir() and branch_exists(repo, "feat/t1")
    assert Receipts(state).by_key("t1").removing_at is None


def test_reap_pr_lookup_failure_is_skipped(state, repo, prs):
    r, _ = merged(state, repo, prs)
    prs(raises=worktrees.Unknown("gh pr list failed: no network"))
    code, lines = reap_lines(state, apply=True)
    assert code == 3 and lines == ["skip t1: gh pr list failed: no network"] and Path(r.path).is_dir()


def test_reap_open_pr_is_kept(state, repo, prs):
    r = make(state, repo)
    head = commit(r.path, "a.txt")
    git("push", "-q", "origin", "feat/t1", cwd=r.path)
    prs(PullRequest(8, "OPEN", head))
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and lines == ["keep t1: PR 8 for feat/t1 is open"] and Path(r.path).is_dir()
    prs(PullRequest(8, "CLOSED", head))
    assert reap_lines(state)[1] == ["keep t1: no merged PR for feat/t1 (PR 8 closed)"]
    prs()
    assert reap_lines(state)[1] == ["keep t1: no merged PR for feat/t1"]


def test_reap_locked_or_detached_is_kept(state, repo, prs):
    a, _ = merged(state, repo, prs, key="a", branch="feat/a")
    git("worktree", "lock", "--reason", "in use", a.path, cwd=repo)
    _, lines = reap_lines(state, apply=True)
    assert lines == ["keep a: locked (in use)"] and Path(a.path).is_dir()
    git("worktree", "unlock", a.path, cwd=repo)
    git("checkout", "-q", "--detach", cwd=a.path)
    assert reap_lines(state, apply=True)[1] == ["keep a: HEAD is detached, not on feat/a"]


def test_reap_never_touches_an_unreceipted_worktree(state, repo, prs):
    _, head = merged(state, repo, prs)
    theirs = repo.parent / "someone-elses"
    git("worktree", "add", "-q", "-b", "feat/t1-theirs", str(theirs), head, cwd=repo)
    code, lines = reap_lines(state, apply=True)
    assert code == 0 and len(lines) == 1 and lines[0].startswith("remove t1: ")
    assert theirs.is_dir() and branch_exists(repo, "feat/t1-theirs")


def test_reap_columns_are_added_to_an_older_receipt_db(state, repo):
    state.worktrees_db.parent.mkdir(parents=True, exist_ok=True)
    old = worktrees.SCHEMA.replace(",\n    removing_at  TEXT,\n    removed_at   TEXT,\n    removing_tip TEXT,\n    kept_tip     TEXT", "")
    assert "removing_at" not in old
    with sqlite3.connect(state.worktrees_db) as db:
        db.executescript(old)
        db.execute("INSERT INTO receipts (key, repo, path, branch, base_sha, created_at) "
                   "VALUES ('old', '/r', '/r-wt-old', 'feat/old', 'abc', '2026-01-01')")
    db.close()
    got = Receipts(state).by_key("old")
    assert got.key == "old" and got.removing_at is None and got.removed_at is None
    assert Receipts(state).mark_removing("old") and not Receipts(state).mark_removing("old")
