"""The primus's waits and wakes: code, not model (ergon issue 116).

While a run waits, no model runs. Every task the primus's ledger sends subscribes cabal's command target
(`command:ergon-run`), so a settle only appends `{task_id, state, at}` to runs/<id>.notices. The primus
declares what it waits for with the ledger's `wait_for`, which writes runs/<id>.waits (one JSON line; a
new call replaces it), and ends its turn. `ergon run`'s loop owns everything after that, through a `Waker`:

- every pass it hands the waker the new non-root notices (`add`); a settle is "unreported" until a wake
  carries it;
- every `watch_s` (`step`) it matches the active wait: its tasks settled (`any` or `all`, counting the
  ones already settled when the wait was set, and ones an earlier wake reported), a pull request's head,
  review decision, labels or state changed from the snapshot taken at the first look, or GitHub shows it
  updated between the wait being set and that look (one `gh api graphql` per pull request every
  `pr_poll_s`), or cabal's newest review of a watched pull request ended (read at the same poll, issue
  28), or `until` passed;
- a watched pull request that can't be read (PR_FAILS_TO_REPORT failed reads in a row) wakes the primus
  once, and once more when a read works again, without firing the wait (issue 140); the state carries
  over to a new wait that watches the same ref, so setting the wait again does not repeat the notice;
- with no active wait, unreported settles wake the primus at most once every `batch_s` (the backstop, so a
  primus that forgot to wait still hears about its work).

A wake is ONE task on the primus (`cabal_parent_task` = the root, `ergon_kind: wake`), sent only while
nothing of the primus is running. Its text says what fired, lists every settle since the last wake (task
id, agent, state, the first 300 characters of the reply) and gives back the wait's note. A wait that fired
is cleared. Each wake is appended to runs/<id>.wakes: time, task id, reasons, the wait it fired and its note,
the settles it told (`settles` their ids, `told` the whole rows), the ones carried to the next wake, the failed
wakes it repeats (`again`) and the notice file's offset. So a resumed run neither repeats the settles it reported nor forgets its recent wakes.

A wake has told the primus something only once its task ends well (issue 39). Each step reads how the wakes
sent so far ended (`wake_states`). One that ended failed, canceled or rejected goes again: its settles are
unreported once more, and the next wake repeats its reasons (a fired wait, an operator's answer) and its
note. That next wake goes when something else fires, or `batch_s` after the last one, so a primus that fails
every time is held by the wake cap. How a wake ended is a second line in runs/<id>.wakes, for a resumed run.

The wake cap: more than `max_wakes_per_hour` wakes in a rolling hour stops further wakes for the rest of
this `ergon run`. It is logged as an error, printed, written to runs/<id>.escalation and sent through ask_command
(the Asks helper below). A capped run then goes quiet and exits 75 as any quiet run does.

Questions (issue 116, part 2). The ledger's `ask` appends a question to runs/<id>.asks; the `Asks` helper below,
stepped by the waker, delivers it through the configured `ask_command` (then `ask_fallback_command`, then
stderr), reminds at half its deadline, and turns an answer (`ergon answer`, runs/<id>.answers) or the
deadline into a wake through the same wake path, so the cap and the busy hold apply. The primus's one
`wait_for` slot is not used: questions are watched here on their own.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .asks import (
    DEFAULT_MAX_OPEN,
    Question,
    append_line,
    open_questions,
    read_answers,
    read_asks,
)
from .scrub import scrub

log = logging.getLogger(__name__)

WATCH_S = 30.0  # ERGON_RUN_WATCH_S: how often the loop matches the wait and decides on a wake
PR_POLL_S = 120.0  # ERGON_RUN_PR_POLL_S: how often each watched pull request is read from GitHub
BATCH_S = 300.0  # ERGON_RUN_BATCH_S: with no wait, settles wake the primus at most this often
MAX_WAKES_PER_HOUR = 12  # ERGON_RUN_MAX_WAKES_PER_HOUR: more than this in a rolling hour stops the wakes
REPLY_CHARS = 300  # how much of each settled task's reply a wake carries
LIST_MAX = 50  # settles listed in one wake (the rest are counted and carried into the next), and open tasks (the rest only counted)
GH_TIMEOUT_S = 15.0  # one `gh` call
PR_POLL_BUDGET_S = 60.0  # one poll of all watched PRs; the rest wait for the next poll
HOUR_S = 3600.0
ASK_RETRY_S = 60.0  # ERGON_RUN_ASK_RETRY_S: how long after a failed ask_command before it is tried again
ASK_FAILS = 3  # failures of ask_command before the fallback is tried
ASK_TIMEOUT_S = 30.0  # one ask_command or ask_fallback_command
OPEN_CHARS = 120  # how much of each still-open question a wake lists
PR_FAILS_TO_REPORT = 2  # failed reads of a watched PR in a row before the primus hears (issue 140)
UPDATED_SLACK_S = 2.0  # a PR's updatedAt this close before the wait was set still counts as after it (issue 133)
ANSWER_CHARS = 4000  # how much of an answer a wake carries
#: The states a cabal review run ends in and stays in until someone acts. `merged` is left out: GitHub shows it.
REVIEW_ENDED = frozenset({"approved", "changes", "stopped", "failed", "unmerged", "canceled"})
REVIEW_REASON_CHARS = 300
SETTLE_STATES = frozenset({"completed", "failed", "canceled", "rejected", "input-required"})
WAKE_LOST = frozenset({"failed", "canceled", "rejected"})  # a wake that ended so told the primus nothing for sure (issue 39)
NO_WAIT = " task settle(s) and you set no wait"  # the backstop's reason, after the count
WAKE_READ = frozenset({"completed", "input-required"})

PR_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){headRefOid reviewDecision state merged updatedAt labels(first:100){nodes{name}}}}}")


# --- files ----------------------------------------------------------------------------------

def read_wait(path: Path) -> dict[str, Any] | None:
    """The active wait (the last JSON line of runs/<id>.waits), or None. An unreadable file is no wait."""
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        log.warning("couldn't read the wait file %s (%s); no wait", path, e)
        return None
    if not lines:
        return None
    try:
        wait = json.loads(lines[-1])
    except ValueError:
        log.warning("the wait file %s is not JSON; no wait", path)
        return None
    return wait if isinstance(wait, dict) and wait.get("id") else None


def clear_wait(path: Path, wait_id: str) -> bool:
    """Remove the wait file if it still holds `wait_id` (a newer wait the primus wrote is kept)."""
    current = read_wait(path)
    if current is None or current.get("id") != wait_id:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def read_wakes(path: Path) -> list[dict[str, Any]]:
    """Every wake recorded in runs/<id>.wakes, oldest first; unreadable lines are skipped."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        log.warning("couldn't read the wake log %s (%s)", path, e)
        return []
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("at"), (int, float)):
            out.append(row)
    return out


def read_wake_ends(path: Path) -> dict[str, str]:
    """How the wakes in runs/<id>.wakes ended, as far as an earlier `ergon run` saw: task id -> state."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}  # read_wakes has said why
    out = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("wake") and row.get("ended"):
            out[str(row["wake"])] = str(row["ended"])
    return out


def _settle_rows(value: Any) -> list[dict[str, Any]]:
    """The settles a wake row keeps (`told`, `carried`), less anything unreadable."""
    return [{"task_id": str(c["task_id"]), "state": str(c["state"]), "at": c.get("at")}
            for c in (value if isinstance(value, list) else [])
            if isinstance(c, dict) and c.get("task_id") and str(c.get("state")) in SETTLE_STATES]


def write_escalation(path: Path, reason: str, at: float) -> None:
    """Append one JSON line to runs/<id>.escalation (mode 600): a question that couldn't be delivered,
    or the wake cap. Appended, so one escalation never hides another."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:  # wrapped first, so a failing fchmod closes it (issue 101)
        os.fchmod(f.fileno(), 0o600)
        f.write(json.dumps({"at": datetime.fromtimestamp(at, UTC).isoformat(), "reason": reason}) + "\n")


# --- pull requests ----------------------------------------------------------------------------

def parse_pr(ref: str) -> tuple[str, str, int]:
    """("owner", "repo", n) from "owner/repo#n"; ValueError otherwise."""
    repo, _, num = ref.partition("#")
    owner, _, name = repo.partition("/")
    if not owner or not name or not num.isdigit():
        raise ValueError(f"{ref!r} is not owner/repo#n")
    return owner, name, int(num)


def gh_pr_state(ref: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict[str, Any]:
    """What a PR wait compares: head sha, review decision, sorted labels, state and merged, read with
    one `gh api graphql` call (a subprocess: no model). Raises RuntimeError when it can't be read."""
    owner, name, num = parse_pr(ref)
    argv = ["gh", "api", "graphql", "-f", f"query={PR_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
            "-F", f"number={num}"]
    try:
        proc = run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"gh failed for {ref}: {e}") from e
    if proc.returncode != 0:
        raise RuntimeError(f"gh exited {proc.returncode} for {ref}: {(proc.stderr or '').strip()[-200:]}")
    try:
        pr = json.loads(proc.stdout)["data"]["repository"]["pullRequest"]
        if not isinstance(pr, dict):
            raise TypeError("no pull request")
        labels = sorted(str(n["name"]) for n in (pr.get("labels") or {}).get("nodes") or [] if isinstance(n, dict))
        return {"head": pr.get("headRefOid"), "review": pr.get("reviewDecision"), "labels": labels,
                "state": pr.get("state"), "merged": bool(pr.get("merged")), "updated": pr.get("updatedAt")}
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeError(f"gh answered something unexpected for {ref}: {e}") from e


def updated_after(state: dict[str, Any], ts: Any) -> bool:
    """Did GitHub change the PR after `ts` (epoch seconds)? Its `updated` (updatedAt) moves on any change,
    comments included; False when either is missing or unreadable. updatedAt has whole seconds and GitHub's
    clock is not ours, so a change up to UPDATED_SLACK_S before `ts` counts too (issue 133): a change made
    as the wait was set is not missed, at the price of a wake for one made just before."""
    updated = state.get("updated")
    if not isinstance(updated, str) or not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return False
    try:
        return datetime.fromisoformat(updated).timestamp() > ts - UPDATED_SLACK_S
    except ValueError:
        return False


def pr_changes(ref: str, before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """What changed in a PR since its snapshot, one phrase each; [] if nothing did."""
    out = []
    if before.get("head") != now.get("head"):
        out.append(f"{ref}: new head {str(now.get('head'))[:12]} (was {str(before.get('head'))[:12]})")
    if before.get("review") != now.get("review"):
        out.append(f"{ref}: review decision {now.get('review')} (was {before.get('review')})")
    if before.get("labels") != now.get("labels"):
        out.append(f"{ref}: labels {now.get('labels')} (were {before.get('labels')})")
    if before.get("state") != now.get("state") or before.get("merged") != now.get("merged"):
        out.append(f"{ref}: {'merged' if now.get('merged') else now.get('state')} (was "
                   f"{'merged' if before.get('merged') else before.get('state')})")
    return out


def newest_reviews(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """cabal's newest review run of each pull request, by `owner/repo#n` in lower case. `runs` is newest first."""
    out: dict[str, dict[str, Any]] = {}
    for r in runs:
        out.setdefault(f"{r.get('repo')}#{r.get('pr')}".lower(), r)
    return out


def review_text(ref: str, run: dict[str, Any]) -> str:
    """How cabal's review of a PR ended, in one line."""
    why = " ".join(scrub(str(run.get("reason") or "")).split())[:REVIEW_REASON_CHARS]
    return (f"{ref}: cabal's review round {run.get('round')} at {str(run.get('sha'))[:12]} ended {run.get('state')}"
            + (f": {why}" if why else "") + " (read it with review)")


def _ended_after(run: dict[str, Any], ts: Any) -> bool:
    """Did the run last move after `ts` (epoch seconds)? cabal's times are UTC, naive ones too."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return False
    try:
        at = datetime.fromisoformat(str(run.get("updated_at")))
    except ValueError:
        return False
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() > ts - UPDATED_SLACK_S


# --- matching -----------------------------------------------------------------------------------

def task_reasons(wait: dict[str, Any], settled_ids: set[str]) -> list[str]:
    """Why the wait's task condition holds, or []: `any` holds when one of its tasks has settled,
    `all` when every one has. `settled_ids` are the wait's tasks seen settled since it was set, across
    wakes that did not fire it; the ones the ledger found settled when the wait was set (`settled`) count too."""
    tasks = [str(t) for t in wait.get("tasks") or []]
    if not tasks:
        return []
    already = {str(t) for t in wait.get("settled") or []}
    done = list(dict.fromkeys(t for t in tasks if t in settled_ids or t in already))
    if wait.get("mode") == "all":
        return [f"all {len(set(tasks))} task(s) you waited for have settled"] if len(done) == len(set(tasks)) else []
    return [f"task {t} settled" for t in done]


def until_due(wait: dict[str, Any], now: float) -> bool:
    until = wait.get("until_ts")
    return isinstance(until, (int, float)) and not isinstance(until, bool) and now >= until


def wake_text(reasons: list[str], settles: list[dict[str, Any]], note: str | None,
              open_asks: list[Question] | None = None, carried: int = 0,
              open_tasks: list[dict[str, Any]] | None = None, standing: bool = False,
              again: list[str] | None = None) -> str:
    """The wake's text: what fired, every settle since the last wake, the wait's note, the run's tasks still
    open (so the primus does not send them again, issue 129) and the questions still open (so it does not
    ask them again). `standing`: the wait did not fire and still stands (an answered question, a PR that
    can't be read), so the primus is told to keep it, not to set it again (issue 140). `again`: the wakes
    that ended before the primus could act on them, whose reasons and settles this one repeats (issue 39)."""
    lines = [("ergon woke you. Your wait still stands; why you were woken: " if standing
              else "ergon woke you. What fired: ") + "; ".join(reasons) + "."]
    if again:
        lines += ["", f"This repeats {len(again)} earlier wake(s) that failed, were cancelled or were rejected "
                      f"({', '.join(again)}). You may have acted on part of it: check the open tasks below, inbox and "
                      "outcome before you send anything again."]
    if note:
        lines += ["", "Your note from when you set the wait:", note]
    lines += ["", f"Settled since your last wake: {len(settles) + carried}" + (":" if settles else ".")]
    for s in settles[:LIST_MAX]:
        reply = " ".join(str(s.get("reply") or "").split())
        cut = reply[:REPLY_CHARS] + ("..." if len(reply) > REPLY_CHARS else "")
        lines.append(f"- {s['task_id']} on {s.get('agent') or '?'}: {s.get('state')}" + (f": {cut}" if cut else ""))
    more = max(len(settles) - LIST_MAX, 0) + carried
    if more:
        lines.append(f"- and {more} more, listed in your next wake (outcome reads any one now)")
    if open_tasks:
        lines += ["", f"Tasks still open ({len(open_tasks)}); do not send them again:"]
        for t in open_tasks[:LIST_MAX]:
            lines.append(f"- {t['task_id']} on {t.get('agent') or '?'}: {t.get('state')}")
        if len(open_tasks) > LIST_MAX:
            lines.append(f"- and {len(open_tasks) - LIST_MAX} more")
    if open_asks:
        lines += ["", f"Questions still open ({len(open_asks)}); do not ask them again:"]
        for q in open_asks:
            text = " ".join(q.text.split())
            lines.append(f"- {q.id} (for {q.for_whom}, until {q.deadline_iso}): "
                         + text[:OPEN_CHARS] + ("..." if len(text) > OPEN_CHARS else ""))
    if standing:
        lines += ["", ("Call the brief tool first. outcome gives a whole reply. Your wait still stands, with its note: "
                       "end your turn to keep waiting, and call wait_for only to change it; never create a task to "
                       "yourself.")]
    else:
        lines += ["", ("Call the brief tool first. outcome gives a whole reply. To wait again, call wait_for and end "
                       "your turn; never create a task to yourself.")]
    return "\n".join(lines)


# --- questions ------------------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\{(run|set|id|question|for_whom|deadline)\}")


def fill(argv: list[str] | tuple[str, ...], values: dict[str, str]) -> list[str]:
    """`argv` with {run} {set} {id} {question} {for_whom} {deadline} filled in each argument, in one pass
    (a question that contains "{deadline}" stays as written) and with no shell."""
    return [_PLACEHOLDER.sub(lambda m: values[m[1]], a) for a in argv]


TIMED_OUT = None  # run_command's result when the command ran past its timeout: it may have been delivered

SENT, NOT_SENT, UNKNOWN = "sent", "not_sent", "unknown"


def run_command(argv: list[str], timeout: float = ASK_TIMEOUT_S) -> int | None:
    """The exit code of `argv`; -1 if it could not start or failed in a way that sent nothing; TIMED_OUT
    (None) if it ran past `timeout`, when it may already have delivered (issue 119)."""
    try:
        return subprocess.run(argv, capture_output=True, timeout=timeout, check=False).returncode
    except subprocess.TimeoutExpired:
        log.warning("ask command %s ran past %.0fs; it may have been delivered", argv[0] if argv else "?", timeout)
        return TIMED_OUT
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("ask command %s failed: %s", argv[0] if argv else "?", e)
        return -1


@dataclass(frozen=True)
class AskEvent:
    """A question that ended and should wake the primus: `kind` is "answered" or "expired"."""

    kind: str
    qid: str
    reason: str


@dataclass
class Asks:
    """The run loop's questions (issue 116, part 2). `step` delivers, reminds and finds the ones that
    were answered or ran out; it returns the wake each of those calls for, and `close` records them once
    the wake has gone, so a wake held (busy, capped) or lost is found again at the next step, also after a
    restart. Commands run with no shell. `run(argv, timeout) -> exit code` and `now` are seams for tests."""

    asks_path: Path
    answers_path: Path
    escalation_path: Path
    run_id: str
    set_name: str
    now: Callable[[], float]
    command: tuple[str, ...] | None = None
    fallback: tuple[str, ...] | None = None
    retry_s: float = ASK_RETRY_S
    run: Callable[[list[str], float], int | None] = run_command
    err: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True)
    max_open: int = DEFAULT_MAX_OPEN  # [run] ask_max_open: the ledger refuses a question past it
    _cap_told: bool = False  # the operator was told the cap is reached; reset once it is below again
    _tries: dict[str, list[float]] = field(default_factory=dict)  # id -> [failures of ask_command, next try]
    _remind_tries: dict[str, list[float]] = field(default_factory=dict)
    _warned: set[int] = field(default_factory=set)
    _unwritten: dict[str, tuple[str, float]] = field(default_factory=dict)  # closed, but the file didn't take it yet
    # Sent, but the file didn't take it yet: (question, "delivered" or "reminded") -> (channel, when) (issue 38).
    _unsent: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)
    _unsent_told: bool = False  # the operator was told of this outage

    def open(self) -> list[Question]:
        return [q for q in open_questions(self.asks_path) if q.id not in self._unwritten]

    def _values(self, q: Question, text: str | None = None) -> dict[str, str]:
        return {"run": self.run_id, "set": self.set_name, "id": q.id, "question": text or q.text,
                "for_whom": q.for_whom, "deadline": q.deadline_iso}

    def _send(self, argv: tuple[str, ...], values: dict[str, str], what: str) -> str:
        """SENT (exit 0), NOT_SENT (could not start, or the command said it failed) or UNKNOWN (it timed
        out: it may have landed, so the caller must not send it again)."""
        code = self.run(fill(argv, values), ASK_TIMEOUT_S)
        if code is TIMED_OUT:
            log.warning("ask: %s for %s timed out; it is not sent again, it may have landed", what, values["id"])
            return UNKNOWN
        if code != 0:
            log.warning("ask: %s for %s exited %s", what, values["id"], code)
            return NOT_SENT
        return SENT

    def _event(self, qid: str, event: str, now: float, **extra: Any) -> None:
        append_line(self.asks_path, {"id": qid, "event": event, **extra, "at": now})

    def _stderr(self, q: Question, now: float, prefix: str = "") -> None:
        text = " ".join(q.text.split())
        line = (f"ergon: {prefix}QUESTION {q.id} for {q.for_whom}: {text} "
                f"(answer: ergon answer --set {self.set_name} {q.id} \"<text>\")")
        log.error("%s", line)
        self.err(line)
        if not prefix:
            try:
                write_escalation(self.escalation_path, f"question {q.id} for {q.for_whom} was not delivered: {text}", now)
            except OSError as e:
                log.error("couldn't write the escalation file %s (%s)", self.escalation_path, e)

    def _deliver(self, q: Question, now: float) -> None:
        tries = self._tries.setdefault(q.id, [0.0, 0.0])
        if now < tries[1]:
            return
        values = self._values(q)
        if self.command:
            sent = self._send(self.command, values, "ask_command")
            if sent != NOT_SENT:
                channel = "primary" if sent == SENT else "primary-unverified"
                self._sent(q, "delivered", now, channel)
                return
            tries[0] += 1
            tries[1] = now + self.retry_s
            if tries[0] < ASK_FAILS:
                log.debug("ask: question %s failed %d time(s); trying again in %.0fs", q.id, tries[0], self.retry_s)
                return
        sent = self._send(self.fallback, values, "ask_fallback_command") if self.fallback else NOT_SENT
        if sent != NOT_SENT:
            channel = "fallback" if sent == SENT else "fallback-unverified"
            self._sent(q, "delivered", now, channel)
            return
        self._stderr(q, now)
        self._sent(q, "delivered", now, "stderr")

    def _remind(self, q: Question, now: float) -> None:
        """One reminder, through the fallback if set (another way to reach the person), else the primary.
        After ASK_FAILS failures it tries the other command once, then stderr, so a broken command is not
        retried until the deadline and the reminder is never lost silently."""
        tries = self._remind_tries.setdefault(q.id, [0.0, 0.0])
        if now < tries[1]:
            return
        values = self._values(q, "Reminder: " + q.text)
        first = self.fallback or self.command
        if first:
            channel = "fallback" if self.fallback else "primary"
            sent = self._send(first, values, f"the reminder ({channel})")
            if sent != NOT_SENT:
                self._sent(q, "reminded", now, channel if sent == SENT else f"{channel}-unverified")
                return
            tries[0] += 1
            tries[1] = now + self.retry_s
            if tries[0] < ASK_FAILS:
                log.debug("ask: the reminder for %s failed %d time(s); trying again in %.0fs", q.id, tries[0], self.retry_s)
                return
            sent = self._send(self.command, values, "the reminder (primary)") if self.fallback and self.command else NOT_SENT
            if sent != NOT_SENT:
                self._sent(q, "reminded", now, "primary" if sent == SENT else "primary-unverified")
                return
        self._stderr(q, now, prefix="REMINDER: ")
        self._sent(q, "reminded", now, "stderr")

    def _sent(self, q: Question, event: str, now: float, channel: str) -> None:
        """Record that `q` was `delivered` or `reminded`. One the file doesn't take is kept in memory, so it is
        not sent again, and `step` writes it again (issue 38)."""
        log.info("ask: question %s %s (%s)", q.id, event, channel)
        self._unsent[(q.id, event)] = (channel, now)
        self._write_sent()

    def _write_sent(self) -> None:
        """Write the sends the file didn't take yet, oldest first. The operator is told once per outage: until
        it ends, a restarted run would send these again."""
        for (qid, event), (channel, at) in list(self._unsent.items()):
            try:
                self._event(qid, event, at, channel=channel)
            except OSError as e:
                log.error("ask: couldn't record that question %s was %s (%s); will try again", qid, event, e)
                if not self._unsent_told:
                    self._unsent_told = True
                    why = (f"ergon can't write its question file {self.asks_path} ({e}). Questions are still sent once, "
                           "but an `ergon run` restarted before this is fixed would send them again")
                    try:
                        write_escalation(self.escalation_path, why, self.now())
                    except OSError as e2:
                        log.error("couldn't write the escalation file %s (%s)", self.escalation_path, e2)
                    self.escalate(why)
                return
            del self._unsent[(qid, event)]
        self._unsent_told = False

    def step(self, now: float) -> list[AskEvent]:
        """Deliver what is not delivered, remind at half the deadline, and return the answers and
        expiries that wait for a wake (an answer wins over a deadline that passed after it)."""
        self._write_closed()
        self._write_sent()
        asked = read_asks(self.asks_path)
        open_ids = {i for i, q in asked.items() if q.is_open and i not in self._unwritten}
        first: dict[str, str] = {}
        seen: set[str] = set()
        for i, a in enumerate(read_answers(self.answers_path)):
            qid, dup = a["id"], a["id"] in seen
            seen.add(qid)
            if qid in open_ids:
                first.setdefault(qid, a["text"])
            elif i not in self._warned:
                self._warned.add(i)
                q = asked.get(qid)
                if q is None:
                    log.warning("ask: an answer for question %s, which was never asked, was ignored", qid)
                elif q.closed == "answered" and not dup:
                    log.debug("ask: the answer to question %s was already taken", qid)
                else:
                    log.warning("ask: an answer for question %s, which is %s, was ignored", qid, q.closed)
        self._check_cap(asked, open_ids)
        events = []
        for qid in open_ids:
            q = asked[qid]
            if qid in first:
                text = " ".join(first[qid].split())
                events.append(AskEvent("answered", qid, f"the operator answered question {qid}: "
                                       + text[:ANSWER_CHARS] + ("..." if len(text) > ANSWER_CHARS else "")))
            elif now >= q.deadline:
                events.append(AskEvent("expired", qid, f"question {qid} got no answer by {q.deadline_iso}: {q.text}"))
            elif q.delivered is None and (qid, "delivered") not in self._unsent:
                self._deliver(q, now)
            elif not q.reminded and (qid, "reminded") not in self._unsent and now >= q.at + (q.deadline - q.at) / 2:
                self._remind(q, now)
        return events

    def _check_cap(self, asked: dict[str, Question], open_ids: set[str]) -> None:
        """Tell the operator once when the run holds ask_max_open open questions, the point past which the
        ledger refuses new ones (issue 126); told again only after the count drops and climbs back."""
        if len(open_ids) < self.max_open:
            self._cap_told = False
            return
        if self._cap_told:
            return
        self._cap_told = True
        texts = "; ".join(f"{qid}: " + " ".join(asked[qid].text.split())[:OPEN_CHARS] for qid in sorted(open_ids))
        why = (f"the primus has {len(open_ids)} questions open (the cap is {self.max_open}); ergon refuses any more "
               f"until some are answered or expire. Open: {texts}")
        log.error("ASK CAP: %s", why)
        try:
            write_escalation(self.escalation_path, why, self.now())
        except OSError as e:
            log.error("couldn't write the escalation file %s (%s)", self.escalation_path, e)
        self.escalate(why)

    def close(self, events: list[AskEvent], now: float) -> None:
        """Record that the wake for `events` was sent. One the file doesn't take is closed in memory, so the
        answer is not told twice, and `step` writes it again (issue 121)."""
        self._unwritten.update({e.qid: (e.kind, now) for e in events})
        self._write_closed()

    def _write_closed(self) -> None:
        for qid, (kind, at) in list(self._unwritten.items()):
            try:
                self._event(qid, kind, at)
            except OSError as e:
                log.error("ask: couldn't record that question %s is %s (%s); will try again", qid, kind, e)
                return
            del self._unwritten[qid]
            log.info("ask: question %s %s", qid, kind)

    def open_after(self, events: list[AskEvent]) -> list[Question]:
        """The open questions that `events` do not end."""
        ending = {e.qid for e in events}
        return [q for q in self.open() if q.id not in ending]

    def withdraw(self, now: float) -> list[Question]:
        """The run is ending: every open question is withdrawn. Returns them."""
        out = self.open()
        for q in out:
            self._event(q.id, "withdrawn", now)
            log.info("ask: question %s withdrawn", q.id)
        return out

    def escalate(self, why: str) -> None:
        """Send `why` to the operator through ask_command, then the fallback (the wake cap's way to reach a person)."""
        q = Question("escalation", why, "operator", self.now(), self.now())
        values = {**self._values(q), "deadline": ""}
        for argv, name in ((self.command, "ask_command"), (self.fallback, "ask_fallback_command")):
            sent = self._send(argv, values, name) if argv else NOT_SENT
            if sent != NOT_SENT:
                log.info("ask: escalation %s through %s", "sent" if sent == SENT else "timed out (may have landed)", name)
                return
        log.warning("ask: the escalation could not be sent through ask_command or ask_fallback_command")


# --- the waker ------------------------------------------------------------------------------------

@dataclass
class _Sent:
    """One wake as it was when it was sent: what to commit once it is known to have reached cabal."""

    at: float
    reasons: list[str]
    settles: list[dict[str, Any]]  # the unreported rows the wake lists
    carry: list[dict[str, Any]]  # the ones past its list cap
    notes: list[tuple[str, str]]
    ask_events: list[AskEvent]
    wait_id: str | None  # the wait it fired, if any
    offset: int
    before: set[str]  # the primus's tasks in the run just before the send
    note: str | None = None  # the wait's note it gave back
    again: list[str] = field(default_factory=list)  # the failed wakes it repeats
    news: list[str] = field(default_factory=list)  # what it said about the plan


@dataclass
class Waker:
    """The run loop's wait and wake state. Every reader and writer of the outside world is a callable,
    so a test drives it with a fake clock: `now` (wall seconds), `busy` (is anything of the primus
    running; raise to hold), `dispatch(text) -> task id` (one wake task on the primus), `details(ids)
    -> {id: {"agent", "reply"}}` (for the wake text), `open_tasks() -> [{"task_id", "agent", "state"}]`
    (the run's tasks still open, for the wake text), `wake_ids()` (the primus's tasks under the root, in
    any state: a new one after a failed send is that wake; raise to hold), `wake_states() -> {id: state}` (the
    same tasks with their states, to see how a wake ended; None: not watched), `pr_state(ref)` (gh), `reviews()`
    (cabal's review runs, newest first), `offset()` (the notice
    file's read offset, recorded with each wake) and `say(line)` (the run's output)."""

    wait_path: Path
    wakes_path: Path
    escalation_path: Path
    now: Callable[[], float]
    busy: Callable[[], bool]
    dispatch: Callable[[str], str]
    details: Callable[[list[str]], dict[str, dict[str, Any]]]
    open_tasks: Callable[[], list[dict[str, Any]]] = list
    wake_ids: Callable[[], set[str]] = set
    wake_states: Callable[[], dict[str, str]] | None = None
    pr_state: Callable[[str], dict[str, Any]] = gh_pr_state
    reviews: Callable[[], list[dict[str, Any]]] = list
    offset: Callable[[], int] = lambda: 0
    say: Callable[[str], None] = print
    watch_s: float = WATCH_S
    pr_poll_s: float = PR_POLL_S
    batch_s: float = BATCH_S
    max_wakes_per_hour: int = MAX_WAKES_PER_HOUR
    asks: Asks | None = None
    unreported: list[dict[str, Any]] = field(default_factory=list)
    news: list[str] = field(default_factory=list)  # what the run's plan has to say (planrun.py): it wakes, and ends no wait
    wake_times: list[float] = field(default_factory=list)
    last_wake_at: float | None = None
    last_wake_id: str | None = None
    capped: bool = False
    _wait_id: str | None = None
    _wait_settled: set[str] = field(default_factory=set)  # the active wait's tasks seen settled since it was set
    _snapshot: dict[str, dict[str, Any]] = field(default_factory=dict)
    _review_seen: dict[str, tuple[Any, ...] | None] = field(default_factory=dict)  # ref -> its newest run at the last look
    _pr_fired: list[str] = field(default_factory=list)
    _pr_broken: dict[str, str] = field(default_factory=dict)  # the wait's PRs whose reads fail now: ref -> why
    _pr_dead: set[str] = field(default_factory=set)  # refs that can never be read (not owner/repo#n)
    _pr_fails: dict[str, int] = field(default_factory=dict)  # failed reads in a row, per ref
    _pr_notes: list[tuple[str, str]] = field(default_factory=list)  # (ref, broke / readable again), for the next wake
    _unsure: _Sent | None = None  # a send that failed or timed out: cabal may have it (issue 121)
    _unlogged: list[dict[str, Any]] = field(default_factory=list)  # wake rows the log file didn't take yet
    _told: list[dict[str, Any]] = field(default_factory=list)  # wake rows whose task has not been seen to end
    _failed: list[dict[str, Any]] = field(default_factory=list)  # wake rows to repeat: they ended in WAKE_LOST
    _log_failed: bool = False
    _ended_wait: str | None = None  # a fired wait whose file couldn't be removed
    _next_pr_poll: float = 0.0
    _next_step: float = 0.0
    _started_at: float | None = None

    def load(self) -> int:
        """Restore the wakes of an earlier `ergon run` of this run: their times (for the cap and the
        batch), the last one's notice offset, which the caller gives its notice reader so settles
        reported then are not reported again, and the settles that wake carried past its list cap (behind
        that offset, so read from the row). A wake that failed and that no later one repeated is restored
        to go again, and one not seen to end is watched (issue 39); a row with no `told` is from before that
        and counts as reported. Returns the offset (0 with no wake)."""
        wakes = read_wakes(self.wakes_path)
        self.wake_times = [float(w["at"]) for w in wakes]
        if wakes:
            self.last_wake_at, self.last_wake_id = float(wakes[-1]["at"]), wakes[-1].get("task_id")
            carried = _settle_rows(wakes[-1].get("carried"))
            self.unreported = carried + self.unreported
            ends = read_wake_ends(self.wakes_path)
            repeated = {str(t) for w in wakes for t in w.get("again") or []}
            for w in reversed(wakes):  # newest first: each failed one's settles go in front of the later ones
                tid = str(w.get("task_id"))
                if "told" not in w or tid in repeated:
                    continue
                row = {**w, "told": _settle_rows(w["told"])}
                if ends.get(tid) in WAKE_LOST:
                    self._failed.insert(0, row)
                    self.unreported = row["told"] + self.unreported
                    log.info("wake: %s ended %s before the restart; it goes again", tid, ends[tid])
                elif tid not in ends:
                    self._told.insert(0, row)
            if carried:
                log.info("wake: %d settle(s) carried by the last wake restored", len(carried))
            off = wakes[-1].get("notices_offset")
            return int(off) if isinstance(off, int) and off >= 0 else 0
        return 0

    def add(self, notices: list[dict[str, Any]]) -> None:
        """Settle notices the loop read (the root's are not given): kept for the next wake's text."""
        for n in notices:
            if n.get("task_id") and str(n.get("state")) in SETTLE_STATES:
                self.unreported.append({"task_id": str(n["task_id"]), "state": str(n["state"]), "at": n.get("at")})
                log.debug("wake: settle %s %s recorded for the next wake", n["task_id"], n["state"])

    def _check_wakes(self) -> None:
        """See how the wakes sent so far ended. One that failed, was cancelled or was rejected told the
        primus nothing for sure, so what it carried goes back to be told again (issue 39)."""
        if self.wake_states is None or not self._told:
            return
        try:
            states = self.wake_states()
        except Exception as e:  # noqa: BLE001 -- can't tell: look again at the next step
            log.debug("wake: couldn't read how the last wakes ended (%s)", e)
            return
        lost = []
        for row in list(self._told):
            tid = str(row["task_id"])
            state = states.get(tid)
            if state not in WAKE_LOST and state not in WAKE_READ:
                continue
            self._told.remove(row)
            self._unlogged.append({"wake": tid, "ended": state})
            if state in WAKE_LOST:
                lost.append(row)
                log.warning("wake: task %s ended %s; what it told the primus goes again (%d settle(s))",
                            tid, state, len(row["told"]))
                self.say(f"ergon: the primus's wake {tid} ended {state}; the next wake repeats what it said")
        self._failed += lost
        self.unreported = [s for row in lost for s in row["told"]] + self.unreported

    def active(self) -> bool:
        """Is something left that will wake the primus? An active wait, a failed wake to repeat, or settles
        waiting for the backstop. A capped waker wakes nobody, so it is never active, and a fired wait whose file couldn't
        be removed is over."""
        if self.capped:
            return False
        wait = read_wait(self.wait_path)
        return (bool(self.unreported) or bool(self.news) or bool(self._failed) or (wait is not None and wait["id"] != self._ended_wait)
                or (self.asks is not None and bool(self.asks.open())))

    def _reasons(self, wait: dict[str, Any] | None, now: float) -> tuple[list[str], bool]:
        """(why to wake now, whether it is the wait that fired)."""
        if wait is None:
            if self._started_at is None:
                self._started_at = now
            since = self.last_wake_at if self.last_wake_at is not None else self._started_at
            if self.unreported and now - since >= self.batch_s:
                return [f"{len(self.unreported)}{NO_WAIT}"], False
            if self.unreported:
                log.debug("wake: %d settle(s) and no wait; the batch is due in %.0fs",
                          len(self.unreported), self.batch_s - (now - since))
            return [], False
        if wait["id"] != self._wait_id:
            log.debug("wake: a new wait %s (tasks %s, prs %s, until %s)", wait["id"], wait.get("tasks"),
                      wait.get("prs"), wait.get("until"))
            self._wait_id, self._snapshot, self._pr_fired, self._next_pr_poll = wait["id"], {}, [], 0.0
            self._review_seen = {}
            # A wait set again on a ref that still can't be read must not hear it again (issue 140).
            kept = {str(p) for p in wait.get("prs") or []}
            self._pr_broken = {r: w for r, w in self._pr_broken.items() if r in kept}
            self._pr_fails = {r: n for r, n in self._pr_fails.items() if r in kept}
            self._pr_dead &= kept
            self._pr_notes = [(r, n) for r, n in self._pr_notes if r in kept]
            self._wait_settled = self._settled_since(wait)
        # A settle stays counted for this wait after a wake that did not fire it (an answered question, say)
        # clears `unreported` (issue 122).
        wanted = {str(t) for t in wait.get("tasks") or []}
        self._wait_settled |= {s["task_id"] for s in self.unreported if s["task_id"] in wanted}
        reasons = task_reasons(wait, self._wait_settled)
        prs = [str(p) for p in wait.get("prs") or []]
        if prs and not self._pr_fired and now >= self._next_pr_poll:
            self._next_pr_poll = now + self.pr_poll_s
            for i, ref in enumerate(prs):
                if ref in self._pr_dead:
                    continue
                if self.now() - now >= PR_POLL_BUDGET_S:
                    log.warning("wake: the PR poll ran past %.0fs; %d PR(s) wait for the next poll",
                                PR_POLL_BUDGET_S, len(prs) - i)
                    break
                try:
                    state = self.pr_state(ref)
                except (RuntimeError, ValueError) as e:
                    self._pr_unreadable(ref, e, now)
                    continue
                self._pr_fails.pop(ref, None)
                if self._pr_broken.pop(ref, None) is not None:
                    log.info("wake: %s can be read again", ref)
                    self._pr_notes.append((ref, f"{ref} can be read again; ergon watches it as before"))
                if ref not in self._snapshot:
                    self._snapshot[ref] = state  # the snapshot: taken at the first look after the wait was set
                    log.debug("wake: snapshot of %s: %s", ref, state)
                    # The first look comes a step or more after the wait was set (and after a restart, much
                    # later): a change in between would already be in the snapshot, so it fires here (issue 125).
                    if updated_after(state, wait.get("set_at")):
                        self._pr_fired.append(f"{ref}: changed on GitHub at {state.get('updated')}, after you set "
                                              "the wait (read it to see what changed)")
                else:
                    self._pr_fired += pr_changes(ref, self._snapshot[ref], state)
            self._pr_fired += self._review_ends(prs, wait.get("set_at"))
        reasons += self._pr_fired
        if until_due(wait, now):
            reasons.append(f"your until time {wait.get('until')} came"
                           + "".join(f" ({ref} still can't be read: {why})" for ref, why in self._pr_broken.items()))
        fired = bool(reasons)
        # A PR that breaks or recovers wakes the primus without ending the wait, like an answered question.
        return reasons + [n for _, n in self._pr_notes], fired

    def _review_ends(self, prs: list[str], set_at: Any) -> list[str]:
        """The watched PRs whose cabal review ended since the last look, one line each. Only an approval or
        a request for changes reaches GitHub; a review a pre-pass seat stopped, or one that failed, changes
        nothing there, so the wait would sit until its `until` (issue 28)."""
        try:
            newest = newest_reviews(self.reviews())
        except Exception as e:  # noqa: BLE001 -- GitHub is still watched; look again at the next poll
            log.warning("wake: couldn't read cabal's review runs (%s); will look again", e)
            return []
        out = []
        for ref in prs:
            run = newest.get(ref.lower())
            key = (run.get("id"), run.get("state"), run.get("version")) if run else None
            first = ref not in self._review_seen
            before = self._review_seen.get(ref)
            self._review_seen[ref] = key
            if run is None or run.get("state") not in REVIEW_ENDED:
                continue
            # At the first look, one that ended before the wait was set is what the primus already knew.
            if _ended_after(run, set_at) if first else key != before:
                out.append(review_text(ref, run))
        return out

    def _pr_unreadable(self, ref: str, e: Exception, now: float) -> None:
        """A failed read of a watched PR. The primus hears once when a ref starts failing and once when
        it reads again (issue 140): a failure on every poll would cost a model turn each time, and none at
        all would let a check nobody can make look like a quiet PR."""
        if isinstance(e, ValueError):
            self._pr_dead.add(ref)
            self._pr_broken[ref] = f"{e}; ergon won't look again"
            log.warning("wake: %s can't be read (%s); ergon won't look again", ref, e)
            self._pr_notes.append((ref, f"{ref} can't be read ({e}); ergon won't look at it again while you watch it"))
            return
        if ref in self._pr_broken:
            log.debug("wake: %s still can't be read (%s)", ref, e)
            return
        self._pr_fails[ref] = self._pr_fails.get(ref, 0) + 1
        if self._pr_fails[ref] < PR_FAILS_TO_REPORT:  # one stray 502 is not worth two model turns
            log.warning("wake: couldn't read %s (%s); will look again", ref, e)
            return
        since = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")
        self._pr_broken[ref] = f"since {since}: {e}"
        log.warning("wake: couldn't read %s %d times in a row (%s); telling the primus", ref, self._pr_fails[ref], e)
        self._pr_notes.append((ref, f"couldn't read {ref} ({e}); ergon keeps looking and says when it can read "
                                    "it again"))

    def _settled_since(self, wait: dict[str, Any]) -> set[str]:
        """The wait's tasks that earlier wakes reported after the wait was set: a restarted `ergon run`
        has lost its memory of them, and their notices are behind the recorded offset."""
        wanted = {str(t) for t in wait.get("tasks") or []}
        set_at = wait.get("set_at")
        if not wanted or not isinstance(set_at, (int, float)):
            return set()
        out = {str(t) for w in read_wakes(self.wakes_path) if w["at"] >= set_at
               for t in w.get("settles") or [] if str(t) in wanted}
        if out:
            log.debug("wake: wait %s: %s settled before this look, reported by earlier wakes", wait["id"], sorted(out))
        return out

    def step(self) -> str | None:
        """One decision. Returns the wake task's id when a wake was sent. Call it every pass: it does
        its work at most every `watch_s`."""
        now = self.now()
        if now < self._next_step:
            return None
        self._next_step = now + self.watch_s
        self._check_wakes()
        if self._unlogged:
            self._log_wakes(now)
        if self._unsure is not None:
            landed = self._landed(self._unsure)
            if landed:
                return self._commit(self._unsure, landed)
            if landed is not None:
                log.info("wake: the send that failed never reached cabal; it may go again")
                self._unsure = None
        wait = read_wait(self.wait_path)
        if wait is not None and wait["id"] == self._ended_wait:
            self._end_wait(wait["id"])
            wait = None
        reasons, fired = self._reasons(wait, now)
        ask_events: list[AskEvent] = []
        if self.asks is not None:
            try:
                ask_events = self.asks.step(now)
            except Exception:  # noqa: BLE001 -- a bad question file must not stop the waits
                log.exception("ask: the step failed; trying again at the next one")
        if self._failed and wait is None:
            reasons = []  # only "N settle(s) and you set no wait": the repeat below lists them
        news = list(self.news)
        reasons += news + [e.reason for e in ask_events]
        repeat = list(self._failed)
        if repeat and (reasons or now - (self.last_wake_at or 0.0) >= self.batch_s):
            told = [str(r) for row in repeat for r in row.get("reasons") or []]
            if wait is None and any(r.endswith(NO_WAIT) for r in told):  # count the settles that came since too
                told = [f"{len(self.unreported)}{NO_WAIT}"] + [r for r in told if not r.endswith(NO_WAIT)]
            reasons = list(dict.fromkeys(told + reasons))
        if not reasons:
            log.debug("wake: nothing fired (wait %s, %d unreported settle(s))",
                      (wait or {}).get("id"), len(self.unreported))
            return None
        if self._unsure is not None:  # a second send could be a duplicate: hold until cabal can say
            log.warning("wake: held, can't tell whether the last send reached cabal: %s", "; ".join(reasons))
            return None
        if self.capped:
            log.debug("wake: held (capped): %s", "; ".join(reasons))
            return None
        try:
            if self.busy():
                log.debug("wake: held, the primus is running: %s", "; ".join(reasons))
                return None
        except Exception as e:  # noqa: BLE001 -- can't tell: hold, never wake on a guess
            log.debug("wake: held, couldn't tell whether the primus runs (%s)", e)
            return None
        recent = [t for t in self.wake_times if now - t < HOUR_S]
        if len(recent) >= self.max_wakes_per_hour:
            self.capped = True
            why = (f"the primus was woken {len(recent)} times in the last hour (the cap is "
                   f"{self.max_wakes_per_hour}); ergon stopped waking it. It would have been woken for: "
                   + "; ".join(reasons))
            log.error("WAKE CAP: %s", why)
            self.say(f"ergon: ESCALATION: {why} (written to {self.escalation_path})")
            try:
                write_escalation(self.escalation_path, why, now)
            except OSError as e:
                log.error("couldn't write the escalation file %s (%s)", self.escalation_path, e)
            if self.asks is not None:
                self.asks.escalate(why)
            return None
        # At most LIST_MAX settles go in one wake; the rest stay unreported for the next (issue 129: the
        # inbox is capped too, and its `since` mark moves past them once this wake settles).
        ids = list(dict.fromkeys(s["task_id"] for s in self.unreported))[:LIST_MAX]
        carried = len(dict.fromkeys(s["task_id"] for s in self.unreported)) - len(ids)
        try:
            info = self.details(ids) if ids else {}
        except Exception as e:  # noqa: BLE001 -- the wake still goes, without replies
            log.warning("wake: couldn't read the settled tasks' replies (%s)", e)
            info = {}
        latest: dict[str, dict[str, Any]] = {}
        listed = set(ids)
        for s in self.unreported:
            if s["task_id"] in listed:
                latest[s["task_id"]] = {**s, **info.get(s["task_id"], {})}
        open_asks = self.asks.open_after(ask_events) if self.asks is not None else []
        try:
            still_open = self.open_tasks()
        except Exception as e:  # noqa: BLE001 -- the wake still goes, without the open tasks
            log.warning("wake: couldn't list the run's open tasks (%s)", e)
            still_open = []
        standing = wait is not None and not fired
        again = [str(row["task_id"]) for row in repeat]
        # A wait set since the failed wake is the newer word; else the failed wake's note is given back again.
        note = wait.get("note") if wait else next((row["note"] for row in reversed(repeat) if row.get("note")), None)
        text = wake_text(reasons, list(latest.values()), note, open_asks, carried, still_open, standing, again)
        try:
            before = self.wake_ids()
        except Exception as e:  # noqa: BLE001 -- a send that then timed out could not be told from one that never left
            log.warning("wake: held, couldn't read the primus's tasks before the send (%s)", e)
            return None
        # `offset` is the reader's position, already past the settles carried over the list cap, so the row
        # keeps those settles itself: a restarted run restores them in `load` (issue 129).
        sent = _Sent(at=now, reasons=reasons, settles=[s for s in self.unreported if s["task_id"] in listed],
                     carry=[s for s in self.unreported if s["task_id"] not in listed], notes=list(self._pr_notes),
                     ask_events=ask_events, wait_id=wait["id"] if fired and wait else None, offset=self.offset(),
                     before=before, note=note, again=again, news=news)
        try:
            task_id = self.dispatch(text)
        except Exception as e:  # noqa: BLE001 -- cabal may have taken it all the same (a timeout, say): look first
            log.warning("wake: the send failed (%s); looking whether cabal has it", e)
            self._unsure = sent
            landed = self._landed(sent)
            # Not there yet proves nothing this soon: the next step looks again before it sends.
            return self._commit(sent, landed) if landed else None
        return self._commit(sent, task_id)

    def _landed(self, sent: _Sent) -> str | None:
        """The task of a send that failed, "" when cabal has none, None when cabal can't say. In a
        run started since issue 116 only ergon sends the primus tasks under the root (the ledger refuses one
        to itself), and nothing else is sent while a send is unsure, so a primus task that was not there
        before the send is that wake. In an older run cabal's own notice wakes and the primus's self-timers
        land there too, and one that appears during a failed send is taken for the wake."""
        try:
            new = sorted(self.wake_ids() - sent.before)
        except Exception as e:  # noqa: BLE001 -- can't tell: the caller holds
            log.warning("wake: couldn't read the primus's tasks (%s)", e)
            return None
        if len(new) > 1:
            log.warning("wake: %d new primus tasks since the send (%s); taking the first as the wake", len(new), new)
        return new[0] if new else ""

    def _commit(self, sent: _Sent, task_id: str) -> str:
        """The wake reached cabal. Memory moves first and the files after, each on its own: a failed write
        must not send the wake again or hide it from the cap (issue 121)."""
        self._unsure = None
        self.wake_times.append(sent.at)
        self.last_wake_at, self.last_wake_id = sent.at, task_id
        # By identity: a settle of the same task that came after the send is still to report.
        told = {id(s) for s in sent.settles}
        self.unreported = [s for s in self.unreported if id(s) not in told]
        self._pr_notes = [n for n in self._pr_notes if n not in sent.notes]
        self.news = [n for n in self.news if n not in sent.news]
        if sent.wait_id is not None and self._wait_id == sent.wait_id:
            self._wait_id, self._snapshot, self._pr_fired, self._wait_settled = None, {}, [], set()
        self._failed = [row for row in self._failed if str(row["task_id"]) not in sent.again]
        ids = list(dict.fromkeys(s["task_id"] for s in sent.settles))
        log.info("woke the primus with task %s: %s (%d settle(s))", task_id, "; ".join(sent.reasons), len(ids))
        self.say(f"ergon: woke the primus with task {task_id}: {'; '.join(sent.reasons)}")
        if sent.carry:
            log.info("wake: %d settle(s) past the list cap carried into the next wake", len(sent.carry))
        row = {"at": sent.at, "task_id": task_id, "reasons": sent.reasons, "wait_id": sent.wait_id,
               "settles": ids, "told": sent.settles, "note": sent.note, "again": sent.again,
               "carried": sent.carry, "notices_offset": sent.offset}
        self._unlogged.append(row)
        if self.wake_states is not None:
            self._told.append(row)
        self._log_wakes(sent.at)
        if self.asks is not None and sent.ask_events:
            self.asks.close(sent.ask_events, sent.at)
        if sent.wait_id is not None:
            self._end_wait(sent.wait_id)
        return task_id

    def _log_wakes(self, now: float) -> None:
        """Write the wake rows not in the log yet, oldest first; what fails stays for the next step. The
        operator is told once per outage: until it ends, a restarted run would forget these wakes."""
        while self._unlogged:
            try:
                append_line(self.wakes_path, self._unlogged[0])
            except OSError as e:
                log.error("couldn't write the wake log %s (%s); will try again", self.wakes_path, e)
                if not self._log_failed:
                    self._log_failed = True
                    why = (f"ergon can't write its wake log {self.wakes_path} ({e}). Wakes go on and the cap still counts "
                           "them, but an `ergon run` restarted before this is fixed would repeat what they reported")
                    self.say(f"ergon: ESCALATION: {why}")
                    try:
                        write_escalation(self.escalation_path, why, now)
                    except OSError as e2:
                        log.error("couldn't write the escalation file %s (%s)", self.escalation_path, e2)
                    if self.asks is not None:
                        self.asks.escalate(why)
                return
            self._unlogged.pop(0)
        self._log_failed = False

    def _end_wait(self, wait_id: str) -> None:
        """Remove a fired wait's file. If that fails, the wait is ended in memory and the next step tries again."""
        try:
            clear_wait(self.wait_path, wait_id)
            self._ended_wait = None
        except OSError as e:
            log.error("couldn't remove the fired wait %s (%s); ignoring it", self.wait_path, e)
            self._ended_wait = wait_id
