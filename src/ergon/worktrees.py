"""Worktree receipts and the carry rule (ergon issue 56; design section 4.5).

Every worktree ergon makes gets a receipt in ~/.ergon/<set>/worktrees.db: its repo, path, branch,
base commit, key and (once bound) task id. Only receipted worktrees are ever listed or checked, so a
worktree another session made in the same repo is never touched (architect patterns 38758957193cbe98
and 53cf52a0f5afec20).

`carry` asks whether a worktree's work is somewhere durable (pattern 609b1cacfac4797d, ported from
carry-check.sh). Carried means no uncommitted or new files, and either the server has the branch at
HEAD (git ls-remote), or every commit the server lacks has its patch in a PR head (git cherry, so a
rebase before push still counts). A squash merge deletes the branch and puts none of its commits on
main by sha, so "not on the server" proves nothing on its own; the PR head is what does. A check that
cannot run is UNKNOWN, never clean.

`reap` removes receipted worktrees whose work has landed (issue 56). Each live receipt gets a verdict
(pattern 78eb659ff5bc5e5e): remove, finish-remove, keep or skip. It is removed only when the PR for
its branch is MERGED, the worktree is clean, on its branch and not locked, and no running task holds
it. A tip that isn't the merged PR head is saved first (pattern 996a5b6102ba4638), to
wright/rescue/<key> on the server or a git bundle in the set's state dir, and kept if both fail. removing_at is written
before anything is deleted, so a run that dies partway is finished by the next one (finish-remove).
finish-remove deletes the directory itself only when git can no longer use it as a working tree
(its .git file gone, say). A tree locked since the claim, or one git can still use that has gained
uncommitted or new files, is kept and the claim taken back; so is a tree whose unforced remove git
refused because files were written after it was judged. A commit made after judging leaves the tree
clean, so the judged tip is recorded with the claim. The branch and the worktree's HEAD are compared
with it just before the remove, and the tree is kept if either moved; the branch is compared again
before it is deleted. While judging
(a dry run, or assess), a git command or PR lookup that fails is a skip and nothing is removed.
Under apply, a skip can also be a removal that started and didn't finish (the worktree removed but
the branch drop failed, say): removing_at stays set, and the next run finishes it. A removed receipt
is kept, with removed_at, as history.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import work
from .state import StateDir

log = logging.getLogger(__name__)

CARRIED, UNCARRIED, UNKNOWN = "carried", "uncarried", "unknown"
# Where carry fetches the server's branches and PR heads. ergon's own namespace, pruned on each
# fetch, so a branch deleted on the server is gone here too; the user's refs/remotes are untouched.
CARRY_REFS = "refs/ergon/carry"
NETWORK_TIMEOUT_S = 120
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    key          TEXT PRIMARY KEY,
    repo         TEXT NOT NULL,
    path         TEXT NOT NULL UNIQUE,
    branch       TEXT NOT NULL,
    base_sha     TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    task_id      TEXT,
    carried_at   TEXT,
    carry_state  TEXT,
    carry_detail TEXT,
    removing_at  TEXT,
    removed_at   TEXT,
    removing_tip TEXT,
    kept_tip     TEXT
);
"""
# Columns added after the first release of the table, added in place to an older worktrees.db.
LATER_COLUMNS = ("removing_at", "removed_at", "removing_tip", "kept_tip")


class WorktreeError(Exception):
    """A worktree command refused or failed; the message says why."""


class Unknown(Exception):
    """A check that could not run."""


@dataclass(frozen=True)
class Receipt:
    key: str
    repo: str
    path: str
    branch: str
    base_sha: str
    created_at: str
    task_id: str | None = None
    carried_at: str | None = None
    carry_state: str | None = None
    carry_detail: str | None = None
    removing_at: str | None = None
    removed_at: str | None = None
    removing_tip: str | None = None
    kept_tip: str | None = None

    def line(self) -> str:
        carry = f"{self.carry_state} at {self.carried_at}" if self.carry_state else "not checked"
        gone = (f"  removed at {self.removed_at}" if self.removed_at
                else f"  removal started at {self.removing_at}" if self.removing_at else "")
        return (f"{self.key}  task {self.task_id or '-'}  {self.branch}  {self.path}  "
                f"base {self.base_sha[:7]}  {carry}{gone}")


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str
    head_oid: str


@dataclass(frozen=True)
class Verdict:
    state: str
    detail: str

    def line(self, key: str) -> str:
        tag = {CARRIED: "ok", UNCARRIED: "UNCARRIED", UNKNOWN: "UNKNOWN"}[self.state]
        return f"{tag} {key}: {self.detail}"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _git(*args: str, cwd: Path | str, network: bool = False) -> subprocess.CompletedProcess:
    """Run git, logging the call and its result. Never raises on a git failure: callers decide."""
    log.debug("git -C %s %s", cwd, " ".join(args))
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0") if network else None
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False,
                           env=env, timeout=NETWORK_TIMEOUT_S if network else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.debug("git %s: %s", args[0], e)
        return subprocess.CompletedProcess(args, 255, "", str(e))
    log.debug("git %s: exit %d%s", args[0], r.returncode,
              f" ({r.stderr.strip().splitlines()[-1]})" if r.returncode and r.stderr.strip() else "")
    return r


def _err(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else f"exit {r.returncode}"


# The receipt store ---------------------------------------------------------------------------

class Receipts:
    def __init__(self, state: StateDir):
        self.path = state.worktrees_db

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        have = {row["name"] for row in db.execute("PRAGMA table_info(receipts)")}
        for col in LATER_COLUMNS:
            if col not in have:
                try:
                    db.execute(f"ALTER TABLE receipts ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):  # another process added it first
                        raise
        return db

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """One transaction (committed, or rolled back on error), and the connection closed after."""
        with closing(self._connect()) as db, db:
            yield db

    def _query(self, sql: str, params: tuple = ()) -> list[Receipt]:
        if not self.path.exists():
            return []
        with self._db() as db:
            return [Receipt(**dict(r)) for r in db.execute(sql, params)]

    def all(self) -> list[Receipt]:
        return self._query("SELECT * FROM receipts ORDER BY created_at, key")

    def by_key(self, key: str) -> Receipt | None:
        rows = self._query("SELECT * FROM receipts WHERE key = ?", (key,))
        return rows[0] if rows else None

    def by_task(self, task_id: str) -> list[Receipt]:
        return self._query("SELECT * FROM receipts WHERE task_id = ? ORDER BY created_at, key", (task_id,))

    def add(self, r: Receipt) -> None:
        """Insert, or refuse a key or path already in use. The unique constraints make this the
        guard, so two callers racing for one key can't both pass."""
        try:
            with self._db() as db:
                db.execute("INSERT INTO receipts (key, repo, path, branch, base_sha, created_at, task_id) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (r.key, r.repo, r.path, r.branch, r.base_sha, r.created_at, r.task_id))
        except sqlite3.IntegrityError as e:
            what = "key" if "key" in str(e) else "path"
            held = self.by_key(r.key) if what == "key" else next(
                (x for x in self.all() if x.path == r.path), None)
            raise WorktreeError(f"{what} {r.key if what == 'key' else r.path} is already in use"
                                + (f" (receipt {held.key}, {held.path})" if held else "")) from None
        log.debug("receipt %s written for %s", r.key, r.path)

    def remove(self, key: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM receipts WHERE key = ?", (key,))

    def bind(self, key: str, task_id: str) -> Receipt:
        """Bind a receipt to a task. The WHERE clause is the guard, so two binders racing with
        different tasks can't both pass: the second updates no row and is refused."""
        with self._db() as db:
            n = db.execute("UPDATE receipts SET task_id = ? WHERE key = ? AND (task_id IS NULL OR task_id = ?)",
                           (task_id, key, task_id)).rowcount
        r = self.by_key(key)
        if r is None:
            raise WorktreeError(f"no receipt with key {key}")
        if n == 0:
            raise WorktreeError(f"{key} is already bound to task {r.task_id}")
        log.debug("receipt %s bound to task %s", key, task_id)
        return r

    def mark_removing(self, key: str, tip: str | None = None) -> bool:
        """Claim a receipt for removal, with the tip that was judged. False if it is already claimed
        or removed (another reap)."""
        with self._db() as db:
            return db.execute("UPDATE receipts SET removing_at = ?, removing_tip = ? WHERE key = ? "
                              "AND removing_at IS NULL AND removed_at IS NULL", (_now(), tip, key)).rowcount == 1

    def unmark_removing(self, key: str) -> None:
        """Take a claim back when nothing was deleted."""
        with self._db() as db:
            db.execute("UPDATE receipts SET removing_at = NULL WHERE key = ? AND removed_at IS NULL", (key,))

    def mark_removed(self, key: str, kept_tip: str | None = None) -> None:
        """The worktree is gone. kept_tip is set when its branch moved after it was judged and was
        left in place, so carry doesn't count those commits as safe."""
        with self._db() as db:
            db.execute("UPDATE receipts SET removed_at = ?, kept_tip = ? WHERE key = ?", (_now(), kept_tip, key))

    def record_carry(self, key: str, v: Verdict) -> None:
        with self._db() as db:
            db.execute("UPDATE receipts SET carried_at = ?, carry_state = ?, carry_detail = ? WHERE key = ?",
                       (_now(), v.state, v.detail, key))


# Making a worktree ---------------------------------------------------------------------------

def worktree_path(repo: Path, key: str) -> Path:
    return repo.parent / f"{repo.name}-wt-{key}"


def new(state: StateDir, repo: Path, branch: str, key: str, base: str = "origin/main") -> Receipt:
    """Fetch, record the receipt, then make the worktree at <repo-parent>/<repo-name>-wt-<key>.
    The receipt goes first so a key or path in use is refused before anything is made; if the
    worktree can't be made, the receipt is taken back."""
    if not KEY_RE.fullmatch(key):
        raise WorktreeError(f"key {key!r}: use letters, digits, '.', '_' and '-', starting with a letter or digit")
    top = _git("rev-parse", "--show-toplevel", cwd=repo)
    if top.returncode:
        raise WorktreeError(f"{repo} is not a git repo: {_err(top)}")
    repo = Path(top.stdout.strip()).resolve()
    store = Receipts(state)
    held = store.by_key(key)
    if held:
        raise WorktreeError(f"key {key} is already in use (receipt for {held.path})")
    path = worktree_path(repo, key)
    if path.exists():
        raise WorktreeError(f"path {path} is already in use")
    f = _git("fetch", "-q", "origin", cwd=repo, network=True)
    if f.returncode:
        raise WorktreeError(f"git fetch origin in {repo} failed: {_err(f)}")
    sha = _git("rev-parse", "--verify", "-q", f"{base}^{{commit}}", cwd=repo)
    if sha.returncode:
        raise WorktreeError(f"base {base} is not a commit in {repo}")
    receipt = Receipt(key=key, repo=str(repo), path=str(path), branch=branch,
                      base_sha=sha.stdout.strip(), created_at=_now())
    store.add(receipt)
    add = _git("worktree", "add", "-q", "--no-track", "-b", branch, str(path), receipt.base_sha, cwd=repo)
    if add.returncode:
        store.remove(key)
        raise WorktreeError(f"git worktree add failed: {_err(add)}")
    log.info("worktree %s made at %s on %s from %s", key, path, branch, receipt.base_sha[:7])
    return receipt


# The carry rule ------------------------------------------------------------------------------

def pull_requests(repo: Path, branch: str) -> list[PullRequest]:
    """PRs whose head branch is `branch`, any state, from gh in the repo. The seam tests stub."""
    cmd = ["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "50",
           "--json", "number,state,headRefOid"]
    log.debug("%s (in %s)", " ".join(cmd), repo)
    try:
        r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, check=False, timeout=NETWORK_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unknown(f"gh pr list failed: {e}") from None
    if r.returncode:
        raise Unknown(f"gh pr list failed: {_err(r)}")
    try:
        return [PullRequest(int(p["number"]), str(p["state"]), str(p["headRefOid"])) for p in json.loads(r.stdout)]
    except (ValueError, KeyError, TypeError) as e:
        raise Unknown(f"gh pr list gave an unreadable answer: {e}") from None


PrLookup = Callable[[Path, str], list[PullRequest]]


def _holds(repo: str, branch: str, sha: str) -> bool | None:
    """Whether the local branch exists and contains sha; None when git can't say. A new branch that
    reuses the name doesn't contain it."""
    has = _git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=repo)
    if has.returncode:
        return False if has.returncode == 1 else None
    return {0: True, 1: False}.get(_git("merge-base", "--is-ancestor", sha, has.stdout.strip(), cwd=repo).returncode)


def check(r: Receipt, prs: PrLookup | None = None) -> Verdict:
    """The carry rule for one receipted worktree."""
    prs = prs or pull_requests  # looked up at call time, so a stubbed module attribute is seen
    if r.kept_tip:
        kept = _holds(r.repo, r.branch, r.kept_tip)
        if kept is None:
            return Verdict(UNKNOWN, f"can't tell whether {r.branch}, which ergon reap kept at {r.kept_tip[:7]}, "
                                    f"is still in {r.repo}")
        if kept:
            return Verdict(UNCARRIED, f"ergon reap removed the worktree but kept {r.branch} at {r.kept_tip[:7]}, "
                                      "which moved after it was judged; save its commits, then delete it")
    if r.removed_at:
        # reap removes only a worktree whose PR merged at its tip, or whose tip it saved first.
        return Verdict(CARRIED, f"removed by ergon reap at {r.removed_at}")
    wt = Path(r.path)
    if not wt.is_dir():
        return Verdict(UNKNOWN, f"worktree {wt} is missing")
    st = _git("status", "--porcelain=v1", "--untracked-files=all", cwd=wt)
    if st.returncode:
        return Verdict(UNKNOWN, f"git status failed: {_err(st)}")
    dirty = [ln[3:] for ln in st.stdout.splitlines() if ln.strip()]
    if dirty:
        return Verdict(UNCARRIED, f"{len(dirty)} uncommitted or new path(s): {' '.join(dirty[:3])}")
    h = _git("rev-parse", "--verify", "HEAD", cwd=wt)
    if h.returncode:
        return Verdict(UNKNOWN, f"git rev-parse HEAD failed: {_err(h)}")
    head = h.stdout.strip()
    sym = _git("symbolic-ref", "--short", "-q", "HEAD", cwd=wt)
    branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else r.branch

    ls = _git("ls-remote", "--heads", "origin", f"refs/heads/{branch}", cwd=wt, network=True)
    if ls.returncode:
        return Verdict(UNKNOWN, f"git ls-remote origin failed: {_err(ls)}")
    on_server = next((ln.split()[0] for ln in ls.stdout.splitlines()
                      if ln.split()[1:] == [f"refs/heads/{branch}"]), None)
    if on_server == head:
        return Verdict(CARRIED, f"server has {branch} at {head[:7]}")

    # Not on the server as-is. Which commits does the server lack by sha?
    f = _git("fetch", "-q", "--prune", "origin", f"+refs/heads/*:{CARRY_REFS}/heads/*",
             f"+refs/pull/*/head:{CARRY_REFS}/pull/*", cwd=wt, network=True)
    if f.returncode:
        return Verdict(UNKNOWN, f"git fetch of the server's branches and PR heads failed: {_err(f)}")
    rl = _git("rev-list", head, "--not", f"--glob={CARRY_REFS}/heads/*", cwd=wt)
    if rl.returncode:
        return Verdict(UNKNOWN, f"git rev-list failed: {_err(rl)}")
    local = set(rl.stdout.split())
    if not local:
        return Verdict(CARRIED, f"{branch} at {head[:7]} has no commit the server's branches lack")
    try:
        pulls = prs(Path(r.repo), branch)
    except Unknown as e:
        return Verdict(UNKNOWN, str(e))
    if not pulls:
        return Verdict(UNCARRIED, f"{branch} at {head[:7]} is not on the server and has no PR "
                                  f"({len(local)} commit(s) only here)")
    lacking, uncomparable = [], []
    for pr in pulls:
        ch = _git("cherry", pr.head_oid, head, cwd=wt)
        if ch.returncode:
            uncomparable.append(pr)
            continue
        missing = [ln[2:] for ln in ch.stdout.splitlines() if ln.startswith("+ ") and ln[2:] in local]
        if not missing:
            return Verdict(CARRIED, f"PR {pr.number} ({pr.state}) holds every local commit of {branch}")
        lacking.append(f"PR {pr.number} ({pr.state}) lacks {len(missing)}")
    if uncomparable:
        # Any PR head we couldn't compare might be the one that carries the work.
        return Verdict(UNKNOWN, "; ".join(f"PR {p.number} head {p.head_oid[:7]} is not in this clone; "
                                          "cannot compare" for p in uncomparable))
    return Verdict(UNCARRIED, f"{branch} has commits no PR holds: {'; '.join(lacking)}")


def carry(state: StateDir, receipts: list[Receipt], prs: PrLookup | None = None) -> tuple[int, list[str]]:
    """Check each receipt, record the result on it, and return carry-check.sh's exit code
    (0 all carried, 1 something uncarried, 3 unknown only) with one line per worktree."""
    store = Receipts(state)
    lines, states = [], set()
    for r in receipts:
        v = check(r, prs)
        store.record_carry(r.key, v)
        log.debug("carry %s: %s (%s)", r.key, v.state, v.detail)
        lines.append(v.line(r.key))
        states.add(v.state)
    return (1 if UNCARRIED in states else 3 if UNKNOWN in states else 0), lines


# The reaper ----------------------------------------------------------------------------------

REMOVE, FINISH, KEEP, SKIP = "remove", "finish-remove", "keep", "skip"
RESCUE_PREFIX = "wright/rescue"
Running = Callable[[StateDir], dict]


@dataclass(frozen=True)
class Reaping:
    """What reap does with one receipt, and why. `salvage` is set when the tip isn't the merged
    PR head, so its commits are saved before the worktree goes. `tip` is the commit that was judged,
    set on a remove: only that commit's branch may be deleted."""
    verdict: str
    reason: str
    salvage: bool = False
    tip: str = ""

    def line(self, key: str) -> str:
        return f"{self.verdict} {key}: {self.reason}"


def running_task_ids(state: StateDir, running: Running | None = None) -> tuple[set[str] | None, str]:
    """The ids of the set's running tasks (task_id, and root_task_id when cabal gives one), or
    (None, why) when cabal can't be asked. An older cabal with no running list counts as can't."""
    running = running or work.running  # looked up at call time, so a stubbed module attribute is seen
    try:
        body = running(state)
        ids = {str(t[k]) for t in body.get("tasks") or [] for k in ("task_id", "root_task_id") if t.get(k)}
    except work.Unknown as e:
        return None, str(e)
    except (AttributeError, TypeError) as e:
        return None, f"cabal's running-tasks list is unreadable: {e}"
    return ids, ""


def _worktree_entry(repo: Path, wt: Path) -> tuple[dict[str, str] | None, str]:
    """The `git worktree list --porcelain` entry for wt in repo, or None if repo doesn't list it.
    The second value is an error, set when git failed."""
    r = _git("worktree", "list", "--porcelain", cwd=repo)
    if r.returncode:
        return None, f"git worktree list failed: {_err(r)}"
    want = wt.resolve()
    for block in r.stdout.split("\n\n"):
        entry = {}
        for ln in block.splitlines():
            k, _, v = ln.partition(" ")
            entry[k] = v
        if entry.get("worktree") and Path(entry["worktree"]).resolve() == want:
            return entry, ""
    return None, ""


def assess(r: Receipt, prs: PrLookup, tasks: tuple[set[str] | None, str]) -> Reaping:
    """The verdict for one live receipt. Reads only; nothing is changed."""
    repo, wt = Path(r.repo), Path(r.path)
    if r.removing_at:
        return Reaping(FINISH, f"removal started at {r.removing_at} was not finished")
    if not repo.is_dir():
        return Reaping(SKIP, f"repo {repo} is missing")
    if not wt.is_dir():
        return Reaping(SKIP, f"worktree {wt} is missing, so its branch {r.branch} is left for a person")
    entry, err = _worktree_entry(repo, wt)
    if err:
        return Reaping(SKIP, err)
    if entry is None:
        return Reaping(SKIP, f"{wt} is not a worktree of {repo}")
    if "locked" in entry:
        return Reaping(KEEP, "locked" + (f" ({entry['locked']})" if entry["locked"] else ""))
    st = _git("status", "--porcelain=v1", "--untracked-files=all", cwd=wt)
    if st.returncode:
        return Reaping(SKIP, f"git status failed: {_err(st)}")
    dirty = [ln[3:] for ln in st.stdout.splitlines() if ln.strip()]
    if dirty:
        return Reaping(KEEP, f"{len(dirty)} uncommitted or new path(s): {' '.join(dirty[:3])}")
    sym = _git("symbolic-ref", "--short", "-q", "HEAD", cwd=wt)
    if sym.returncode == 1:
        return Reaping(KEEP, f"HEAD is detached, not on {r.branch}")
    if sym.returncode:
        return Reaping(SKIP, f"git symbolic-ref HEAD failed: {_err(sym)}")
    if sym.stdout.strip() != r.branch:
        return Reaping(KEEP, f"on {sym.stdout.strip()}, not the receipt's {r.branch}")
    h = _git("rev-parse", "--verify", "HEAD", cwd=wt)
    if h.returncode:
        return Reaping(SKIP, f"git rev-parse HEAD failed: {_err(h)}")
    tip = h.stdout.strip()
    if r.task_id:
        ids, why = tasks
        if ids is None:
            return Reaping(KEEP, f"bound to task {r.task_id}, and cabal can't say whether it is running: {why}")
        if r.task_id in ids:
            return Reaping(KEEP, f"task {r.task_id} is running")
    try:
        pulls = prs(repo, r.branch)
    except Unknown as e:
        return Reaping(SKIP, str(e))
    opened = [p for p in pulls if p.state == "OPEN"]
    if opened:
        return Reaping(KEEP, f"PR {opened[0].number} for {r.branch} is open")
    merged = [p for p in pulls if p.state == "MERGED"]
    if not merged:
        return Reaping(KEEP, f"no merged PR for {r.branch}" +
                       (f" (PR {', '.join(str(p.number) for p in pulls)} closed)" if pulls else ""))
    pr = next((p for p in merged if p.head_oid == tip), max(merged, key=lambda p: p.number))
    if pr.head_oid == tip:
        return Reaping(REMOVE, f"PR {pr.number} merged at {tip[:7]}, the worktree's tip, and it is clean", tip=tip)
    return Reaping(REMOVE, f"PR {pr.number} merged at {pr.head_oid[:7]} but the tip is {tip[:7]}; "
                           f"its commits are saved to {RESCUE_PREFIX}/{r.key} first", salvage=True, tip=tip)


def salvage(state: StateDir, r: Receipt) -> tuple[str | None, str]:
    """Save the branch's commits before its worktree goes: push the tip to wright/rescue/<key> on
    origin (never forced), or else write a git bundle under <state>/rescue. Returns (where, "") or
    (None, why both failed)."""
    repo = Path(r.repo)
    ref = f"refs/heads/{RESCUE_PREFIX}/{r.key}"
    p = _git("push", "-q", "origin", f"refs/heads/{r.branch}:{ref}", cwd=repo, network=True)
    if p.returncode == 0:
        return f"origin {RESCUE_PREFIX}/{r.key}", ""
    pushed = f"push to origin {RESCUE_PREFIX}/{r.key} failed: {_err(p)}"
    tip = _git("rev-parse", "--verify", f"refs/heads/{r.branch}", cwd=repo)
    if tip.returncode:
        return None, f"{pushed}; git rev-parse {r.branch} failed: {_err(tip)}"
    bundle = state.root / "rescue" / f"{r.key}-{tip.stdout.strip()[:12]}.bundle"
    try:
        bundle.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:
        return None, f"{pushed}; can't make {bundle.parent}: {e}"
    if bundle.is_file():
        return str(bundle), ""  # named by tip, so it already holds these commits
    b = _git("bundle", "create", "-q", str(bundle), f"refs/heads/{r.branch}", cwd=repo)
    if b.returncode:
        bundle.unlink(missing_ok=True)
        return None, f"{pushed}; git bundle failed: {_err(b)}"
    return str(bundle), ""


def _drop_branch(repo: Path, branch: str, tip: str | None) -> tuple[str, str | None]:
    """Delete the local branch with -D (a squash merge makes -d refuse), but only while it is at
    `tip`, the commit that was judged. Returns (error or '', the new tip when it has moved and was
    kept). tip is None only for a claim written before the tip was recorded."""
    has = _git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=repo)
    if has.returncode == 1:
        return "", None
    if has.returncode:
        return f"git rev-parse {branch} failed: {_err(has)}", None
    now = has.stdout.strip()
    if tip and now != tip:
        return "", now
    d = _git("branch", "-D", branch, cwd=repo)
    return (f"git branch -D {branch} failed: {_err(d)}" if d.returncode else ""), None


def _moved(r: Receipt, tip: str) -> tuple[str, str]:
    """(what moved since `tip` was judged or '', error). A commit leaves the tree clean, so git's own
    check wouldn't stop the remove. The worktree's HEAD is read as well as the branch: a commit made
    on a detached HEAD moves only HEAD, and its reflog goes with the worktree."""
    for name, ref, cwd in ((r.branch, f"refs/heads/{r.branch}", r.repo), ("the worktree's HEAD", "HEAD", r.path)):
        got = _git("rev-parse", "--verify", "-q", ref, cwd=cwd)
        if got.returncode:
            return "", f"git rev-parse {ref.removeprefix('refs/heads/')} failed: {_err(got)}"
        now = got.stdout.strip()
        if now != tip:
            return f"{name} moved from {tip[:7]} to {now[:7]} after it was judged", ""
    return "", ""


def _kept_branch(store: Receipts, r: Receipt, tip: str | None, now: str) -> Reaping:
    """The worktree is gone, but commits were added to its branch after it was judged."""
    store.mark_removed(r.key, kept_tip=now)
    return Reaping(KEEP, f"worktree removed, but {r.branch} moved from {(tip or '')[:7]} to {now[:7]} after it "
                         "was judged, so the branch is kept")


def _still_a_tree(wt: Path) -> tuple[bool | None, str]:
    """Whether git can still use wt as a working tree, checked on the tree itself rather than read
    from git's error message. False when wt/.git is missing (checked first, so git can't find a
    repo above wt instead), or git -C wt rev-parse --git-dir exits 128, git's fatal (a .git file
    whose gitdir is gone, say). None, with why, when git couldn't be run at all."""
    dotgit = wt / ".git"
    if not dotgit.exists():
        return False, f"{dotgit} is missing"
    rp = _git("rev-parse", "--git-dir", cwd=wt)
    if rp.returncode == 0:
        return True, ""
    if rp.returncode == 128:
        return False, f"git rev-parse in {wt} failed: {_err(rp)}"
    return None, f"git rev-parse in {wt} failed: {_err(rp)}"


def _changes(wt: Path) -> tuple[list[str], list[str], str]:
    """What git status shows in wt: (paths holding work, tracked paths deleted, error). A path holds
    work unless its only change is a deletion, whose contents are still in HEAD; so modified, added,
    renamed and untracked paths all count. The error is set, and both lists empty, when git failed."""
    st = _git("status", "--porcelain=v1", "--untracked-files=all", cwd=wt)
    if st.returncode:
        return [], [], f"git status failed: {_err(st)}"
    work, deleted = [], []
    for ln in st.stdout.splitlines():
        if ln.strip():
            (deleted if set(ln[:2]) <= {"D", " "} else work).append(ln[3:])
    return work, deleted, ""


def _held(work: list[str]) -> str:
    return f"{len(work)} uncommitted or new path(s) appeared after it was judged: {' '.join(work[:3])}"


def _finish(store: Receipts, r: Receipt) -> Reaping:
    """Finish a removal whose receipt has removing_at: the worktree, its git entry and its branch.
    Every check passed before removing_at was written, so most are not redone. Three are, because
    --force would override them: a tree locked since then, or one git can still use that now has
    uncommitted or new files or a new commit, is kept and the claim taken back. Tracked files that are only missing
    (a delete that stopped partway) don't keep it: their contents are in HEAD, which was checked."""
    repo, wt = Path(r.repo), Path(r.path)
    entry, err = _worktree_entry(repo, wt)
    if err:
        return Reaping(SKIP, f"{err}; the next run tries again")
    if entry is not None:
        if "locked" in entry:
            store.unmark_removing(r.key)
            return Reaping(KEEP, "locked" + (f" ({entry['locked']})" if entry["locked"] else "") +
                           "; removal not finished, and the claim is taken back")
        if wt.exists():
            valid, why = _still_a_tree(wt)
            if valid is None:
                return Reaping(SKIP, f"{why}; the next run tries again")
            if valid:
                work, _, err = _changes(wt)
                if err:
                    return Reaping(SKIP, f"{err}; the next run tries again")
                if work:
                    store.unmark_removing(r.key)
                    return Reaping(KEEP, f"{_held(work)}; removal not finished, and the claim is taken back")
                moved, err = _moved(r, r.removing_tip) if r.removing_tip else ("", "")
                if err:
                    return Reaping(SKIP, f"{err}; the next run tries again")
                if moved:
                    store.unmark_removing(r.key)
                    return Reaping(KEEP, f"{moved}; removal not finished, and the claim is taken back")
            rm = _git("worktree", "remove", "--force", str(wt), cwd=repo)
            if rm.returncode:
                # Delete the directory only when git can no longer use it as a working tree (its
                # .git file gone, say), which is why git can't remove it. The path is still listed
                # by git worktree list in the receipt's repo and was cleared for removal. Any other
                # failure leaves the tree, and the claim, for the next run.
                valid, why = _still_a_tree(wt)
                if valid is not False:
                    return Reaping(SKIP, f"git worktree remove --force failed: {_err(rm)}; "
                                         f"the next run tries again")
                log.debug("git worktree remove: %s; %s, so deleting %s", _err(rm), why, wt)
                try:
                    shutil.rmtree(wt)
                except OSError as e:
                    return Reaping(SKIP, f"can't delete {wt}: {e}")
        pr = _git("worktree", "prune", cwd=repo)
        if pr.returncode:
            return Reaping(SKIP, f"git worktree prune failed: {_err(pr)}")
        entry, err = _worktree_entry(repo, wt)
        if err or entry is not None:
            return Reaping(SKIP, err or f"{wt} is still a worktree of {repo} after removal")
    elif wt.exists():
        return Reaping(SKIP, f"{wt} is no longer a worktree of {repo} but still exists; remove it by hand")
    err, moved = _drop_branch(repo, r.branch, r.removing_tip)
    if moved:
        return _kept_branch(store, r, r.removing_tip, moved)
    if err:
        return Reaping(SKIP, f"worktree removed, but {err}; the next run tries again")
    store.mark_removed(r.key)
    return Reaping(FINISH, f"removal started at {r.removing_at} finished: worktree and branch {r.branch} removed")


def _apply(state: StateDir, store: Receipts, r: Receipt, v: Reaping) -> Reaping:
    if v.verdict == FINISH:
        return _finish(store, r)
    if v.verdict != REMOVE:
        return v
    reason = v.reason
    if v.salvage:
        where, why = salvage(state, r)
        if where is None:
            return Reaping(KEEP, f"{v.reason.split(';')[0]}, and saving its commits failed: {why}")
        reason = f"{v.reason.split(';')[0]}; its commits are saved to {where}"
    moved, err = _moved(r, v.tip)
    if err:
        return Reaping(SKIP, err)
    if moved:
        return Reaping(KEEP, moved)
    if not store.mark_removing(r.key, v.tip):
        return Reaping(SKIP, "another reap has started removing it")
    repo, wt = Path(r.repo), Path(r.path)
    rm = _git("worktree", "remove", str(wt), cwd=repo)  # unforced: git refuses a dirty or locked tree
    if rm.returncode:
        # Tell "git refused, nothing deleted" from "deleted partway" by the tree, not git's message.
        # Git checks the tree is clean before deleting, so files written after assess() make it
        # refuse; those files are work, and the claim is taken back so no later run forces them out.
        if (wt / ".git").exists():
            work, deleted, err = _changes(wt)
            if not err and work:
                store.unmark_removing(r.key)
                gone = f", and {len(deleted)} tracked path(s) are missing" if deleted else ""
                return Reaping(KEEP, f"{_held(work)}{gone}; git worktree remove refused ({_err(rm)}), "
                                     f"and the claim is taken back")
            if not err and not deleted:
                store.unmark_removing(r.key)  # nothing was deleted
                return Reaping(SKIP, f"git worktree remove failed: {_err(rm)}")
        return Reaping(SKIP, f"git worktree remove failed partway ({_err(rm)}); the next run finishes it")
    err, moved = _drop_branch(repo, r.branch, v.tip)
    if moved:
        return _kept_branch(store, r, v.tip, moved)
    if err:
        return Reaping(SKIP, f"worktree removed, but {err}; the next run finishes it")
    store.mark_removed(r.key)
    return Reaping(REMOVE, reason)


def reap(state: StateDir, apply: bool = False, prs: PrLookup | None = None,
         running: Running | None = None) -> tuple[int, list[str]]:
    """Judge every live receipt in the set and, with apply, act on the verdicts. Returns 0, or 3
    when any receipt was skipped (something couldn't be checked or done), and one line per receipt."""
    prs = prs or pull_requests
    store = Receipts(state)
    live = [r for r in store.all() if not r.removed_at]
    tasks: tuple[set[str] | None, str] = (set(), "")
    if any(r.task_id and not r.removing_at for r in live):
        tasks = running_task_ids(state, running)
    lines, skipped = [], False
    for r in live:
        v = assess(r, prs, tasks)
        if apply:
            v = _apply(state, store, r, v)
        log.debug("reap %s: %s (%s)", r.key, v.verdict, v.reason)
        lines.append(v.line(r.key))
        skipped = skipped or v.verdict == SKIP
    return (3 if skipped else 0), lines
