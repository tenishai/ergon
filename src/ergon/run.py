"""`ergon run <set> --brief <file>`: a set as a job (ergon issue 48).

Bring the set up as `ergon up` does, dispatch the brief's body to the brief's agent (an agent of the set) as one root
task with the brief's budget on it, and follow that task through cabal's push subscription
(`cbl dispatch --detach --notify command:ergon-run`, tenishai/cabal#527), not by polling the root
(a slow look every SAFETY_S seconds only covers a lost notice).
When the run ends: drain, stop every child by process group, run the done-check, exit.

What ends it (issue 92). A primus that was given the ledger environment (the seat, and a bundle that
declares the ledger server) ends the run with `finish`, which writes `runs/<id>.finish`: ergon ends the run
once that file exists and the primus has stopped (nothing of it running, on two looks a few seconds apart,
and ergon's last wake of it stopped, for at most two minutes). A root that settles `completed` is
one turn, not the run: it no longer ends it. A root that fails, is cancelled or rejected, ends over its
budget or stops `input-required`, and the operator's stop, still end it at once with their codes. A brief
whose agent was not given the ledger environment cannot call `finish`, so there the root settling ends the
run as before. With no finish, nothing of the run open (an open descendant of the root in cabal's task tree,
`GET /admin/tasks/<root>/tree`, that is submitted, working or scheduled), no wait declared and no settle
waiting for its wake, and the primus idle for ERGON_RUN_QUIET_S (default 1800), the run exits 75 ("the
primus went quiet"). A cabal or an agent that is alive but gives no usable answer for ERGON_RUN_UNANSWERED_S
(default 600) also ends it with 75, after telling the operator (issue 33, `Silence`).
The finish is final. The ledger refuses it while tasks are open unless
the primus forces it; tasks still open when it is taken get the 60 s drain and are then stopped; settles that reached ergon after the primus's last wake are listed in the report and the record
(`unreported_settles`).

Waiting is code, not model (issue 116, waits.py). The ledger's tasks notify the same command as the root,
so their settles land in runs/<id>.notices too, and no model runs. This loop is the watcher: it matches
them, the primus's declared wait (runs/<id>.waits, from `wait_for`), its pull requests (`gh api`) and the
clock, and wakes the primus with one task when the wait fires, or with no wait for a batch of settles. Its
knobs: ERGON_RUN_WATCH_S (30), ERGON_RUN_PR_POLL_S (120), ERGON_RUN_BATCH_S (300) and
ERGON_RUN_MAX_WAKES_PER_HOUR (12; past it the wakes stop and runs/<id>.escalation says why).

Questions (issue 116, part 2). The primus's `ask` appends to runs/<id>.asks; the waker's `Asks` delivers each one
through the set's [run] ask_command (then ask_fallback_command, then stderr), reminds at half the deadline, and wakes
the primus on an answer (`ergon answer`) or at the deadline. ERGON_RUN_ASK_DEADLINE_S and ERGON_RUN_ASK_RETRY_S
(60) are for tests. Questions still open when the run ends are withdrawn and listed in the report; a quiet exit (75) keeps them open for the resumed run. The deadline
reaches the ledger through runs/<id>.askconf, beside the finish file, not through a new variable.

The run is one cabal task tree (ergon issue 109, cabal 0.7.0; the full member list, cabal 0.7.1). The root carries the brief's budget as
`cabal_root_budget`; every task the primus's ledger creates, and ergon's nudge, names the root as its
`cabal_parent_task`, and cabal files each notice wake under the parent of the task it reports on. So
membership, spend and "is anything open" are cabal's answers for the root, and ergon keeps no list of the
run's tasks; a resume finds what is open from the tree alone. cabal's meter refuses model calls once the
tree's measured spend reaches the budget: the task ends failed with reason code 702, and once the tree's
spend is at the budget the run ends over budget (exit 11).

The exit code names the cause class, so a caller decides without parsing text:

    0   done: the root completed (for a primus, the primus finished) and the done-check from the run record passed
    75  a task of the run stopped with open questions (input-required), or any question in
        the set is still unanswered before dispatch (that refusal is set-wide): each is listed with its task id and who it is for;
        or the primus went quiet (no finish, nothing of the run open, the primus idle for ERGON_RUN_QUIET_S):
        nothing is drained or stopped, the open questions (the primus's own included) and the report are
        printed, and the record keeps no outcome, so `ergon run` with the same brief resumes it;
        or cabal or a child was alive but gave no usable answer for ERGON_RUN_UNANSWERED_S (issue 33): the
        operator is told, the set is stopped without a drain, and the record keeps no outcome either
    1   the root failed, or a child died, or the root could not be dispatched, or the set could not be brought
        up (a missing binary or login, no operator token for the primus's ledger tools, a dispatch that timed out; the reason says which), or cabal's open
        questions couldn't be read (before dispatch, or after a completed root; after a root
        that did not complete, the root's own code stands and the error is only logged; on a
        resume whose root was dispatched, the record is left without an outcome), or a child
        could not be stopped at the end (it is named in the reason; a run that would have exited 0
        exits 1, any other code is kept)
    10  the root was cancelled
    11  the root ended over its budget
    12  the root completed but the done-check failed (or could not run)
    13  refused: the run record's done check or repo differs from the brief's, the record has no
        done check, or the brief can't be read again to confirm it
    14  can't resume: an earlier run of this brief has no outcome, but cabal doesn't know its root
        task, or reading it failed (the error may be transient, so start again before `--fresh`);
        nothing was dispatched (`--fresh` starts anew and records that as an override)
        A resume whose root was dispatched (the record has a root task id), whose child died,
        whose bring-up raised (during startup, or while its root was followed), or whose open
        questions couldn't be read before the root was read, exits 1 and, like
        14 and 75, leaves the record without an outcome: the root is still in cabal, and closing
        the record would dispatch a second one. A resumed record with no root id is closed as failed.
    130 stopped by the operator: before the run ended (the root settled, or the finish; startup too), after a root that completed
        settled but before the done-check began (drain, report and child shutdown included; unless
        the record is refused: 13 comes first), or during the done-check (the check's process group
        is killed). After any other outcome settles, a stop leaves the root's own code. A child the
        final stop could not stop is named in the reason and the code stays 130

The primus: the brief's agent, if its bundle declares the ledger MCP server (`python -m
ergon.ledger_mcp`), is started with that server's environment: PRIMUS_PYTHON, ERGON_LEDGER_TOKEN (the
operator login, from the set's cabal home; never in argv, a log or the record), ERGON_RUN_ID,
ERGON_PRIMUS, ERGON_ROOT_TASK_FILE and ERGON_FINISH_FILE; ERGON_ROOT_TASK too on a resume.
The brief is kept beside the record as `runs/<id>.brief` (mode 600, written before the root is dispatched, kept
as it was on a resume unless missing) for the primus's `brief` tool, which finds it from ERGON_FINISH_FILE's directory. The
root's id is written to that file once known. `ergon up` sets none of these. No other agent gets them.

The done-check is fixed as text when the brief is written. It is copied into the run record
`<state>/runs/<id>.json` at the start, and "done" runs only that text, in a fresh checkout of
`done.repo`'s default branch after `git fetch`, never at a worker's branch. The report is
printed by ergon from cabal's own state; the agent's reply is never printed as the answer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import planrun, plans, waits, work
from .asks import write_askconf
from .cabal_client import CabalError
from .childenv import child_env
from .config import Brief, ConfigError, RunConfig, Set, load_brief
from .ledger_mcp import NOTIFY_COMMAND
from .state import StateDir
from .suite import uses_ledger
from .supervisor import ChildFailed, Supervisor

log = logging.getLogger(__name__)

EX_OK = 0
EX_FAILED = 1
EX_TEMPFAIL = 75  # sysexits EX_TEMPFAIL, as `ergon down` uses it
EX_CANCELLED = 10
EX_OVER_BUDGET = 11
EX_CHECK_FAILED = 12
EX_RECORD_REFUSED = 13
EX_CANNOT_RESUME = 14
EX_STOPPED = 130

NOTIFY_NAME = NOTIFY_COMMAND  # the [notify.commands] entry cabal runs when the root, or a task the ledger sent, settles
SAFETY_S = 300.0  # a slow look at the root even if no notice came (a lost notice must not hang a run)
CHECK_TIMEOUT_S = 1800.0
QUIET_S = 1800.0  # ERGON_RUN_QUIET_S: how long a primus with nothing open and nothing running may sit before the run exits 75
QUIET_LOOK_S = 30.0  # how often the quiet look runs at most (it needs the running list and the open tasks)
UNANSWERED_S = 600.0  # ERGON_RUN_UNANSWERED_S: how long cabal or a child may give no usable answer before the run exits 75
ROOT_RETRY_S = 2.0  # how soon a failed read of the root is tried again
ANSWER_LOOK_S = 30.0  # how often the run asks them
ANSWER_MISSES = 3  # and at least this many looks in a row must have failed, so one long pause isn't a silence
IDLE_GAP_S = 5.0  # a finish ends the run only when the primus is idle on two looks this far apart
WAKE_WAIT_S = 120.0  # at most this long, a finish waits for a wake ergon dispatched to stop (issue 116)
NUDGE_TEXT = ("ergon resumed this run. Call the brief tool first: it returns the run's brief and its done-check, which "
              "this wake does not carry. Then read your inbox with the inbox tool and carry on from where the run stands.")
#: Task states after which nothing more happens without the caller (cabal's `_TASK_STOP_STATES`).
STOP_STATES = frozenset({"completed", "failed", "canceled", "rejected", "input-required", "auth-required"})
#: cabal's CODE_BUDGET_EXHAUSTED: a task whose model calls the meter refused ends failed with it (cabal 0.7.0).
BUDGET_EXHAUSTED = 702


def runs_dir(state: StateDir) -> Path:
    return state.root / "runs"


def new_run_id(brief_sha: str, now: datetime | None = None) -> str:
    return f"{(now or datetime.now(UTC)).strftime('%Y%m%dT%H%M%SZ')}-{brief_sha[:8]}"


# --- the run record ---------------------------------------------------------------------

def write_record(path: Path, record: dict[str, Any]) -> None:
    """Atomic, mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(record, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def read_record(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def start_record(run_id: str, s: Set, brief_path: Path, brief: Brief) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "set": s.name,
        "brief": str(brief_path),
        "brief_sha256": brief.sha256,
        "agent": brief.agent,
        "budget": brief.budget,
        # Exactly as written in the brief: no strip, no re-quoting.
        "done": {"repo": str(brief.done_repo), "check": brief.done_check, "env": list(brief.done_env)},
        "root_task_id": None,
        "started_at": datetime.now(UTC).isoformat(),
        "outcome": None,
    }


def check_record(record: dict[str, Any], brief_path: Path) -> str | None:
    """Why the record's done-check may not run, or None. The brief is read again, so a check
    edited after the run started (in the file or in the record) is refused, never relaxed."""
    try:
        brief = load_brief(brief_path)
    except ConfigError as e:
        return f"the brief can't be read again to confirm the done-check: {e}"
    done = record.get("done")
    if not isinstance(done, dict) or not isinstance(done.get("check"), str):
        return "the run record has no done-check text"
    if done["check"] != brief.done_check:
        return "the done-check in the run record differs from the brief's"
    if done.get("repo") != str(brief.done_repo):
        return "done.repo in the run record differs from the brief's"
    if list(done.get("env") or []) != list(brief.done_env):
        return "done.env in the run record differs from the brief's"
    if record.get("brief_sha256") != brief.sha256:
        log.warning("the brief changed since the run started; its done-check did not")
    return None


def open_records(state: StateDir, brief_sha: str) -> list[tuple[Path, dict[str, Any]]]:
    """Run records for this brief (by sha256) that have no outcome, oldest first. The record is
    the externalized phase state: a start and a resume both begin by reading it. An unreadable
    record is skipped, never taken for an open one."""
    out = []
    for p in sorted(runs_dir(state).glob("*.json")):
        try:
            rec = read_record(p)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("brief_sha256") == brief_sha and rec.get("outcome") is None:
            out.append((p, rec))
    return out


# --- the notice cabal's subscription runs -----------------------------------------------

def append_notice(path: Path, task_id: str, state: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"task_id": task_id, "state": state, "at": time.time()}) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode())  # one write: concurrent notices can't interleave
    finally:
        os.close(fd)


class Notices:
    """Reads the notice file as it grows."""

    def __init__(self, path: Path):
        self.path, self.offset = path, 0

    def new(self) -> list[dict[str, Any]]:
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return []
        end = data.rfind(b"\n") + 1  # only whole lines
        self.offset += end
        out = []
        for line in data[:end].splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out


def normalise_state(raw: object) -> str:
    """`TASK_STATE_INPUT_REQUIRED` and `input_required` to `input-required`."""
    return str(raw).removeprefix("TASK_STATE_").lower().replace("_", "-")


# --- reading the root --------------------------------------------------------------------

@dataclass
class Root:
    state: str
    message: str
    reason_code: int | None = None  # cabal's `cabal_reason_code`, as GetTask shows it (`cabalReasonCode`)


def _reason_code(meta: Any) -> int | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("cabalReasonCode", meta.get("cabal_reason_code"))
    try:
        return int(raw) if raw is not None and not isinstance(raw, bool) else None
    except (TypeError, ValueError):
        return None


def parse_task(task: dict[str, Any]) -> Root:
    status = task.get("status") or {}
    parts = (status.get("message") or {}).get("parts") or []
    text = " ".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
    return Root(normalise_state(status.get("state", "")), text.strip(), _reason_code(task.get("metadata")))


def over_budget(message: str) -> bool:
    """The words of a spent budget, for a failed task that carries no reason code. cabal's in-process
    budget still words it `LLM unavailable: task 'X': need N tokens, only M remaining`
    (core/llm/budget.py:71) or `... a worker needs N tokens, only M left for the fan-out` (budget.py:139),
    with no "budget" in it; the meter's refusal says "token budget". The reason code (702) is read first."""
    low = message.lower()
    return "budget" in low or re.search(r"tokens, only \d+ (remaining|left)", low) is not None


def tree_over_budget(body: dict[str, Any]) -> str | None:
    """Why the run's tree has spent its budget, or None. The tree route gives the root's
    `root_budget` and the metered `spend` charged to it; the meter refuses a call once input plus
    output tokens reach the budget (plus a charge per unmeasured call, which ergon can't see, so this
    can lag the meter by those)."""
    budget = body.get("root_budget")
    spend = body.get("spend") or {}
    if isinstance(budget, bool) or not isinstance(budget, int) or not isinstance(spend, dict):
        return None
    try:
        spent = int(spend.get("input_tokens") or 0) + int(spend.get("output_tokens") or 0)
    except (TypeError, ValueError):
        return None
    if spent < budget:
        return None
    return f"the run's budget is spent: {spent} of {budget} input + output tokens, by cabal's meter"


def open_in_tree(body: dict[str, Any]) -> list[str]:
    """Ids of the root's open descendants that are submitted, working or scheduled. A task that asked
    a question (`input-required`) is in the tree's open list but does not hold the run open: it waits
    for a human, and the end of the run lists it."""
    return [str(r["task_id"]) for r in body.get("open") or []
            if isinstance(r, dict) and r.get("task_id") and r.get("state") != "input-required"]


def classify(root: Root) -> tuple[str, int, str]:
    """(outcome, exit code, reason) for a root that has stopped. `completed` is not yet `done`:
    the done-check decides that."""
    st = root.state
    if st == "completed":
        return "completed", EX_OK, ""
    if st == "input-required":
        return "input-required", EX_TEMPFAIL, "the root stopped with open questions (input-required)"
    if st in ("canceled", "cancelled"):
        return "cancelled", EX_CANCELLED, root.message or "the root task was cancelled"
    # The words are a fallback for a failure with no reason code only: a message is model-written (issue 129).
    if st == "failed" and (root.reason_code == BUDGET_EXHAUSTED or (root.reason_code is None and over_budget(root.message))):
        return "over-budget", EX_OVER_BUDGET, root.message or f"the run's budget is spent (cabal reason code {BUDGET_EXHAUSTED})"
    if st == "failed":
        return "failed", EX_FAILED, root.message or "the root task failed"
    return "failed", EX_FAILED, f"the root ended {st or 'in an unknown state'}: {root.message}".strip()


# --- the done-check ---------------------------------------------------------------------

@dataclass
class CheckResult:
    passed: bool
    detail: str  # why it didn't, or a tail of its output
    sha: str | None = None  # the commit checked (issue 129)
    exit_code: int | None = None
    output_sha256: str | None = None  # of the whole output, of which `detail` keeps a tail

    def record(self) -> dict[str, Any]:
        """What the run record keeps of the check, so a "done" names what was checked."""
        return {"passed": self.passed, "sha": self.sha, "exit_code": self.exit_code,
                "output_sha256": self.output_sha256}


def _git(repo: Path, *args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


def default_ref(repo: Path) -> str | None:
    r = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    for cand in ("origin/main", "origin/master"):
        if _git(repo, "rev-parse", "--verify", "--quiet", cand).returncode == 0:
            return cand
    return None


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.communicate(timeout=10)
    except (subprocess.SubprocessError, OSError):
        pass


class _Stopped(Exception):
    pass


def _wait(proc: subprocess.Popen, timeout_s: float, should_stop: Callable[[], bool] | None) -> str:
    """The output of `proc` once it ends. Raises TimeoutExpired, or _Stopped when `should_stop` says so."""
    if should_stop is None:
        return proc.communicate(timeout=timeout_s)[0]
    deadline = time.monotonic() + timeout_s
    while True:
        if should_stop():
            raise _Stopped
        left = deadline - time.monotonic()
        try:
            return proc.communicate(timeout=max(0.0, min(1.0, left)))[0]
        except subprocess.TimeoutExpired:  # nothing read so far is lost: communicate goes on where it was
            if left <= 1.0:
                raise


def run_done_check(repo: Path, check: str, pass_env: tuple[str, ...] = (),
                   timeout_s: float = CHECK_TIMEOUT_S, should_stop: Callable[[], bool] | None = None) -> CheckResult:
    """`check` (as `sh -c`) in a throwaway checkout of `repo`'s default branch after a fetch.
    A checkout of its own, so it can't see a worker's branch or uncommitted work. The check runs
    merged code, so it gets the base environment and the variables `pass_env` names, never the
    operator's whole environment (issue 123). `should_stop` is asked every second; the check is killed once it
    says so."""
    if not repo.is_dir():
        return CheckResult(False, f"done.repo {repo} is not a directory")
    try:
        fetched = _git(repo, "fetch", "origin")
        if fetched.returncode != 0:
            return CheckResult(False, f"git fetch failed: {fetched.stderr.strip()[-300:]}")
        ref = default_ref(repo)
        if ref is None:
            return CheckResult(False, "can't find the default branch (origin/HEAD, origin/main, origin/master)")
        tmp = Path(tempfile.mkdtemp(prefix="ergon-done-"))
    except (OSError, subprocess.SubprocessError) as e:
        return CheckResult(False, f"couldn't prepare the check: {e}")
    work_dir = tmp / "checkout"
    try:
        added = _git(repo, "worktree", "add", "--detach", str(work_dir), ref)
        if added.returncode != 0:
            return CheckResult(False, f"couldn't check out {ref}: {added.stderr.strip()[-300:]}")
        head = _git(work_dir, "rev-parse", "HEAD")
        sha = head.stdout.strip() if head.returncode == 0 else None
        extra = {k: os.environ[k] for k in pass_env if k in os.environ}
        if missing := [k for k in pass_env if k not in os.environ]:
            log.warning("done-check: done.env names %s, not set here", ", ".join(missing))
        env = child_env((), extra)
        log.debug("done-check at %s (%s) with variables %s", ref, sha, sorted(env))
        proc = subprocess.Popen(["sh", "-c", check], cwd=work_dir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
                                env=env)
        try:
            out = _wait(proc, timeout_s, should_stop)
        except _Stopped:
            _kill_group(proc)
            return CheckResult(False, "the check was stopped", sha)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return CheckResult(False, f"the check ran past {timeout_s:.0f}s and was killed", sha)
        except BaseException:  # a stop signal (or anything else) must not leave the check running
            _kill_group(proc)
            raise
        tail = "\n".join(out.splitlines()[-15:])
        digest = hashlib.sha256(out.encode("utf-8", "replace")).hexdigest()
        if proc.returncode == 0:
            return CheckResult(True, tail, sha, 0, digest)
        return CheckResult(False, f"the check exited {proc.returncode} at {ref}:\n{tail}", sha, proc.returncode, digest)
    finally:
        _git(repo, "worktree", "remove", "--force", str(work_dir))
        shutil.rmtree(tmp, ignore_errors=True)


# --- the report, from cabal's state ------------------------------------------------------

def build_report(cbl: Callable[..., str]) -> list[str]:
    """What cabal's own records say, one line each. Each part that can't be read says so."""
    lines: list[str] = []

    def read(part: str, *args: str) -> dict[str, Any] | None:
        try:
            body = json.loads(cbl(*args))
            return body if isinstance(body, dict) else None
        except (ChildFailed, ValueError, subprocess.SubprocessError, OSError) as e:
            lines.append(f"  {part}: unknown ({e})")
            return None

    reviews = read("reviews", "review", "list", "--json")
    if reviews is not None:
        runs = [r for r in reviews.get("runs", []) if isinstance(r, dict)]
        by_state: dict[str, list[str]] = {}
        for r in runs:
            by_state.setdefault(str(r.get("state")), []).append(f"{r.get('repo')}#{r.get('pr')}")
        lines.append(f"  reviews, all of cabal's history (not only this run's; the rows carry no run tag): {len(runs)} run(s)")
        for st in sorted(by_state):
            lines.append(f"    {st}: {', '.join(by_state[st])}")
    running = read("running", "tasks", "--json")
    if running is not None:
        lines.append(f"  waiting, cabal-wide: {len(running.get('tasks', []))} task(s) still running")
    sched = read("scheduled", "tasks", "--scheduled", "--json")
    if sched is not None:
        lines.append(f"  waiting, cabal-wide: {len(sched.get('tasks', []))} task(s) scheduled for later")
    return ["ergon: report, from cabal's state:", *lines]


# --- open questions ----------------------------------------------------------------------

def describe_question(row: dict[str, Any]) -> str:
    """One open question, as cabal records it: the task id, the agent that asked (`target_agent`)
    and who the question is for (`caller_agent`, the task's dispatcher: the operator, or the agent
    that dispatched it), then what cabal kept of the question."""
    snippet = " ".join(str(row.get("result_snippet") or "").split())[:200]
    return (f"  {row.get('task_id')}: asked by {row.get('target_agent')}, for {row.get('caller_agent')}"
            + (f": {snippet}" if snippet else ""))


def question_lines(rows: list[dict[str, Any]], set_name: str) -> list[str]:
    if not rows:
        return []
    return [f"ergon: {len(rows)} open question(s) in {set_name}:",
            *(describe_question(r) for r in rows),
            *answer_instructions(set_name)]


def answer_instructions(set_name: str) -> list[str]:
    """How to answer, for a set that is stopped (the run has stopped every child, cabal included).

    `cbl task --answer` is an HTTP call to the running cabal (cabal 0.6.1 cli/main.py:464-467,
    cli/client.py:609-622), and cabal's answer only moves the task to `scheduled`
    (core/routes/a2a_v1.py:819-830). cabal's own scheduler then starts it, at its next tick
    (core/scheduler.py:233-243, every 15 s) or at once when cabal starts (scheduler.py:328-346),
    against its target agent. With the agent down the start fails the task (scheduler.py:376-378),
    so cabal alone is not enough: the whole set must be up while the task runs, and the task must
    have ended before the set goes down. There is no one-command route yet; see docs/reference.md."""
    return [
        f"ergon: {set_name} is stopped, and cabal takes an answer only while it is up with the agents. To answer:",
        "ergon:   1. `ergon up <set file>` (it stays in the foreground; use a second terminal)",
        f"ergon:   2. for each question: `ergon cbl --set {set_name} task <task id> --answer \"<text>\"`",
        f"ergon:   3. wait for each answered task to end: `ergon cbl --set {set_name} task <task id> --wait` (exit 1 means it ended some other way than completed)",
        f"ergon:   4. `ergon down --set {set_name}`, then `ergon run` again; it refuses only while a question is open",
    ]


def default_questions(state: StateDir) -> list[dict[str, Any]]:
    """Every open question in the set's cabal (set-wide; `in_run` narrows it to one run)."""
    return work.input_required(state)


def tree_members(body: dict[str, Any]) -> set[str]:
    """Ids of every task under the root, in any state: the tree's `descendants` (`?all=true`, cabal
    0.7.1) and its `open` list. No task metadata is read: cabal keeps no `ergon_run` label for a task
    that failed or was cut off by a restart."""
    return {str(r["task_id"]) for r in [*(body.get("descendants") or []), *(body.get("open") or [])]
            if isinstance(r, dict) and r.get("task_id")}


def in_run(tree: Callable[[StateDir, str], dict[str, Any]], state: StateDir, rows: list[dict[str, Any]],
           root_id: str) -> list[dict[str, Any]]:
    """The rows whose task belongs to this run: the root itself, or a task under it in cabal's tree
    (cabal 0.7.1, issue 533). If the tree can't be read every row is kept: it may be the run's, and a
    question is never dropped on a guess."""
    try:
        mine = tree_members(tree(state, root_id))
    except work.Unknown as e:
        log.warning("couldn't read the run's task tree to tell whose questions are open (%s); counting them all as the run's", e)
        return list(rows)
    return [r for r in rows if str(r.get("task_id")) == root_id or str(r.get("task_id")) in mine]


# --- what the finish rule reads from cabal -------------------------------------------------

def default_busy(state: StateDir, agent: str) -> bool:
    """Is a task running on `agent` now? cabal's running list (`/admin/tasks/running`: no cap, and
    the list cabal consults itself before it delivers a notice), not the capped conversation list,
    and a scheduled task is not in it."""
    return any(t.get("target_agent") == agent for t in work.running(state).get("tasks", []) if isinstance(t, dict))


def default_wake_open(cbl: Callable[..., str], primus: str, wake_id: str | None) -> bool:
    """Is the last wake ergon dispatched to the primus still open (not yet stopped)? False when ergon
    sent none. Since issue 116 cabal queues no settle notice for the primus (the ledger's tasks notify
    `command:ergon-run`), so the only primus turn the run can still owe is a wake of ergon's own: one
    dispatched just before the finish was written must have stopped before the run ends. Raises
    work.Unknown when cabal can't say; the caller bounds that wait."""
    if not wake_id:
        return False
    try:
        task = parse_task(json.loads(cbl("task", wake_id, "--raw", "--target", primus)))
    except (ChildFailed, ValueError, subprocess.SubprocessError, OSError, AttributeError) as e:
        raise work.Unknown(f"couldn't read wake {wake_id}: {getattr(e, 'why', e)}") from e
    return task.state not in STOP_STATES


class Silence:
    """Who has stopped answering, and since when (issue 33). A dead child ends the set at once; one that is
    alive and answers nothing did not, and the run retried its reads for ever. One answer clears its count."""

    def __init__(self, limit_s: float):
        self.limit_s = limit_s
        self.missed: dict[str, tuple[float, int, str]] = {}  # name -> (first miss, misses in a row, the last one's reason)

    def heard(self, name: str) -> None:
        if self.missed.pop(name, None):
            log.info("%s answers again", name)

    def miss(self, name: str, why: str) -> None:
        since, count, _ = self.missed.get(name, (time.monotonic(), 0, ""))
        self.missed[name] = (since, count + 1, why)
        log.warning("%s gave no usable answer (%d in a row, for %.0fs): %s", name, count + 1, time.monotonic() - since, why)

    def over(self) -> str | None:
        """What to tell the operator once someone has been silent for `limit_s`, else None."""
        for name, (since, count, why) in self.missed.items():
            quiet = time.monotonic() - since
            if quiet >= self.limit_s and count >= ANSWER_MISSES:
                return f"{name} is running but gave no usable answer for {quiet:.0f}s ({why})"
        return None


@dataclass
class FinishWatch:
    """The timing and the cabal reads of the finish and quiet rules, as one seam for tests."""

    quiet_s: float = QUIET_S
    idle_gap_s: float = IDLE_GAP_S
    wake_wait_s: float = WAKE_WAIT_S
    quiet_look_s: float = QUIET_LOOK_S
    unanswered_s: float = UNANSWERED_S
    answer_look_s: float = ANSWER_LOOK_S
    busy: Callable[[StateDir, str], bool] = default_busy
    tree: Callable[[StateDir, str], dict[str, Any]] = work.tree  # the root's tree: open descendants, budget, spend
    wake_open: Callable[[Callable[..., str], str, str | None], bool] = default_wake_open
    # The primus's waits and wakes (issue 116, waits.py).
    watch_s: float = waits.WATCH_S
    pr_poll_s: float = waits.PR_POLL_S
    batch_s: float = waits.BATCH_S
    max_wakes_per_hour: int = waits.MAX_WAKES_PER_HOUR
    ask_deadline_s: float | None = None  # ERGON_RUN_ASK_DEADLINE_S; unset, [run] ask_deadline_h decides
    ask_retry_s: float = waits.ASK_RETRY_S
    ask_run: Callable[[list[str], float], int | None] = waits.run_command  # runs ask_command: a seam for tests
    pr_state: Callable[[str], dict[str, Any]] = waits.gh_pr_state
    reviews: Callable[[StateDir], list[dict[str, Any]]] = work.reviews  # cabal's review runs (issue 28)
    now: Callable[[], float] = time.time  # wall clock: a wait's `until` is a wall time

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> FinishWatch:
        """The knobs from ERGON_RUN_QUIET_S, ERGON_RUN_UNANSWERED_S, ERGON_RUN_WATCH_S, ERGON_RUN_PR_POLL_S, ERGON_RUN_BATCH_S and
        ERGON_RUN_MAX_WAKES_PER_HOUR, ERGON_RUN_ASK_DEADLINE_S and ERGON_RUN_ASK_RETRY_S; each unset one keeps its default."""
        return cls(quiet_s=quiet_s_from_env(env),
                   unanswered_s=seconds_from_env("ERGON_RUN_UNANSWERED_S", UNANSWERED_S, env),
                   watch_s=seconds_from_env("ERGON_RUN_WATCH_S", waits.WATCH_S, env),
                   pr_poll_s=seconds_from_env("ERGON_RUN_PR_POLL_S", waits.PR_POLL_S, env),
                   batch_s=seconds_from_env("ERGON_RUN_BATCH_S", waits.BATCH_S, env),
                   max_wakes_per_hour=count_from_env("ERGON_RUN_MAX_WAKES_PER_HOUR", waits.MAX_WAKES_PER_HOUR, env),
                   ask_deadline_s=seconds_from_env("ERGON_RUN_ASK_DEADLINE_S", None, env),
                   ask_retry_s=seconds_from_env("ERGON_RUN_ASK_RETRY_S", waits.ASK_RETRY_S, env))


def seconds_from_env(name: str, default: float | None, env: dict[str, str] | None = None) -> float | None:
    raw = (os.environ if env is None else env).get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a number of seconds") from None
    if not value > 0 or value == float("inf"):
        raise ConfigError(f"{name}={raw!r} must be a positive number of seconds")
    return value


def count_from_env(name: str, default: int, env: dict[str, str] | None = None) -> int:
    raw = (os.environ if env is None else env).get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a whole number") from None
    if value <= 0:
        raise ConfigError(f"{name}={raw!r} must be a positive whole number")
    return value


def quiet_s_from_env(env: dict[str, str] | None = None) -> float:
    return seconds_from_env("ERGON_RUN_QUIET_S", QUIET_S, env)


# --- the run ----------------------------------------------------------------------------

def default_drain(state: StateDir) -> None:
    """cabal's drain (`POST /admin/drain`), through work.py, so nothing new starts while the last
    tasks finish. Best effort: the children are stopped right after either way."""
    try:
        body = work.start_drain(state, 60.0)
        work.wait_idle(state, 60.0, body)
    except work.Unknown as e:
        log.warning("couldn't drain cabal (%s); stopping anyway", e)


class RunStopped(BaseException):
    """The operator's stop signal, raised in `execute` while the done-check runs."""


@dataclass
class Result:
    outcome: str = "failed"
    code: int = EX_FAILED
    reason: str = "the set did not stay up: a child exited"
    root: Root | None = None
    report: list[str] = field(default_factory=list)
    entered: bool = False  # `after_up` ran: the set came up
    followed: bool = False  # `follow_root` came back with an outcome of its own (it did not raise ChildFailed)
    questions: list[str] = field(default_factory=list)
    keep_open: bool = False  # a refused resume (open questions), or a resume whose root was dispatched that lost a child, raised in bring-up, or could not read the open questions: its record keeps no outcome, so a later start can resume
    left: list[str] = field(default_factory=list)  # children the final stop could not stop
    finish: str | None = None  # the summary the primus's `finish` wrote, when the run ended on it
    plan_state: str | None = None  # where the run's plan stood at the end, for `ergon run --plan`


def root_file_for(record_path: Path) -> Path:
    """Where the run publishes its root task id for the primus's ledger server: next to the record."""
    return record_path.with_suffix(".root")


def write_root_file(path: Path, root_id: str) -> None:
    """Atomic, mode 600 (the id is not secret, but the dir's files all are)."""
    tmp = path.with_suffix(".root.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(root_id + "\n")
    os.replace(tmp, path)


def finish_file_for(record_path: Path) -> Path:
    """Where the primus's `finish` writes the run's end: next to the record (runs/<id>.finish)."""
    return record_path.with_suffix(".finish")


def asks_file_for(record_path: Path) -> Path:
    """runs/<id>.asks: the primus's questions (asks.py)."""
    return record_path.with_suffix(".asks")


def waits_file_for(record_path: Path) -> Path:
    """Where the primus's `wait_for` writes its active wait (runs/<id>.waits); the ledger finds it from
    ERGON_FINISH_FILE's directory and the run id, as it finds the brief."""
    return record_path.with_suffix(".waits")


def brief_file_for(record_path: Path) -> Path:
    """Where the run keeps its brief for the primus's `brief` tool: next to the record (runs/<id>.brief).
    The tool finds it from ERGON_FINISH_FILE's directory and the run id, so it needs no variable of its own."""
    return record_path.with_suffix(".brief")


def write_brief_file(path: Path, text: str, *, keep: bool = False) -> None:
    """The brief as dispatched, whole (TOML header and body), atomic, mode 600 (fchmod, so a `.tmp` left by a
    crash keeps no older mode). With `keep`, an existing file stays: a resume must show the brief the root
    was dispatched with, not a file edited since."""
    if keep and path.is_file():
        return
    tmp = path.with_suffix(".brief.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:  # wrapped first, so a failing fchmod closes it (issue 101)
        os.fchmod(f.fileno(), 0o600)
        f.write(text)
    os.replace(tmp, path)


def read_finish(path: Path) -> str | None:
    """The finish summary, or None if the file is not there. An empty file still counts as written."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as e:
        log.warning("couldn't read the finish file %s (%s)", path, e)
        return None


@dataclass(frozen=True)
class Seat:
    """What `ergon run` knows about the primus before the root is dispatched."""

    agent: str  # the brief's agent: the one the root is dispatched to
    run_id: str
    root_file: Path
    root_id: str | None = None  # known only on a resume
    finish_file: Path | None = None  # where `finish` writes the end of the run


class RunSuiteMixin:
    """Adds the notice command to the identity.toml `ergon up` writes, so cabal can tell ergon
    when the root settles, and gives the primus its ledger environment (`seat_env`). The rest of
    the suite is the one `ergon up` builds."""

    notice_file: Path
    seat: Seat | None = None

    def seat_env(self, agent) -> dict[str, str]:
        """The environment of `python -m ergon.ledger_mcp` (ledger_mcp's own docstring lists it), for
        the one agent that is the primus: the brief's agent, and only if its bundle declares the ledger
        server (a worker's Bash tool could read the token). The token is the operator login `cbl
        login` saved (cabal's admin task list needs operator scope, and `mint-service` refuses to
        mint one); it goes into the child's environment only, never argv, a log or the record.

        ERGON_ROOT_TASK is not known at bring-up (cabal chooses the root's id at dispatch, and a
        message that carries a task id continues a task rather than naming a new one), so it is set
        only on a resume. `ERGON_ROOT_TASK_FILE` names the file `follow_root` writes the id to."""
        seat = self.seat
        if seat is None or agent.name != seat.agent or not uses_ledger(agent):
            return {}
        token_file = self.state.cabal_home / "token"  # type: ignore[attr-defined]
        token = token_file.read_text().strip() if token_file.exists() else ""
        if not token:
            raise ConfigError(f"the primus {agent.name} needs the operator token for its ledger tools, "
                              f"but {token_file} has none")
        env = {
            "PRIMUS_PYTHON": sys.executable,
            "ERGON_LEDGER_TOKEN": token,
            "ERGON_RUN_ID": seat.run_id,
            "ERGON_PRIMUS": agent.name,
            "ERGON_ROOT_TASK_FILE": str(seat.root_file),
        }
        if seat.finish_file is not None:
            env["ERGON_FINISH_FILE"] = str(seat.finish_file)
        if seat.root_id:
            env["ERGON_ROOT_TASK"] = seat.root_id
        log.info("%s gets the ledger server's environment (%s)", agent.name, ", ".join(sorted(env)))
        return env

    def write_identity(self) -> Path:
        path = super().write_identity()  # type: ignore[misc]
        argv = [sys.executable, "-m", "ergon.run", "notice", str(self.notice_file), "{task_id}", "{state}"]
        with path.open("a") as f:
            f.write(f'\n[notify.commands]\n{json.dumps(NOTIFY_NAME)} = {json.dumps(argv)}\n')
        return path


def make_suite_class(base: type) -> type:
    class RunSuite(RunSuiteMixin, base):  # type: ignore[misc, valid-type]
        def __init__(self, s, state, sup, notice_file: Path, *a, **kw):
            super().__init__(s, state, sup, *a, **kw)
            self.notice_file = notice_file

    return RunSuite


def make_waker(suite, state: StateDir, brief: Brief, record: dict[str, Any], record_path: Path, root_id: str,
               notices: Notices, watch: FinishWatch, set_name: str = "", ask: RunConfig | None = None) -> waits.Waker:
    """The run loop's waker for a primus with the ledger (issue 116, waits.py): it reads the primus's
    wait, the run's settles and GitHub, and wakes the primus with one task under the root. A resume
    restores its earlier wakes and moves the notice reader past the settles they reported."""

    def details(ids: list[str]) -> dict[str, dict[str, Any]]:
        agents = {}
        try:
            body = watch.tree(state, root_id)
            agents = {str(r["task_id"]): str(r.get("agent") or "") for r in
                      [*(body.get("descendants") or []), *(body.get("open") or [])] if isinstance(r, dict) and r.get("task_id")}
        except work.Unknown as e:
            log.warning("wake: couldn't read the run's tree for the settled tasks' agents (%s)", e)
        out: dict[str, dict[str, Any]] = {}
        for tid in ids:
            agent = agents.get(tid) or ""
            reply = ""
            if agent:
                try:
                    reply = parse_task(json.loads(suite.cbl("task", tid, "--raw", "--target", agent))).message
                except (ChildFailed, ValueError, subprocess.SubprocessError, OSError, AttributeError) as e:
                    reply = f"(reply unreadable: {getattr(e, 'why', e)})"
            out[tid] = {"agent": agent, "reply": reply}
        return out

    def open_tasks() -> list[dict[str, Any]]:
        """The run's tasks still open, from cabal's tree, less the primus's own (its wakes and its turn
        now; issue 129 item 5). cabal 0.7.1 returns no brief for a task in flight, so none is listed."""
        body = watch.tree(state, root_id)
        return [{"task_id": str(r["task_id"]), "agent": str(r.get("agent") or ""), "state": str(r.get("state") or "")}
                for r in body.get("open") or []
                if isinstance(r, dict) and r.get("task_id") and r.get("agent") != brief.agent]

    def wake_states() -> dict[str, str]:
        """The primus's tasks under the root and their states: how each wake ended (issue 39). cabal writes
        a task's row before it answers the dispatch, so a wake whose send timed out shows here too (issue
        121). Raises work.Unknown."""
        body = watch.tree(state, root_id)
        return {str(r["task_id"]): str(r.get("state") or "")
                for r in [*(body.get("open") or []), *(body.get("descendants") or [])]
                if isinstance(r, dict) and r.get("task_id") and r.get("agent") == brief.agent}

    def dispatch(text: str) -> str:
        out = suite.cbl("dispatch", "--detach", "--raw", "--metadata",
                        json.dumps({"ergon_run": record["run_id"], "ergon_kind": "wake", "cabal_parent_task": root_id}),
                        "--", brief.agent, text)
        return str(json.loads(out)["id"])

    waker = waits.Waker(
        wait_path=waits_file_for(record_path), wakes_path=record_path.with_suffix(".wakes"),
        escalation_path=record_path.with_suffix(".escalation"), now=watch.now,
        busy=lambda: watch.busy(state, brief.agent), dispatch=dispatch, details=details, open_tasks=open_tasks,
        wake_ids=lambda: set(wake_states()), wake_states=wake_states,
        pr_state=watch.pr_state, reviews=lambda: watch.reviews(state), offset=lambda: notices.offset,
        say=lambda line: print(line, flush=True),
        watch_s=watch.watch_s, pr_poll_s=watch.pr_poll_s, batch_s=watch.batch_s,
        max_wakes_per_hour=watch.max_wakes_per_hour)
    waker.asks = make_asks(record, record_path, watch, set_name, ask)
    notices.offset = max(notices.offset, waker.load())
    return waker


def make_asks(record: dict[str, Any], record_path: Path, watch: FinishWatch, set_name: str,
              ask: RunConfig | None) -> waits.Asks:
    ask = ask or RunConfig()
    return waits.Asks(
        asks_path=asks_file_for(record_path), answers_path=record_path.with_suffix(".answers"),
        escalation_path=record_path.with_suffix(".escalation"), run_id=record["run_id"], set_name=set_name,
        now=watch.now, command=ask.ask_command, fallback=ask.ask_fallback_command, retry_s=watch.ask_retry_s,
        run=watch.ask_run, max_open=ask.ask_max_open)


def open_ask_lines(waker: waits.Waker | None, set_name: str) -> list[str]:
    """A run that will resume: its questions stay open, and the report says how to answer them."""
    if waker is None or waker.asks is None:
        return []
    try:
        still = waker.asks.open()
    except OSError as e:
        log.error("couldn't read the open questions (%s)", e)
        return []
    return [f"ergon: question {q.id} for {q.for_whom} is still open: {' '.join(q.text.split())[:300]} "
            f"(answer: ergon answer --set {set_name} {q.id} \"<text>\"; the resumed run takes it)" for q in still]


def withdraw_asks(waker: waits.Waker | None) -> list[str]:
    """The loop is over: withdraw every question still open, and say which in report lines."""
    if waker is None or waker.asks is None:
        return []
    try:
        gone = waker.asks.withdraw(waker.now())
    except OSError as e:
        log.error("couldn't withdraw the open questions (%s)", e)
        return []
    return [f"ergon: question {q.id} for {q.for_whom} was withdrawn unanswered: {' '.join(q.text.split())[:300]}"
            for q in gone]


def follow_root(suite, sup: Supervisor, should_stop: Callable[[], bool], brief: Brief, record: dict[str, Any],
                record_path: Path, notices: Notices, state: StateDir, drain: Callable[[StateDir], None],
                safety_s: float, result: Result, questions: Callable[[StateDir], list[dict[str, Any]]],
                set_name: str, resume_id: str | None = None, resuming: bool = False,
                finish_file: Path | None = None, watch: FinishWatch | None = None,
                ask: RunConfig | None = None, plan: planrun.PlanRun | None = None) -> int:
    """Follow the root to the run's end. With `finish_file` (the primus got the ledger environment)
    the end is the primus's `finish`, not the root settling: see `settled` below."""
    watch = watch or FinishWatch()
    waker: waits.Waker | None = None
    # An interrupt is a terminal outcome and a resume must answer every open one: a set whose
    # cabal home still holds an unanswered question takes no new work.
    try:
        earlier = questions(state)
    except work.Unknown as e:
        result.outcome, result.code = "failed", EX_FAILED
        result.reason = f"couldn't read cabal's open questions, so no new work was dispatched: {e}"
        result.keep_open = resume_id is not None  # the root may be live: closing would dispatch a second one
        return result.code
    if earlier:
        result.outcome, result.code = "input-required", EX_TEMPFAIL
        result.reason = (f"{len(earlier)} question(s) in the set are unanswered (the refusal to dispatch is set-wide, "
                         "whoever asked); nothing was dispatched")
        result.questions = question_lines(earlier, set_name)
        result.keep_open = resuming  # any resumed record, with or without a root id
        return result.code
    if finish_file is not None:
        # How long a question stays open, where the ledger reads it (beside the finish file, like the brief).
        deadline_s = watch.ask_deadline_s or (ask or RunConfig()).ask_deadline_h * 3600
        max_open = (ask or RunConfig()).ask_max_open
        write_askconf(record_path.with_suffix(".askconf"), deadline_s, max_open)
        log.debug("a question stays open %.0fs; at most %d open at once", deadline_s, max_open)
    if resume_id is not None:
        # Reattach: no second dispatch. cabal's own state for the root decides what happens next.
        try:
            parse_task(json.loads(suite.cbl("task", resume_id, "--raw", "--target", brief.agent)))
        except (ChildFailed, ValueError, subprocess.SubprocessError, OSError) as e:
            result.outcome, result.code, result.keep_open = "cannot-resume", EX_CANNOT_RESUME, True
            result.reason = (f"can't resume: the run record names root task {resume_id}, but cabal doesn't have it "
                             f"({getattr(e, 'why', e)}); nothing was dispatched. The error may be transient: "
                             "start again before reaching for `--fresh`, which starts anew")
            return result.code
        root_id = resume_id
        # What of the run is still open is read from the root's tree as the run goes on: ergon keeps no list.
        print(f"ergon: resuming root task {root_id} ({brief.agent}); no new dispatch", flush=True)
    else:
        try:
            # The brief's budget is the whole tree's (cabal_root_budget, operator only; cabal 0.7.0):
            # the meter refuses model calls once the tree's measured spend reaches it.
            out = suite.cbl("dispatch", "--detach", "--raw", "--notify", f"command:{NOTIFY_NAME}",
                            "--metadata", json.dumps({"cabal_root_budget": brief.budget,
                                                     "ergon_run": record["run_id"]}),
                            "--", brief.agent, brief.body)
            root_id = str(json.loads(out)["id"])
        except (ChildFailed, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
            result.outcome, result.code = "failed", EX_FAILED
            result.reason = f"couldn't dispatch the root task: {getattr(e, 'why', e)}"
            return result.code
        record["root_task_id"] = root_id
        write_record(record_path, record)
        print(f"ergon: root task {root_id} dispatched to {brief.agent}; waiting for cabal's notice", flush=True)
    write_root_file(root_file_for(record_path), root_id)
    if finish_file is not None:
        waker = make_waker(suite, state, brief, record, record_path, root_id, notices, watch, set_name, ask)

    # A resume looks at the root at once: if it already settled, no notice will come.
    seen: dict[str, Any] = {"settled": None, "pending": resume_id is not None, "next_look": time.monotonic() + safety_s,
                            "retry_at": 0.0, "root_done": False, "root": None, "quiet": False, "nudge_due": resume_id is not None,
                            "next_quiet": 0.0, "quiet_since": None, "next_answer": time.monotonic() + watch.answer_look_s,
                            "silent": None}
    fin: dict[str, Any] = {"idle_since": None, "retry_at": 0.0, "guard_since": None}
    silence = Silence(watch.unanswered_s)

    def read_root() -> Root | None:
        try:
            root = parse_task(json.loads(suite.cbl("task", root_id, "--raw", "--target", brief.agent)))
        except (ChildFailed, ValueError, subprocess.SubprocessError, OSError) as e:
            log.warning("couldn't read the root task from cabal (%s); will retry", e)
            silence.miss("cabal (reading the root task)", str(e))
            return None
        silence.heard("cabal (reading the root task)")
        return root

    def look_for_answers() -> None:
        """Ask cabal and every child that has a readiness probe. cabal is asked for the root's tree, not
        /healthz: that goes through its login and its database, which the run needs too."""
        try:
            watch.tree(state, root_id)
            silence.heard("cabal")
        except work.Unsupported:  # a 404 is an answer
            silence.heard("cabal")
        except work.Unknown as e:
            silence.miss("cabal", str(e))
        for child in sup.children:
            if child.spec.ready is None or child.spec.name == "cabal":
                continue
            if child.spec.ready():
                silence.heard(child.spec.name)
            else:
                silence.miss(child.spec.name, f"its readiness check failed; its log is {child.log_path}")

    def nudge() -> None:
        """A resumed run whose root had completed with no finish and nothing open has nothing to wake
        the primus: dispatch one wake under the root, once per resume. Not if anything is running or
        open in the root's tree, or if cabal can't say."""
        try:
            if watch.busy(state, brief.agent) or open_in_tree(watch.tree(state, root_id)):
                return
        except work.Unknown as e:
            log.warning("not nudging the primus: couldn't tell whether anything is open (%s)", e)
            return
        try:
            out = suite.cbl("dispatch", "--detach", "--raw", "--metadata",
                            json.dumps({"ergon_run": record["run_id"], "ergon_kind": "nudge", "cabal_parent_task": root_id}),
                            "--", brief.agent, NUDGE_TEXT)
            nudge_id = str(json.loads(out)["id"])
        except (ChildFailed, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
            log.warning("couldn't nudge the primus: %s", getattr(e, "why", e))
            return
        record.setdefault("nudged", []).append({"task_id": nudge_id, "at": datetime.now(UTC).isoformat()})
        write_record(record_path, record)
        print(f"ergon: the root had completed with no finish and nothing open; woke {brief.agent} with task {nudge_id}", flush=True)

    def finish_ready(now: float) -> bool:
        """The finish file exists. The run ends when the turn that wrote it has stopped: the primus is
        idle on two looks `idle_gap_s` apart (a task just dispatched may not be in the running list yet,
        so one look can be a gap), and the last wake ergon dispatched has stopped (bounded by
        `wake_wait_s`). Settles are no longer queued for the primus by cabal (issue 116): they reach
        ergon, which sends no wake once the finish exists and lists the unreported ones in the report."""
        try:
            busy = watch.busy(state, brief.agent)
        except work.Unknown as e:
            log.warning("couldn't tell whether the primus is idle (%s); will retry", e)
            fin["idle_since"], fin["guard_since"], fin["retry_at"] = None, None, now + 2.0
            return False
        if busy:
            fin["idle_since"], fin["guard_since"], fin["retry_at"] = None, None, now + 1.0
            return False
        if fin["idle_since"] is None:
            fin["idle_since"], fin["retry_at"] = now, now + watch.idle_gap_s
            return False
        if fin["guard_since"] is None:
            fin["guard_since"] = now
        if now - fin["guard_since"] < watch.wake_wait_s:
            try:
                waiting = watch.wake_open(suite.cbl, brief.agent, waker.last_wake_id if waker is not None else None)
            except work.Unknown as e:
                log.warning("couldn't tell whether ergon's last wake has stopped (%s); waiting", e)
                waiting = True
            if waiting:
                fin["retry_at"] = now + 2.0
                return False
        else:
            log.warning("ergon's last wake may still be open, but the finish has waited %.0fs; ending the run", watch.wake_wait_s)
        root = seen["root"] if seen["root_done"] else read_root()
        if root is None or root.state not in STOP_STATES:
            fin["retry_at"] = now + 2.0
            return False
        seen["settled"] = root
        return True

    def quiet_look(now: float) -> str | None:
        """One read of the root's tree. "spent" when the tree's measured spend has reached its budget
        (cabal refuses the run's model calls from there, so nothing more can happen); "quiet" when there
        is no finish, the root is done, nothing of the run is open and the primus is idle, for
        `quiet_s` in a row; else None."""
        try:
            body = watch.tree(state, root_id)
            spent = tree_over_budget(body)
            if spent:
                seen["spent"] = spent
                return "spent"
            # A declared wait or settles waiting for their wake keep the run alive (issue 116): the
            # primus waits in ergon's loop, not in a scheduled task cabal would list as open.
            active = (watch.busy(state, brief.agent) or bool(open_in_tree(body))
                      or (waker is not None and waker.active()) or (plan is not None and plan.busy()))
        except work.Unknown as e:
            log.warning("quiet look: couldn't read cabal (%s)", e)
            active = True
        if active:
            seen["quiet_since"] = None
            return None
        if seen["quiet_since"] is None:
            seen["quiet_since"] = now
        return "quiet" if now - seen["quiet_since"] >= watch.quiet_s else None

    def settled() -> bool:
        if should_stop():
            return True
        for n in notices.new():
            if n.get("task_id") == root_id:
                seen["pending"] = True
            elif waker is not None:
                waker.add([n])  # a task the ledger sent settled: reported in the next wake (issue 116)
        now = time.monotonic()
        if now >= seen["next_answer"]:
            look_for_answers()
            seen["next_answer"] = time.monotonic() + watch.answer_look_s
        seen["silent"] = silence.over()
        if seen["silent"]:
            return True
        if now >= seen["next_look"]:
            seen["next_look"] = now + safety_s
            seen["pending"] = True
        # The finish is read on every pass: ledger.finish raises no notice (its wake is not the
        # root, and the notice file holds only the root's settle), so waiting for a look would be late.
        if finish_file is not None and now >= fin["retry_at"] and finish_file.exists() and finish_ready(now):
            return True
        if seen["pending"] and now >= seen["retry_at"]:
            root = read_root()
            if root is None:
                seen["retry_at"] = now + ROOT_RETRY_S
                return False
            seen["pending"] = False
            if root.state in STOP_STATES:
                if finish_file is None or root.state != "completed":
                    seen["settled"] = root
                    return True
                # A completed root is one turn, not the run: the finish ends it.
                seen["root_done"], seen["root"] = True, root
                if seen["nudge_due"]:
                    seen["nudge_due"] = False
                    if not finish_file.exists():
                        nudge()
        if (finish_file is not None and seen["root_done"] and now >= seen["next_quiet"]
                and not finish_file.exists()):
            seen["next_quiet"] = now + min(safety_s, watch.quiet_look_s)
            look = quiet_look(now)
            if look == "spent":
                # The root completed long ago; the run as a whole is out of budget. It ends as an over-budget root does.
                seen["settled"] = Root("failed", seen["spent"], BUDGET_EXHAUSTED)
                return True
            if look == "quiet":
                seen["quiet"] = True
                return True
        if finish_file is not None and finish_file.exists():
            seen["quiet_since"] = None
        elif waker is not None:
            try:
                if plan is not None:
                    waker.news += plan.step(now)
                waker.step()  # at most every watch_s; never once the finish exists
            except Exception:  # noqa: BLE001 -- a wake that fails (a full disk, say) must not end the run
                log.exception("wake: the step failed; trying again at the next one")
        return False

    sup.watch(settled)  # a crash here leaves open questions open, so a resumed run still takes their answers
    if waker is not None and waker.unreported:
        # Settles that reached ergon after the primus's last wake: recorded, never dropped silently.
        record["unreported_settles"] = list(waker.unreported)
        write_record(record_path, record)
    if seen["silent"]:
        # The record keeps no outcome, so a later `ergon run` resumes it. No drain and no report: both ask
        # cabal, and the children are stopped on the way out.
        result.outcome, result.code, result.keep_open = "unanswered", EX_TEMPFAIL, True
        result.reason = (f"{seen['silent']}. ergon is stopping the set; tasks that were running are lost. Run `ergon run` again "
                         "with the same brief to resume")
        log.error("UNANSWERED: %s", result.reason)
        try:
            waits.write_escalation(record_path.with_suffix(".escalation"), result.reason, watch.now())
        except OSError as e:
            log.error("couldn't write the escalation file (%s)", e)
        (waker.asks if waker is not None and waker.asks is not None
         else make_asks(record, record_path, watch, set_name, ask)).escalate(result.reason)
        result.report = open_ask_lines(waker, set_name)
        return result.code
    if seen["quiet"]:
        # Nothing is open and nothing runs: there is nothing to drain or stop, and the primus's
        # scheduled tasks are left alone. The record keeps no outcome, so a later `ergon run` resumes it.
        result.outcome, result.code, result.keep_open = "quiet", EX_TEMPFAIL, True
        result.root = seen["root"]
        result.reason = (f"the primus went quiet: no finish, nothing of the run open and {brief.agent} idle for "
                         f"{watch.quiet_s:.0f}s. Run `ergon run` again with the same brief to wake it")
        if waker is not None and waker.capped:
            result.reason += (f" (ergon had stopped waking it at the wake cap of {watch.max_wakes_per_hour} an hour; "
                              f"see {waker.escalation_path})")
        try:
            rows = questions(state)
            mine = in_run(watch.tree, state, rows, root_id)
            mine += [r for r in rows if r.get("target_agent") == brief.agent and r not in mine]
            result.questions = question_lines(mine, set_name)
        except work.Unknown as e:
            log.warning("couldn't read cabal's open questions (%s)", e)
        # The record stays open and a later `ergon run` resumes it, so its questions stay open too.
        result.report = build_report(suite.cbl) + open_ask_lines(waker, set_name)
        return result.code
    withdrawn = withdraw_asks(waker)  # the run is over: nothing will take an answer now
    root = seen["settled"]
    if root is None:  # the operator stopped the run first
        result.report = withdrawn
        result.outcome, result.code, result.reason = "stopped", EX_STOPPED, "stopped by the operator before the run ended"
        return result.code
    result.root = root
    result.outcome, result.code, result.reason = classify(root)
    if finish_file is not None:
        result.finish = read_finish(finish_file)
        if result.finish is not None and result.outcome != "completed":
            # The root's own state wins the code (a failed or over-budget root keeps it); the operator
            # still sees what the primus said when it finished.
            result.reason += f" (the primus had also finished: {' '.join(result.finish.split())[:300]})"
    drain(state)
    # A task below the root can be waiting for an answer while the root says completed. Such a run
    # is neither done nor failed: it is waiting for a human, and exits 75.
    try:
        open_rows = in_run(watch.tree, state, questions(state), root_id)
    except work.Unknown as e:
        open_rows = []
        if result.outcome == "completed":
            result.outcome, result.code = "failed", EX_FAILED
            result.reason = f"the root completed but cabal's open questions couldn't be read: {e}"
        else:
            log.warning("couldn't read cabal's open questions (%s)", e)
    if open_rows:
        result.questions = question_lines(open_rows, set_name)
        if result.outcome == "completed":
            result.outcome, result.code = "input-required", EX_TEMPFAIL
            result.reason = f"{len(open_rows)} task(s) of this run stopped with open questions (input-required)"
    result.report = build_report(suite.cbl) + withdrawn
    if waker is not None and waker.unreported:
        result.report.append(f"ergon: {len(waker.unreported)} settle(s) after the primus's last wake were not reported to it: "
                             + ", ".join(f"{s['task_id']} {s['state']}" for s in waker.unreported[:50]))
    if result.finish is not None:
        result.report = [f"ergon: the primus finished: {' '.join(result.finish.split())[:1000]}", *result.report]
    return result.code


def start_plan(plan: planrun.PlanRun, should_stop: Callable[[], bool], result: Result, resuming: bool) -> int | None:
    """Read the plan and try its checks before the primus starts. An exit code if the run ends here."""
    try:
        body = plan.read()
        if body["state"] == "approved":
            plan.try_checks(body, should_stop)
    except (CabalError, OSError) as e:
        result.outcome, result.code, result.keep_open = "failed", EX_FAILED, resuming
        result.reason = f"couldn't start on the plan, so nothing was dispatched: {e}"
        return result.code
    if body["state"] == "proposed":
        result.outcome, result.code = "refused", EX_FAILED
        result.reason = f"plan {plan.plan_id} isn't approved; read it and approve it with `ergon plan approve`"
        return result.code
    if body["state"] != "approved" and not resuming:
        result.plan_state, result.outcome, result.code = body["state"], "completed", EX_OK
        return result.code  # nothing left to do: the done-check decides
    return None


def end_plan(plan: planrun.PlanRun, result: Result) -> None:
    """Let go of the plan, and say where it stands for the exit code and the report, while cabal is still up."""
    try:
        plan.let_go()
    except (CabalError, OSError) as e:
        log.warning("couldn't cancel what still runs on the plan; a try may be counted as failed (%s)", e)
    try:
        body = plan.read()
    except (CabalError, OSError) as e:
        log.warning("couldn't read the plan at the end of the run (%s)", e)
        result.report.append(f"ergon: couldn't read plan {plan.plan_id} at the end: {e}")
        return
    result.plan_state = body["state"]
    result.report += [f"ergon: left in the plan: {line}" for line in planrun.left(body)]


def plan_not_done(plan_id: str, plan_state: str | None) -> tuple[str, int, str]:
    if plan_state == "approved":
        return "plan-open", EX_TEMPFAIL, (f"plan {plan_id} has work left, listed above; `ergon run --plan {plan_id}` "
                                          "carries on with it")
    return "failed", EX_FAILED, (f"plan {plan_id} is {plan_state}" if plan_state
                                 else f"the primus finished but plan {plan_id} couldn't be read")


def execute(s: Set, state: StateDir, brief_path: Path, sup: Supervisor, run_up: Callable[..., int],
            suite_class: type, *, drain: Callable[[StateDir], None] = default_drain,
            check: Callable[[Path, str, tuple[str, ...]], CheckResult] = run_done_check, safety_s: float = SAFETY_S,
            questions: Callable[[StateDir], list[dict[str, Any]]] = default_questions,
            fresh: bool = False, watch: FinishWatch | None = None, job: dict[str, Any] | None = None) -> int:
    """`job` says what the run is for when it isn't to do the brief's work (plans.py). `{"mode": "new"}`
    writes a plan: the run ends well when one was proposed, and the brief's done-check is not run.
    `{"mode": "run", "plan": <id>}` works through one (planrun.py): with every issue done the done-check
    decides, and with some left the run exits 75 and says which."""
    brief = load_brief(brief_path)
    watch = watch or FinishWatch.from_env()
    if brief.agent not in {a.name for a in s.agents}:
        raise ConfigError(f"{brief_path}: agent {brief.agent!r} is not in set {s.name} "
                          f"({', '.join(a.name for a in s.agents)})")
    state.ensure()
    # A start and a resume are the same thing: read the record. An earlier record of this brief
    # with no outcome is resumed; `--fresh` is the operator's explicit override, and is recorded.
    earlier = open_records(state, brief.sha256)
    resume_id: str | None = None
    if earlier and not fresh:
        record_path, record = earlier[-1]
        run_id = record["run_id"] if isinstance(record.get("run_id"), str) else record_path.stem
        resume_id = record.get("root_task_id") if isinstance(record.get("root_task_id"), str) else None
        record.setdefault("resumed_at", []).append(datetime.now(UTC).isoformat())
        record.setdefault("run_id", run_id)
    else:
        run_id = new_run_id(brief.sha256)
        record_path = runs_dir(state) / f"{run_id}.json"
        record = start_record(run_id, s, brief_path, brief)
        if fresh:
            record["operator_override"] = {"fresh": True, "superseded": [r.get("run_id", p.stem) for p, r in earlier]}
            for p, r in earlier:
                r["outcome"], r["reason"] = "superseded", f"`--fresh` started {run_id} instead"
                r["finished_at"] = datetime.now(UTC).isoformat()
                write_record(p, r)
    write_record(record_path, record)
    write_brief_file(brief_file_for(record_path), brief.text, keep=True)
    if job is not None:
        plans.write_job(plans.plan_file_for(record_path), job)
    notices = Notices(runs_dir(state) / f"{run_id}.notices")
    result = Result()
    startup = {"stopped": False}  # `run_up` saw a stop signal unwind startup

    def factory(s_, st_, sup_):
        suite = suite_class(s_, st_, sup_, notices.path)
        if isinstance(suite, RunSuiteMixin):
            suite.seat = Seat(brief.agent, run_id, root_file_for(record_path), resume_id,
                              finish_file_for(record_path))
        return suite

    def after_up(suite, should_stop) -> int:
        result.entered = True
        # The finish ends the run only if the brief's agent was given the ledger environment (the
        # seat, and a bundle that declares the server): otherwise it cannot call `finish`, and the
        # root settling ends the run as before.
        seat = getattr(suite, "seat", None)
        agent = next(a for a in s.agents if a.name == brief.agent)
        finish_file = seat.finish_file if seat is not None and uses_ledger(agent) else None
        plan = None
        if job is not None and job["mode"] == "run":
            plan = planrun.PlanRun(
                job["plan"], state, record_path, brief.done_repo,
                lambda text, stop: run_done_check(brief.done_repo, text, brief.done_env, should_stop=stop),
                resumed=resume_id is not None)
            if (code := start_plan(plan, should_stop, result, resume_id is not None)) is not None:
                return code
        try:
            code = follow_root(suite, sup, should_stop, brief, record, record_path, notices, state, drain,
                               safety_s, result, questions, s.name, resume_id, bool(earlier and not fresh),
                               finish_file, watch, getattr(s, "run", None), plan)
        finally:
            if plan is not None:
                plan.close()
                end_plan(plan, result)
        result.followed = True
        return code

    print(f"ergon: {'resuming run' if earlier and not fresh else 'run'} {run_id} (record {record_path})", flush=True)
    gate = {"checking": False, "stop": False}

    def on_signal(signum, _frame):
        gate["stop"] = True
        if gate["checking"]:
            raise RunStopped()

    # Held across `run_up` (which installs its own and puts these back) and the done-check, so a
    # stop after the root settled still reaches ergon and the check's group is killed. While
    # `run_up`'s handler is installed (drain, report, child shutdown included) it tells this gate
    # through `on_stop`, so such a stop also ends as stopped/130 without the check.
    old = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        try:
            rc = run_up(s, state, sup, factory, after_up, on_left=result.left.extend,
                        on_stopped=lambda: startup.update(stopped=True),
                        on_stop=lambda: gate.__setitem__("stop", True))
        except Exception as e:  # ConfigError from suite.tool, a dispatch timeout, ...: still a finished record
            rc = EX_FAILED
            result.outcome, result.code = "failed", EX_FAILED
            result.reason = f"the set could not be brought up or followed: {type(e).__name__}: {e}"
            result.entered = True  # the reason above stands; not a startup stop
        if not result.entered and (rc == 0 or startup["stopped"]):
            # `run_up` ends a startup that a signal unwound with 0 (that is `ergon up`'s own exit),
            # or with its stop-failed code when the final stop left a child; `startup["stopped"]`
            # tells that from a child that died while starting (nonzero, no stop). For a run, an
            # operator stop is a stop (130), and a survivor is added to the reason below.
            result.outcome, result.code, result.reason = "stopped", EX_STOPPED, "stopped by the operator during startup"
        elif resume_id is not None and not result.followed and rc != 0:
            # A child died, or run_up raised, while a resume whose root was dispatched (the record has
            # a root task id) was starting up or while its root was
            # followed, so the root's state was never read. The root is still in cabal: closing the
            # record would make the next start dispatch a second one. Like exit 14, the record keeps
            # no outcome and the exit is 1.
            result.keep_open = True

        code, outcome, reason = result.code, result.outcome, result.reason
        done_check: dict[str, Any] | None = None
        if result.keep_open:
            # A refused resume leaves its record without an outcome, so the next start resumes it.
            for line in result.questions:
                print(line)
            for line in result.report:
                print(line)
            print(f"ergon: {s.name}: {outcome}: {reason}", file=sys.stderr)
            return code
        if outcome == "completed":
            on_disk = read_record(record_path)
            refusal = check_record(on_disk, brief_path)
            if refusal:
                outcome, code, reason = "refused", EX_RECORD_REFUSED, refusal
            elif job is not None and job["mode"] == "new":
                ids = plans.proposed(plans.proposed_file_for(record_path))
                if ids:
                    plans.keep_goal(state, ids[-1], brief.text)
                    outcome, code, reason = "done", EX_OK, f"plan {ids[-1]} is proposed; nothing starts until you approve it"
                else:
                    outcome, code, reason = "no-plan", EX_FAILED, "the primus finished without proposing a plan"
            elif job is not None and result.plan_state != "done":
                outcome, code, reason = plan_not_done(job["plan"], result.plan_state)
            elif gate["stop"]:  # a stop landed after the root settled, before the check began
                outcome, code, reason = "stopped", EX_STOPPED, "stopped by the operator before the done-check"
            else:
                stored = on_disk["done"]  # the text that was fixed at the start
                gate["checking"] = True
                try:
                    res = check(Path(stored["repo"]), stored["check"], tuple(stored.get("env") or ()))
                    done_check = res.record()
                except RunStopped:
                    outcome, code, reason = "stopped", EX_STOPPED, "stopped by the operator during the done-check"
                else:
                    at = f" at {res.sha[:12]}" if res.sha else ""
                    if res.passed and job is not None:
                        outcome, code, reason = "done", EX_OK, f"every issue of the plan is finished and the done-check passed{at}"
                    elif res.passed:
                        outcome, code, reason = "done", EX_OK, (
                            f"the primus finished and the done-check passed{at}" if result.finish is not None
                            else f"the root completed and the done-check passed{at}")
                    else:
                        outcome, code, reason = "check-failed", EX_CHECK_FAILED, (
                            f"{'every issue of the plan is finished' if job is not None else 'the root completed'} but {res.detail}")
                finally:
                    gate["checking"] = False
    finally:
        gate["checking"] = False
        for sig, handler in old.items():
            signal.signal(sig, handler)
    if result.left:
        # A child survived the stop: whatever the root did, the run did not end clean. An exit that
        # was already nonzero keeps its code (the cause class stays readable); a clean one becomes 1.
        survivors = f"still running, couldn't be stopped: {', '.join(result.left)}"
        if code == EX_OK:
            outcome, code, reason = "stop-failed", EX_FAILED, f"{reason}; but {survivors}"
        else:
            reason = f"{reason}; also {survivors}"
    final = read_record(record_path)  # as it is on disk, so a changed check stays visible in it
    final["outcome"], final["reason"], final["exit_code"] = outcome, reason, code
    if done_check is not None:
        final["done_check"] = done_check
    final["finished_at"] = datetime.now(UTC).isoformat()
    write_record(record_path, final)
    for line in result.questions:
        print(line)
    for line in result.report:
        print(line)
    if outcome == "done":
        print(f"ergon: {s.name}: done ({reason})")
    else:
        # The reason only: no result is printed as though it were the answer.
        print(f"ergon: {s.name}: {outcome}: {reason}", file=sys.stderr)
    return code


def main(argv: list[str]) -> int:
    """`python -m ergon.run notice <file> <task_id> <state>`: what cabal runs when the root settles."""
    if len(argv) != 5 or argv[1] != "notice":
        print("usage: python -m ergon.run notice <file> <task_id> <state>", file=sys.stderr)
        return 2
    append_notice(Path(argv[2]), argv[3], normalise_state(argv[4]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
