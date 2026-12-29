"""The primus seat's tools: a stdio MCP server, a thin client over cabal (ergon issue 48).

Started as `python -m ergon.ledger_mcp` by the primus agent's bundle. It keeps no
store: every answer is read from cabal, so a primus (or this process) that dies
loses nothing. The configuration comes from the environment, never from tool
arguments the model controls:

    ERGON_CABAL_URL       cabal's base URL
    ERGON_LEDGER_TOKEN    a cabal token with operator scope (the admin task list needs it)
    ERGON_RUN_ID          the run's id; every task this server dispatches carries it as the
                          `ergon_run` label, a filter for `cbl tasks`. It decides nothing: cabal
                          keeps the label only in what the agent returns, so a task that failed or
                          was cut off by a restart never has it
    ERGON_PRIMUS          the primus agent's name in cabal. `create_task` refuses a task to it: the
                          primus waits with `wait_for`, and only `ergon run` wakes it (issue 116)
    ERGON_ROOT_TASK       the run's root task id. Every task this server dispatches is put under
                          it in cabal's task tree (`cabal_parent_task`, cabal 0.7.0, ergon issue
                          109), so the meter charges it to the run's budget and the tree's open
                          list (`GET /admin/tasks/<root>/tree`) shows it while it is open. `finish`
                          reports it, and `inbox` leaves the root out of its "since" marks (the root
                          is a task on the primus too, and settling it must not hide the run's
                          results). It wins
                          over the file below when both are set. A wrong id starts fine, but
                          `inbox` then counts the root as a wake, and once the root has
                          settled its time becomes the "since" mark and hides earlier results
    ERGON_ROOT_TASK_FILE  a file holding the root task id, for a fresh run: cabal picks the id
                          after the primus starts, so ergon writes it here (runs/<id>.root,
                          mode 600) once dispatched. It is read lazily, each time `finish` or
                          `inbox` (or a dispatch) needs the root, never at startup. A missing or empty
                          file means the root is not dispatched yet, and the tool says so. Neither
                          the file's contents nor the token is ever logged or echoed in errors.
                          One of ERGON_ROOT_TASK and ERGON_ROOT_TASK_FILE must be set, or the
                          server refuses to start
    ERGON_FINISH_FILE     optional: where `finish` records the end of the run (runs/<id>.finish,
                          mode 600), written atomically before the tool returns. `ergon run`
                          follows that file: the run ends when it exists and the primus has
                          stopped. Unset, `finish` records nothing and says so. `brief` reads the
                          run's brief from the file beside it, runs/<run id>.brief (written by
                          `ergon run`, mode 600), so it needs no variable of its own; `wait_for`
                          writes runs/<run id>.waits beside it the same way.

Waiting is code, not model (issue 116). Every task `create_task` sends subscribes cabal's command target
`cabal:command/ergon-run` (the `[notify.commands]` entry `ergon run` writes), so a settle appends a line
to runs/<run id>.notices and starts no model. The primus says what it waits for with `wait_for` (task
settles, pull request changes and the end of their reviews, a ceiling time) and ends its turn; `ergon run`'s
loop watches the notices, GitHub, cabal's reviews and the clock, and wakes the primus with one task that says what changed.

The run's budget is not this server's: `ergon run` puts it on the root (`cabal_root_budget`) and
cabal's meter refuses model calls once the tree's measured spend reaches it. A task's own `budget`
is only a label (`ergon_budget`); nothing here adds them up (ergon issue 109).

Which tasks are the run's comes from cabal's tree alone: every task under the root, in any state
(`GET /admin/tasks/<root>/tree?all=true`, `descendants`, cabal 0.7.1). The primus's own ended turns
(ergon's wakes, and the notice wakes and self-timers of runs before issue 116, which cabal also files
under the root) are left out of the task list
`inbox` and `finish` show.
    ERGON_PRIMUS_SUB      optional: the subject cabal records as the caller of this server's
                          dispatches, which is the subject of ERGON_LEDGER_TOKEN (cabal 0.6.1
                          core/broker/router.py:952, `caller_agent=payload.get("sub")`). Unset,
                          it is read from the token's payload (a JWT; no verification, it is our
                          own token); a token that is not a JWT with a `sub` needs this variable
    ERGON_CONSULT_TIMEOUT_S  optional: how long `consult` waits for a curator, default 300

The MCP wire is the stdio transport's newline-delimited JSON-RPC, written here by
hand (initialize, ping, tools/list, tools/call). That avoids the `mcp` package,
which kobo holds below 2 (ergon issue 34; daedalus's pi extra wants 2.2 or later):
ergon takes no `mcp` dependency at all.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import tomllib
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .asks import (
    append_line,
    iso,
    open_questions,
    read_deadline_s,
    read_max_open,
    same_question,
)
from .cabal_client import Cabal, CabalError
from .plans import (
    NEEDS,
    checks_file_for,
    plan_file_for,
    proposed,
    proposed_file_for,
    read_checks,
    read_job,
)
from .scrub import scrub

PROTOCOL_VERSION = "2025-03-26"
A2A_HEADERS = {"A2A-Version": "1.0"}
SETTLED = frozenset({"completed", "failed", "canceled", "rejected", "input-required"})
TERMINAL = frozenset({"completed", "failed", "canceled", "rejected"})
#: A primus turn that ended so may not have read its inbox (issue 39; waits.WAKE_LOST is the same).
LOST = frozenset({"failed", "canceled", "rejected"})
#: States after which a task does nothing more without its caller. `submitted`, `working` and a
#: scheduled task (cabal's GetTask says `submitted`) are the open ones.
STOPPED = SETTLED | {"auth-required"}
#: A conversation row's states (cabal's own words, as the tree route gives them) in which a task has not ended.
OPEN_ROW_STATES = frozenset({"submitted", "working", "scheduled"})
STATE_NAMES = {
    "TASK_STATE_SUBMITTED": "submitted",
    "TASK_STATE_WORKING": "working",
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_INPUT_REQUIRED": "input-required",
    "TASK_STATE_REJECTED": "rejected",
    "TASK_STATE_AUTH_REQUIRED": "auth-required",
}
REPLY_MAX = 4000
REVIEW_REPLY_MAX = 12000  # a review seat's reply in `review`: its findings go to a worker, so cut later
CONSULT_WHY_MAX = 1000  # what a curator that ended without an answer said, in `consult`
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
LIST_LIMIT = 200
#: The `[notify.commands]` entry `ergon run` writes into identity.toml (run.NOTIFY_NAME is this name).
NOTIFY_COMMAND = "ergon-run"
PR_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}#[0-9]{1,9}$")
WAIT_MAX_TASKS = 50
WAIT_MAX_PRS = 20
NOTE_MAX = 4000
QUESTION_MAX = 4000
FOR_WHOM_MAX = 200
INBOX_MAX = 50  # items one inbox call returns
INBOX_REPLY_CHARS = 300
FINISH_LIST_MAX = 20  # open tasks a refused finish names (the rest are counted)
ID_PREFIX_MIN = 6  # the shortest prefix of a task id `outcome` takes
ID_CANDIDATES = 10  # candidates an ambiguous prefix lists
ASK_NEXT = ("Carry on: ergon delivers the question and wakes you when it is answered, or when its deadline "
            "passes with no answer, whatever else you wait for. Use wait_for for anything else. Open questions "
            "are listed in each wake; do not ask the same question again.")
SELF_WAIT = ("use wait_for: name the tasks or pull requests you wait for and an until time, then end your "
             "turn; ergon wakes you with what changed")


class ToolError(Exception):
    """A refusal or failure to show the model as the tool's error text."""


def _token_claims(token: str) -> dict[str, Any]:
    """A JWT's payload, read without verifying it (it is this server's own token); {} if unreadable."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def token_subject(token: str) -> str | None:
    """The token's `sub`, or None. This is what cabal records as the caller of a dispatch made with it."""
    sub = _token_claims(token).get("sub")
    return sub if isinstance(sub, str) and sub else None


def _token_subject(token: str) -> str:
    """The `sub` claim of a JWT, read without verifying it (it is this server's own token).

    cabal records the token's subject as the caller of everything dispatched with it, so this
    is the value `/admin/conversations?caller=` must be given to find this server's tasks. The
    token's text is never put in the error."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        sub = claims["sub"]
    except (IndexError, ValueError, KeyError, TypeError):
        sub = None
    if not isinstance(sub, str) or not sub:
        raise ToolError("ERGON_LEDGER_TOKEN is not a JWT with a subject; set ERGON_PRIMUS_SUB to its subject")
    return sub


@dataclass(frozen=True)
class Config:
    url: str
    token: str
    run_id: str
    primus: str
    root_task: str = ""
    root_task_file: str = ""
    finish_file: str = ""
    dispatcher_sub: str = ""  # what cabal records as `caller` of this server's dispatches
    consult_timeout_s: float = 300.0
    poll_s: float = 2.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = os.environ if env is None else env
        missing = [
            k for k in ("ERGON_CABAL_URL", "ERGON_LEDGER_TOKEN", "ERGON_RUN_ID", "ERGON_PRIMUS")
            if not e.get(k)
        ]
        if not e.get("ERGON_ROOT_TASK") and not e.get("ERGON_ROOT_TASK_FILE"):
            missing.append("ERGON_ROOT_TASK (or ERGON_ROOT_TASK_FILE)")
        if missing:
            raise ToolError("missing environment: " + ", ".join(missing))
        return cls(
            url=e["ERGON_CABAL_URL"].rstrip("/"),
            token=e["ERGON_LEDGER_TOKEN"],
            run_id=e["ERGON_RUN_ID"],
            primus=e["ERGON_PRIMUS"],
            root_task=e.get("ERGON_ROOT_TASK") or "",
            root_task_file=e.get("ERGON_ROOT_TASK_FILE") or "",
            finish_file=e.get("ERGON_FINISH_FILE") or "",
            dispatcher_sub=e.get("ERGON_PRIMUS_SUB") or _token_subject(e["ERGON_LEDGER_TOKEN"]),
            consult_timeout_s=float(e.get("ERGON_CONSULT_TIMEOUT_S") or 300),
        )

    def root(self) -> str:
        """The root task id: ERGON_ROOT_TASK if set, else the file's first line, read now.

        A missing, unreadable or empty file means the root is not dispatched yet; that is
        refused plainly, and nothing read from the file is put in a log or an error."""
        if self.root_task:
            return self.root_task
        try:
            with open(self.root_task_file, encoding="utf-8") as f:
                text = f.read(4096).strip()
        except (OSError, UnicodeDecodeError):
            text = ""
        if not text:
            raise ToolError(
                "the root task is not dispatched yet (ERGON_ROOT_TASK_FILE is missing or empty); try again shortly"
            )
        return text.splitlines()[0].strip()


def _state(task: dict[str, Any]) -> str:
    raw = ((task.get("status") or {}).get("state")) or ""
    return STATE_NAMES.get(raw, raw or "unknown")


def _reply(task: dict[str, Any], limit: int = REPLY_MAX) -> str:
    """The text of the task's status message, cut to `limit`."""
    parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
    text = "\n".join(str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text"))
    return text if len(text) <= limit else text[:limit] + "...[cut]"


def when(value: Any) -> datetime:
    """A cabal timestamp as an aware UTC datetime (naive ones are UTC); the epoch if unreadable."""
    try:
        d = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.fromtimestamp(0, UTC)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _write_atomic(path: str, text: str, what: str) -> None:
    """`text` at `path`, where ergon reads it: a `.tmp` beside it at mode 600 (fchmod, so a `.tmp` left
    by a crash keeps no older mode), then `os.replace`. A ToolError naming `what` if it fails."""
    tmp = path + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = -1
                f.write(text)
        finally:
            if fd != -1:
                os.close(fd)
        os.replace(tmp, path)
    except OSError as exc:
        raise ToolError(f"could not record {what} ({exc.__class__.__name__})") from exc


class Ledger:
    """The tools, as methods; each reads cabal afresh."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._cabal = Cabal(cfg.url, cfg.token)

    # -- cabal ------------------------------------------------------------------

    def _call(self, method: str, path: str, *, body: Any = None, headers: dict[str, str] | None = None) -> Any:
        """One HTTP call to cabal through the shared client (cabal_client.py). Returns the decoded
        JSON; raises ToolError carrying the status on a refusal."""
        try:
            return self._cabal.call(method, path, body=body, headers=headers)
        except CabalError as exc:
            raise ToolError(str(exc)) from exc

    def _admin(self, path: str, **params: Any) -> dict[str, Any]:
        if params:
            path += "?" + urllib.parse.urlencode(params)
        out = self._call("GET", path)
        return out if isinstance(out, dict) else {}

    def _a2a(self, target: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": f"req-{uuid.uuid4().hex[:8]}", "method": method, "params": params}
        reply = self._call("POST", f"/agents/{target}/a2a", body=body, headers=A2A_HEADERS)
        if not isinstance(reply, dict):
            raise ToolError(f"cabal {method} on {target}: no result")
        if "error" in reply:
            err = reply["error"] or {}
            raise ToolError(f"cabal {method} on {target}: {err.get('message', 'error')} ({err.get('code', 0)})")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ToolError(f"cabal {method} on {target}: no result")
        return result

    def _get_task(self, target: str, task_id: str) -> dict[str, Any]:
        return self._a2a(target, "GetTask", {"id": task_id})

    def _target_of(self, task_id: str) -> str:
        if not TASK_ID_RE.match(task_id):
            raise ToolError("task_id is not a task id")
        conv = self._admin(f"/admin/conversations/{task_id}").get("conversation") or {}
        target = conv.get("target_agent")
        if not target:
            raise ToolError(f"no task {task_id}")
        return str(target)

    def _resolve_target(self, agent_or_group: str) -> tuple[str, dict[str, Any]]:
        """(the agent to send through, extra metadata): a group goes through its first
        member with `cabal_group`, as `cbl dispatch group:<name>` does."""
        if agent_or_group.startswith("group:"):
            group = agent_or_group[len("group:"):]
            members = (self._admin("/admin/groups").get("groups") or {}).get(group)
            if not members:
                raise ToolError(f"no group {group!r}")
            return str(members[0]), {"cabal_group": group}
        if not NAME_RE.match(agent_or_group):
            raise ToolError("agent_or_group is not an agent name or group:<name>")
        return agent_or_group, {}

    def _send(self, target: str, text: str, metadata: dict[str, Any], notify: bool) -> dict[str, Any]:
        configuration: dict[str, Any] = {"returnImmediately": True}
        if notify:
            # What `cbl dispatch --notify command:ergon-run` sends (cabal routes/a2a_v1.py), as `ergon run`
            # subscribes the root: on settle cabal runs the command, which appends the task id and state
            # to runs/<id>.notices. No model runs; `ergon run` decides whether to wake the primus (issue 116).
            configuration["taskPushNotificationConfig"] = {
                "url": f"cabal:command/{NOTIFY_COMMAND}",
                "token": self.cfg.run_id,
            }
        message = {
            "messageId": f"m-{uuid.uuid4().hex[:12]}",
            "role": "ROLE_USER",
            # Its own conversation per task (issue 106): cabal caps delegations at 40 per
            # conversation, for good, so one context for the whole run stops it at 40 tasks.
            "contextId": f"{self.cfg.run_id}-{uuid.uuid4().hex[:12]}",
            "parts": [{"text": text}],
        }
        result = self._a2a(
            target, "SendMessage",
            {"message": message, "configuration": configuration, "metadata": metadata},
        )
        task = result.get("task")
        if not isinstance(task, dict) or not task.get("id"):
            raise ToolError("cabal returned no task")
        return task

    # -- the run's tasks, from cabal -----------------------------------------------

    def _members(self, root: str | None) -> dict[str, dict[str, Any]]:
        """Every task under the root as cabal's tree has it (`GET /admin/tasks/<root>/tree?all=true`,
        cabal 0.7.1): task id -> its `descendants` row (`agent`, `state`, `updated_at`), in any state,
        at any depth. The `open` rows are added too, in case a task opened between the two lists.
        {} when the root is not dispatched yet. Nothing here reads a task's metadata: cabal keeps no
        `ergon_run` for a task that failed or was cut off by a restart."""
        if not root:
            return {}
        body = self._admin(f"/admin/tasks/{urllib.parse.quote(root, safe='')}/tree", all="true")
        out: dict[str, dict[str, Any]] = {}
        for r in [*(body.get("descendants") or []), *(body.get("open") or [])]:
            if isinstance(r, dict) and r.get("task_id") and str(r["task_id"]) not in out:
                out[str(r["task_id"])] = r
        return out

    def _run_tasks(self) -> list[dict[str, Any]]:
        """Every task of this run, oldest settle first: the tasks under the root in cabal's tree, in
        any state, less the primus's own turns once they have ended. cabal files each notice wake under
        the root too, with the operator as its caller like a self-timer, so a wake can't be told from a
        timer by its caller; an ended task on the primus is a turn the primus ran itself, and its result
        reached it in the notice that woke it. One still open on the primus (a scheduled timer) is
        listed. Each member's GetTask gives its state and reply. Empty before the root is dispatched
        (nothing can be dispatched then)."""
        try:
            root = self.cfg.root()
        except ToolError:
            return []
        members = self._members(root)
        out = []
        for task_id, row in members.items():
            target = row.get("agent")
            if not target or task_id == root:
                continue
            if target == self.cfg.primus and row.get("state") not in OPEN_ROW_STATES:
                continue
            try:
                task = self._get_task(str(target), task_id)
            except ToolError:
                continue  # one task that cannot be read does not hide the others
            out.append({
                "task_id": task_id, "target": str(target), "state": _state(task),
                "updated_at": row.get("updated_at"), "reply": _reply(task),
            })
        out.sort(key=lambda t: when(t["updated_at"]))
        return out

    def _in_run(self, task_id: str) -> tuple[str, dict[str, Any]]:
        target = self._target_of(task_id)
        try:
            root = self.cfg.root()
        except ToolError:
            root = None
        if task_id not in self._members(root):
            raise ToolError(f"task {task_id} is not in this run")
        return target, self._get_task(target, task_id)

    # -- plans (issue 121) --------------------------------------------------------

    def _record_path(self) -> Path | None:
        """The run's record, whose neighbours hold what the run is for and what it proposed."""
        if not self.cfg.finish_file:
            return None
        return Path(self.cfg.finish_file).with_name(f"{self.cfg.run_id}.json")

    def _job(self) -> dict[str, Any]:
        """What the run is for: `{"mode": "new"}` for one that writes a plan, `{"mode": "run", "plan": <id>}` for
        one that works through it, {} for an ordinary run."""
        record = self._record_path()
        try:
            return (read_job(plan_file_for(record)) if record else None) or {}
        except (OSError, ValueError) as exc:
            raise ToolError(f"can't tell what this run is for ({exc}); ask the operator") from exc

    def _proposed(self) -> list[str]:
        record = self._record_path()
        return proposed(proposed_file_for(record)) if record else []

    def _work(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        try:
            out = self._cabal.call(method, f"/work{path}", body=body)
        except CabalError as exc:
            # A cabal with no such route says only "Not Found"; one that has it names the id.
            if exc.status == 404 and str(exc).endswith("Not Found"):
                raise ToolError(NEEDS) from exc
            raise ToolError(str(exc)) from exc
        return (out.get("plan") or {}) if isinstance(out, dict) else {}

    def propose_plan(self, title: str, goal: str, issues: list[dict[str, Any]],
                     replaces: str | None = None) -> dict[str, Any]:
        earlier = self._proposed()
        if self._job().get("mode") == "new" and earlier and replaces is None:
            raise ToolError(f"this run already proposed plan {earlier[-1]}; to change it, send the whole plan again "
                            "with replaces set to that id")
        body: dict[str, Any] = {"title": title, "goal": goal, "issues": issues, "agent": self.cfg.primus}
        if replaces is not None:
            body["replaces"] = replaces
        plan = self._work("POST", "/plans", body)
        record = self._record_path()
        if record is not None:
            try:
                append_line(proposed_file_for(record), {"plan": plan["id"], "at": iso(time.time())})
            except OSError as exc:
                raise ToolError(f"plan {plan['id']} is stored, but ergon couldn't note it ({exc.__class__.__name__}); "
                                "put the id in your summary") from exc
        return {
            "plan_id": plan["id"], "state": plan["state"],
            "issues": [{"position": i["position"], "id": i["id"], "title": i["title"]} for i in plan["issues"]],
            "next": "A person reads this plan and approves it or doesn't. You can't, and nothing in it starts "
                    "before that. Put the plan id in your summary.",
        }

    def _plan(self) -> dict[str, Any]:
        """The plan this run works through, or the one it proposed, read now."""
        job, mine = self._job(), self._proposed()
        plan_id = job.get("plan") or (mine[-1] if mine else None)
        if not plan_id:
            raise ToolError("this run has no plan")
        return self._work("GET", f"/plans/{urllib.parse.quote(str(plan_id), safe='')}")

    def _issue(self, plan: dict[str, Any], issue: Any) -> dict[str, Any]:
        """An issue of the plan, by its number in the plan or its id."""
        found = next((i for i in plan["issues"] if str(issue).strip() in (str(i["position"]), i["id"])), None)
        if found is None:
            raise ToolError(f"the plan has no issue {issue!r}; it has 1 to {len(plan['issues'])}")
        return found

    def _run_issue(self, issue: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        if self._job().get("mode") != "run":
            raise ToolError("this run doesn't work through a plan, so it has no issues")
        plan = self._plan()
        return plan, self._issue(plan, issue)

    def plan(self, issue: str | None = None) -> dict[str, Any]:
        plan = self._plan()
        number = {i["id"]: i["position"] for i in plan["issues"]}
        if issue is not None:
            return self._issue(plan, issue)
        fields = ("position", "id", "title", "state", "ready", "next", "files", "repo", "branch", "pr", "failed_tries",
                  "blocked_reason", "done_kind", "done_check")
        return {
            **{k: plan[k] for k in ("id", "title", "goal", "state", "paused_reason")},
            "issues": [{**{k: i[k] for k in fields}, "needs": [number.get(n, n) for n in i["needs"]]} for i in plan["issues"]],
        }

    def record_pr(self, issue: str, pr: int, branch: str | None = None) -> dict[str, Any]:
        if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
            raise ToolError("pr is the pull request's number")
        _, row = self._run_issue(issue)
        body = {"pr": pr, "agent": self.cfg.primus, **({"branch": branch} if branch else {})}
        after = self._issue(self._work("POST", f"/issues/{row['id']}/pr", body), row["id"])
        return {"issue": after["position"], "state": after["state"], "repo": after["repo"], "pr": after["pr"], "next": after["next"]}

    def block_issue(self, issue: str, reason: str, for_whom: str | None = None) -> dict[str, Any]:
        _, row = self._run_issue(issue)
        body = {"reason": reason, "agent": self.cfg.primus, **({"on": for_whom} if for_whom else {})}
        after = self._issue(self._work("POST", f"/issues/{row['id']}/block", body), row["id"])
        return {"issue": after["position"], "state": after["state"], "next": after["next"]}

    def run_check(self, issue: str) -> dict[str, Any]:
        _, row = self._run_issue(issue)
        if row["done_kind"] != "check":
            raise ToolError(f"issue {row['position']} is done when its pull request merges; it has no check")
        if row["state"] not in ("open", "in_review"):
            raise ToolError(f"issue {row['position']} is {row['state']}; its check runs once its work is handed in")
        record = self._record_path()
        assert record is not None  # the job file is beside it
        path = checks_file_for(record)
        if not any(c["issue"] == row["id"] for c in read_checks(path)):
            append_line(path, {"id": uuid.uuid4().hex[:12], "issue": row["id"], "at": iso(time.time())})
        return {"issue": row["position"], "check": row["done_check"],
                "next": "ergon runs it on the default branch and wakes you with the result. Call wait_for with an until "
                        "time and end your turn."}

    # -- tools ------------------------------------------------------------------

    def _check_not_before(self, value: Any) -> str:
        """`not_before` as the ISO 8601 text cabal takes (`cabal_not_before`), or a ToolError.

        It needs a UTC offset (cabal refuses a naive time: the server's zone is not the caller's)
        and must fall before this token expires: cabal refuses a start at or after the token's
        `exp` (routes/a2a_v1.py), and a task that cannot start under the caller's authority is
        refused here, never moved earlier. A time already past starts the task now, as in cabal."""
        return self._check_time(value, "not_before")[0]

    def _check_time(self, value: Any, name: str) -> tuple[str, datetime]:
        """(the text, the aware datetime) of an ISO 8601 time with a UTC offset that falls before this
        run's login expires; a ToolError naming `name` otherwise. Never moved."""
        if not isinstance(value, str) or not value.strip():
            raise ToolError(f"{name} must be an ISO 8601 time with a UTC offset, such as 2026-12-08T17:00:00-05:00")
        try:
            at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ToolError(f"{name} is not an ISO 8601 time; use one with a UTC offset, such as 2026-12-08T17:00:00-05:00") from exc
        if at.tzinfo is None:
            raise ToolError(f"{name} has no UTC offset; write it like 2026-12-08T17:00:00-05:00 or ...Z")
        exp = _token_claims(self.cfg.token).get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and at.timestamp() >= exp:
            latest = datetime.fromtimestamp(exp, UTC).isoformat()
            raise ToolError(
                f"{name} {at.astimezone(UTC).isoformat()} is after this run's login expires ({latest}); "
                "choose an earlier time, or finish and let the operator start a new run. It was not moved."
            )
        return value.strip(), at

    def create_task(self, agent_or_group: str, brief: str, budget: int | None = None,
                    not_before: str | None = None, issue: str | None = None) -> dict[str, Any]:
        if not isinstance(brief, str) or not brief.strip():
            raise ToolError("brief is empty")
        if agent_or_group == self.cfg.primus:
            # A task to itself is a self-timer (with not_before) or a wake with no reason (without):
            # both are model turns that only ask "has anything changed?" (issue 116). Nothing is sent.
            if not_before is not None:
                raise ToolError(f"a task to yourself ({self.cfg.primus}) with not_before is refused: {SELF_WAIT}")
            raise ToolError(f"a task to yourself ({self.cfg.primus}) is refused: it would wake you with no reason; {SELF_WAIT}")
        not_before_text = None if not_before is None else self._check_not_before(not_before)
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0):
            raise ToolError("budget must be a positive integer")
        # No sum of allowances against the run's budget (issue 109): cabal's meter holds the run to
        # its budget by measured spend, charged to the root. `budget` is this task's own label.
        root = self.cfg.root()  # refused plainly if the root is not dispatched yet: no task outside the tree
        target, extra = self._resolve_target(agent_or_group)
        if target == self.cfg.primus:
            # A group led by the primus sends through the primus: the same self-wake by another name.
            raise ToolError(f"{agent_or_group} sends through you ({self.cfg.primus}), so it is refused: {SELF_WAIT}")
        metadata: dict[str, Any] = {"ergon_run": self.cfg.run_id, "ergon_kind": "task",
                                    "cabal_parent_task": root, **extra}
        if budget is not None:
            metadata["ergon_budget"] = budget
        if not_before_text is not None:
            metadata["cabal_not_before"] = not_before_text
        if issue is not None:
            plan, row = self._run_issue(issue)
            # The dispatch claims the issue: cabal refuses it if the issue can't start or someone else has it.
            metadata["cabal_work_issue"] = row["id"]
            brief = issue_brief(plan, row, brief)
        task = self._send(target, brief, metadata, notify=True)
        out = {"task_id": task["id"], "state": _state(task)}
        if not_before_text is not None:
            out["not_before"] = not_before_text
        return out

    def _full_id(self, task_id: str) -> str:
        """`task_id` itself if it is a task of this run, else the one task of the run it is a prefix of
        (at least ID_PREFIX_MIN characters). An ambiguous prefix is a ToolError listing candidates; no
        match leaves the id for `_in_run` to refuse as before."""
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            raise ToolError("task_id is not a task id")
        try:
            root = self.cfg.root()
        except ToolError:
            return task_id
        members = self._members(root)
        if task_id in members:
            return task_id
        hits = sorted(t for t in members if t.startswith(task_id) and t != root)
        if not hits:
            return task_id
        if len(task_id) < ID_PREFIX_MIN:
            raise ToolError(f"{task_id!r} is too short to be a task id prefix: give at least {ID_PREFIX_MIN} characters")
        if len(hits) > 1:
            more = f" and {len(hits) - ID_CANDIDATES} more" if len(hits) > ID_CANDIDATES else ""
            raise ToolError(f"{task_id!r} is the start of {len(hits)} tasks of this run: "
                            + ", ".join(hits[:ID_CANDIDATES]) + more + "; give more of the id")
        return hits[0]

    def outcome(self, task_id: str) -> dict[str, Any]:
        """A task's state and whole reply (cut at REPLY_MAX). `task_id` may be a unique prefix of at
        least ID_PREFIX_MIN characters; the answer carries the full id."""
        full = self._full_id(task_id)
        _, task = self._in_run(full)
        return {"task_id": full, "state": _state(task), "reply": _reply(task)}

    def review(self, pr: str) -> dict[str, Any]:
        """cabal's newest review run of a pull request, with each seat's reply (issue 28). A review stopped by
        a pre-pass seat never reaches GitHub, so this is the only place the primus can read why."""
        if not isinstance(pr, str) or not PR_RE.match(pr):
            raise ToolError(f"{pr!r} is not a pull request; write it as owner/repo#123")
        runs = self._admin("/reviews", limit=LIST_LIMIT).get("runs") or []
        run = next((r for r in runs if isinstance(r, dict) and f"{r.get('repo')}#{r.get('pr')}".lower() == pr.lower()), None)
        if run is None:
            return {"pr": pr, "state": None, "next": "cabal has no review of this pull request among its latest "
                                                     f"{LIST_LIMIT}. One starts when the review label is put on it."}
        seats = []
        for step in run.get("steps") or []:
            outcome = step.get("outcome") if isinstance(step.get("outcome"), dict) else {}
            seat = {"seat": step.get("seat"), "state": step.get("state"),
                    **{k: outcome[k] for k in ("wrong", "risky", "verdict") if outcome.get(k) is not None}}
            if outcome.get("last_error"):
                seat["error"] = scrub(str(outcome["last_error"]))[:INBOX_REPLY_CHARS]
            if step.get("task_id"):
                try:
                    task_id = str(step["task_id"])
                    seat["reply"] = _reply(self._get_task(self._target_of(task_id), task_id), REVIEW_REPLY_MAX)
                except ToolError as exc:
                    seat["reply"] = f"(unreadable: {exc})"
            seats.append(seat)
        return {"pr": pr, "state": run.get("state"), "reason": scrub(str(run.get("reason") or "")), "round": run.get("round"),
                "sha": run.get("sha"), "updated_at": run.get("updated_at"), "seats": seats}

    def inbox(self) -> dict[str, Any]:
        """The run's tasks that settled since the previous wake began, plus any still
        `input-required`, oldest first.

        "Since" is read from cabal: the latest start (`created_at`) among the settled tasks on
        the primus other than the root (each wake is a task on the primus), so the server
        holds nothing. A wake that failed, was cancelled or was rejected doesn't count: the primus may never have
        read what it listed (issue 39). It is the previous wake's start, not its end, so a result that settled
        during that wake, after its `inbox` call, is still listed in the next wake. The price
        is that an item can appear twice (in the wake it settled in, if the call came later,
        and in the next); the task id is the primus's dedupe key, and a repeat call in the
        same wake returns the same items."""
        root = self.cfg.root()
        wakes = self._admin("/admin/conversations", target=self.cfg.primus, limit=LIST_LIMIT).get("conversations") or []
        marks = [
            when(w.get("created_at")) for w in wakes
            if w.get("task_id") != root and w.get("state") in SETTLED - LOST and w.get("created_at")
        ]
        since = max(marks) if marks else None
        items = [
            {"task_id": t["task_id"], "target": t["target"], "state": t["state"], "reply": t["reply"][:INBOX_REPLY_CHARS],
             "reply_chars": len(t["reply"]), "updated_at": t["updated_at"]}
            for t in self._run_tasks()
            if t["state"] in SETTLED
            and (t["state"] == "input-required" or since is None or when(t["updated_at"]) > since)
        ]
        out: dict[str, Any] = {"items": items[:INBOX_MAX]}
        if len(items) > INBOX_MAX:
            out["more"] = len(items) - INBOX_MAX
        return out

    def answer(self, task_id: str, text: str) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text is empty")
        target, _ = self._in_run(task_id)
        message = {
            "messageId": f"m-{uuid.uuid4().hex[:12]}",
            "role": "ROLE_USER",
            "taskId": task_id,
            "parts": [{"text": text}],
        }
        result = self._a2a(target, "SendMessage", {"message": message})
        return {"task_id": task_id, "state": _state(result.get("task") or {})}

    def ask(self, question: str, for_whom: str) -> dict[str, Any]:
        """Ask the operator (or `for_whom`) a question and carry on (issue 116, part 2). It appends the
        question to runs/<run id>.asks; `ergon run` delivers it through the set's ask_command, reminds
        at half its deadline, and wakes the primus when it is answered (`ergon answer`) or the deadline
        passes. The deadline is the set's ask_deadline_h (runs/<run id>.askconf), never past the login's
        expiry. A question that matches one still open (ignoring case and whitespace) is not asked again:
        that one's id comes back. Past the set's ask_max_open open questions, a new one is refused."""
        if not isinstance(question, str) or not question.strip():
            raise ToolError("question is empty")
        if len(question) > QUESTION_MAX:
            raise ToolError(f"question is longer than {QUESTION_MAX} characters")
        if not isinstance(for_whom, str) or not for_whom.strip():
            raise ToolError("for_whom is empty")
        text, whom = question.strip(), for_whom.strip()[:FOR_WHOM_MAX]
        path = self._run_file(".asks", "questions")
        still_open = open_questions(path)
        for q in still_open:
            if same_question(q.text, text):
                return {"question_id": q.id, "deadline": q.deadline_iso, "already_asked": True,
                        "next": f"This question is already open as {q.id}; nothing new was asked. {ASK_NEXT}"}
        cap = read_max_open(self._run_file(".askconf", "questions"))
        if len(still_open) >= cap:
            ids = ", ".join(q.id for q in still_open)
            raise ToolError(f"{len(still_open)} questions are already open (the cap is {cap}): {ids}. Nothing was asked; "
                            "wait for their answers, or carry on without one. ergon tells the operator when the cap is reached.")
        now = time.time()
        deadline = now + read_deadline_s(self._run_file(".askconf", "questions"))
        exp = _token_claims(self.cfg.token).get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            deadline = min(deadline, float(exp))
        if deadline <= now:
            raise ToolError("this run's login has expired, so a question could not be answered in time; "
                            "finish and let the operator start a new run")
        qid = f"q-{uuid.uuid4().hex[:8]}"
        try:
            append_line(path, {"id": qid, "event": "asked", "text": text, "for_whom": whom, "at": now,
                               "deadline": deadline})
        except OSError as exc:
            raise ToolError(f"could not record the question ({exc.__class__.__name__})") from exc
        return {"question_id": qid, "deadline": iso(deadline), "next": ASK_NEXT}

    def _run_file(self, suffix: str, what: str) -> str:
        """runs/<run id><suffix>, beside ERGON_FINISH_FILE; a ToolError when the run has no finish file."""
        if not self.cfg.finish_file:
            raise ToolError(f"this run has no finish file, so ergon keeps no run directory for {what}")
        return os.path.join(os.path.dirname(self.cfg.finish_file), f"{self.cfg.run_id}{suffix}")

    def wait_for(self, until: str, tasks: list[str] | None = None, mode: str = "any",
                 prs: list[str] | None = None, note: str = "") -> dict[str, Any]:
        """Declare what the primus waits for, then it ends its turn (issue 116). ergon's run loop
        (code, no model) watches the run's settle notices, the pull requests, cabal's reviews of them and the clock, and wakes
        the primus once when the wait fires; the wait is then cleared. A new call replaces the active
        wait. Written atomically to runs/<run id>.waits, one JSON line.

        A task already settled when the wait is set counts toward it at once (its state is read from
        cabal now); a wait already met is refused, since the answer is readable now with `outcome`.
        The pull requests' snapshot (head, review decision, labels, state) is taken by `ergon run`,
        which owns `gh`, at its first look after the wait is written; if GitHub shows the pull request
        updated after the wait was set but before that look, the wait fires then (issue 125). It also
        fires when cabal's newest review of one of them ends (issue 28); `review` reads it.
        PR 2 seam: `answer` (wake on the operator's or the legatus's answer) joins these fields."""
        until_text, until_at = self._check_time(until, "until")
        if until_at <= datetime.now(UTC):
            raise ToolError("until is already past; give a time later than now")
        if mode not in ("any", "all"):
            raise ToolError("mode must be 'any' (wake when one task settles) or 'all' (when every one has)")
        tasks = list(tasks or [])
        prs = list(prs or [])
        if not isinstance(note, str):
            raise ToolError("note must be text")
        if len(note) > NOTE_MAX:
            raise ToolError(f"note is longer than {NOTE_MAX} characters")
        if len(tasks) > WAIT_MAX_TASKS or len(prs) > WAIT_MAX_PRS:
            raise ToolError(f"a wait takes at most {WAIT_MAX_TASKS} tasks and {WAIT_MAX_PRS} pull requests")
        for pr in prs:
            if not isinstance(pr, str) or not PR_RE.match(pr):
                raise ToolError(f"{pr!r} is not a pull request; write it as owner/repo#123")
        settled: dict[str, str] = {}
        if tasks:
            for task_id in tasks:
                if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
                    raise ToolError(f"{task_id!r} is not a task id")
            members = self._members(self.cfg.root())
            for task_id in tasks:
                row = members.get(task_id)
                if row is None:
                    raise ToolError(f"task {task_id} is not in this run")
                state = _state(self._get_task(str(row.get("agent")), task_id))
                if state in SETTLED:
                    settled[task_id] = state
            met = (mode == "any" and settled) or (mode == "all" and len(settled) == len(set(tasks)))
            if met:
                done = ", ".join(f"{t} {s}" for t, s in settled.items())
                raise ToolError(f"nothing to wait for: already settled: {done}. Read them with outcome; no wait was set")
        path = self._run_file(".waits", "waits")
        now = datetime.now(UTC)
        wait = {
            "id": uuid.uuid4().hex[:12], "set_at": now.timestamp(), "set_at_iso": now.isoformat(),
            "tasks": tasks, "mode": mode, "settled": sorted(settled), "prs": prs,
            "until": until_text, "until_ts": until_at.timestamp(), "note": note,
        }
        _write_atomic(path, json.dumps(wait) + "\n", "the wait")
        watching = []
        if tasks:
            watching.append(f"{mode} of {len(tasks)} task(s)")
        if prs:
            watching.append(f"{len(prs)} pull request(s)")
        watching.append(f"the clock until {until_text}")
        return {
            "wait_id": wait["id"], "until": until_text, "already_settled": sorted(settled),
            "next": ("Wait set (it replaces any earlier one): " + ", ".join(watching) + ". End your turn now. ergon wakes "
                     "you once, when this fires, with what changed and every task that settled since your last wake; "
                     "nothing runs until then. The wait is cleared when it fires, so call wait_for again before you end "
                     "a later turn."),
        }

    def _write_finish(self, summary: str) -> None:
        """The run's end, where ergon reads it: a `.tmp` beside the file at mode 600 (fchmod, so a
        `.tmp` left by a crash keeps no older mode), then `os.replace`. Returns only once the file
        is in place. A second call overwrites."""
        try:
            _write_atomic(self.cfg.finish_file, summary, "the finish")
        except ToolError as exc:
            raise ToolError(f"{exc}; the run is not finished") from exc

    def _open_tasks(self, root: str) -> list[dict[str, Any]]:
        """The run's tasks not ended, from cabal's tree alone: a task whose own record can't be read is
        still listed. The calling wake is itself a task on the primus and is `working`; it is not
        something left open. A task waiting for an answer isn't open: it does nothing more by itself."""
        return [{"task_id": tid, "target": str(row.get("agent") or ""), "state": str(row.get("state"))}
                for tid, row in self._members(root).items()
                if tid != root and row.get("state") in OPEN_ROW_STATES
                and not (row.get("agent") == self.cfg.primus and row.get("state") == "working")]

    def finish(self, summary: str, force: bool = False) -> dict[str, Any]:
        """End the run. Final: ergon ends the run once this turn has stopped and nothing else of
        the primus is running, and there is no call to withdraw it. Works from any wake. With a task of
        the run still open, or when cabal can't say, nothing is recorded and the call is refused, unless
        `force` says to abandon that work (issue 35)."""
        if not isinstance(summary, str) or not summary.strip():
            raise ToolError("summary is empty")
        if not isinstance(force, bool):
            raise ToolError("force must be true or false")
        root = self.cfg.root()
        if not self.cfg.finish_file:
            return {
                "recorded": False,
                "root_task": root,
                "next": "This run has no finish file, so nothing was recorded. End your turn with the summary as your whole reply.",
            }
        unknown = ""
        try:
            open_tasks = self._open_tasks(root)
        except ToolError as exc:
            open_tasks, unknown = [], str(exc)
        if not force and unknown:
            raise ToolError(f"cabal could not say whether tasks of the run are still open ({unknown}). Nothing was recorded "
                            "and the run goes on. Call finish again; only if it keeps failing, call it with force true, "
                            "which stops whatever is still running.")
        if not force and open_tasks:
            listed = ", ".join(f"{t['task_id']} on {t['target'] or '?'} ({t['state']})" for t in open_tasks[:FINISH_LIST_MAX])
            more = f" and {len(open_tasks) - FINISH_LIST_MAX} more" if len(open_tasks) > FINISH_LIST_MAX else ""
            raise ToolError(f"{len(open_tasks)} task(s) of the run are still open: {listed}{more}. Nothing was recorded and the "
                            "run goes on. Call wait_for with those tasks and end your turn, then finish once they have "
                            "settled. To abandon that work instead, say so in the summary and call finish with force "
                            "true: open tasks get up to 60 seconds, then are stopped, and what they had not done is lost.")
        if self._job().get("mode") == "run" and not force:
            self._refuse_to_leave_work()
        planning = self._job().get("mode") == "new"
        if planning and not force and not self._proposed():
            raise ToolError("this run is for writing a plan and none was proposed. Nothing was recorded. Call propose_plan "
                            "first; if there is nothing to plan, say why in the summary and call finish with force true.")
        self._write_finish(summary)
        out: dict[str, Any] = {"recorded": True, "root_task": root, "open_tasks": open_tasks}
        if open_tasks:
            out["next"] = (
                f"The run is finished and this cannot be undone. {len(open_tasks)} task(s) of the run are still open "
                "(submitted, working or scheduled). Once your turn ends, ergon stops waiting: it drains for up to 60 seconds, then "
                "stops the agents, and what is not done by then is lost. End your turn now with the summary as your whole reply."
            )
        elif unknown:
            out["next"] = ("The run is finished and this cannot be undone. cabal could not say whether tasks of the run "
                           "are still open. End your turn now with the summary as your whole reply.")
        else:
            out["next"] = "The run is finished and this cannot be undone. End your turn now with the summary as your whole reply."
        if self._job().get("mode") == "run":
            out["next"] += " If every issue is done, ergon now runs the done-check; if not, the next run carries on."
        elif not planning:
            out["next"] += " ergon now runs the done-check, which is in the brief tool."
        return out

    def _refuse_to_leave_work(self) -> None:
        """A run of a plan ends when the primus can do nothing more: the rest waits for a person or a review."""
        record = self._record_path()
        if record and read_checks(checks_file_for(record)):
            raise ToolError("a check you asked for hasn't finished. Nothing was recorded. Wait for its result with wait_for.")
        plan = self._plan()
        yours = [f"issue {i['position']}: {i['next']['why']}" for i in plan["issues"] if (i["next"] or {}).get("who") == "lead"]
        if yours:
            raise ToolError(f"these are still yours to act on: {'; '.join(yours)}. Nothing was recorded. To leave them for "
                            "the next run, say so in the summary and call finish with force true.")

    def brief(self) -> dict[str, Any]:
        """The run's brief as `ergon run` dispatched it, and its done-check. A wake after the first
        carries only its own text; this is where the brief and the done-check are. Read from
        runs/<run id>.brief beside ERGON_FINISH_FILE (so a resume reads the same file), never from
        cabal. The file's text and the done-check are not secret; the token is not involved."""
        if not self.cfg.finish_file:
            raise ToolError("this run has no finish file, so ergon kept no brief where this server can read it")
        path = os.path.join(os.path.dirname(self.cfg.finish_file), f"{self.cfg.run_id}.brief")
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            raise ToolError("the brief file is missing (runs/<run id>.brief); ask the operator to run `ergon run` again "
                            "with the same brief, which writes it back") from None
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolError(f"could not read the brief ({exc.__class__.__name__})") from exc
        lines = text.split("\n")
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "+++"), None) if lines[0].rstrip() == "+++" else None
        if end is None:
            raise ToolError("the brief file has no TOML header between `+++` lines; ask the operator to run `ergon run` again")
        try:
            head = tomllib.loads("\n".join(lines[1:end]))
        except tomllib.TOMLDecodeError:
            raise ToolError("the brief file's header is not valid TOML") from None
        done = head.get("done")
        if not isinstance(done, dict) or not isinstance(done.get("check"), str) or not isinstance(done.get("repo"), str):
            raise ToolError("the brief file's header has no [done] repo and check")
        return {
            "run_id": self.cfg.run_id,
            "done": {"repo": done["repo"], "check": done["check"]},
            "brief": "\n".join(lines[end + 1:]).strip("\n"),
            "next": "The done-check is what ends the run well: ergon runs it after you call finish. Call this tool again "
                    "at the start of each wake. To wait for work, call wait_for (the tasks or pull requests you wait "
                    "for, an until time and a note to yourself carrying the key points of this brief and where you "
                    "stand), then end your turn: ergon wakes you with what changed. Never create tasks to yourself.",
        }

    def consult(self, curator: str, question: str) -> str:
        if not isinstance(curator, str) or not NAME_RE.match(curator):
            return "no knowledge: not a curator name"
        if not isinstance(question, str) or not question.strip():
            return "no knowledge: empty question"
        try:
            task = self._send(curator, question, {"ergon_run": self.cfg.run_id, "ergon_kind": "consult",
                                                  "cabal_parent_task": self.cfg.root()}, notify=False)
            deadline = time.monotonic() + self.cfg.consult_timeout_s
            while True:
                got = self._get_task(curator, task["id"])
                state = _state(got)
                if state == "completed":
                    return _reply(got) or "no knowledge: the curator answered nothing"
                if state in TERMINAL or state == "input-required":
                    why = _reply(got, CONSULT_WHY_MAX)  # a call the agent refused must not read as an empty store (issue 32)
                    return f"no knowledge: {curator} ended {state}" + (f": {why}" if why else "")
                if time.monotonic() >= deadline:
                    return f"no knowledge: {curator} did not answer in time"
                time.sleep(self.cfg.poll_s)
        except ToolError as exc:
            return f"no knowledge: {exc}"


def issue_brief(plan: dict[str, Any], issue: dict[str, Any], notes: str) -> str:
    """The text a worker gets for an issue. It is the text the person approved, word for word, and the primus's
    notes come after it under their own heading, so a worker can tell the two apart."""
    def bullets(items: list[str]) -> str:
        return "\n".join(f"- {i}" for i in items)

    parts = [
        f"# {issue['title']}",
        f"This is issue {issue['position']} of the plan \"{plan['title']}\". A person approved the text down to \"How this "
        "task goes\". Do what it says and nothing more. If it is wrong, or can't be done as written, stop and say so with "
        "`STATUS: blocked`: don't work around it.",
        f"## The goal of the whole plan\n\n{plan['goal']}",
        f"## The work\n\n{issue['brief']}",
        "## What must be true at the end\n\n" + bullets(
            [f"{a['id']}: {a['text']} (checked by: {a['verify']})" for a in issue["acceptance"]]),
    ]
    if issue["non_goals"]:
        parts.append("## What not to do\n\n" + bullets(issue["non_goals"]))
    if issue["files"]:
        parts.append("## The files this issue owns\n\n" + bullets(issue["files"]) + "\n\nOther issues own other files. If you "
                     "have to change one that isn't listed, say which and why in your reply.")
    if issue["done_check"]:
        parts.append(f"## When it is done\n\nThis command exits 0 on the default branch:\n\n    {issue['done_check']}")
    how = []
    if issue["done_kind"] == "pr_merged":
        how.append(f"Open a pull request in {issue['repo']} from your branch when the work is ready, and give its number in "
                   "your last line. The issue is done when it merges; you don't merge it.")
    if issue["failed_tries"] >= 2:
        how.append("This is the last try before a person is asked. Start again from the default branch, on a branch with a new "
                   "name, and don't build on the earlier work: it may be what is wrong.")
    elif issue["branch"]:
        pr = f" (pull request {issue['pr']})" if issue["pr"] else ""
        how.append(f"Continue branch {issue['branch']}{pr}.")
    if issue["failures"]:
        how.append("Earlier tries failed:\n" + bullets(issue["failures"]))
    parts.append("## How this task goes\n\n" + "\n\n".join([*how, f"Notes from the primus:\n\n{notes}"]))
    return "\n\n".join(parts)


# -- the MCP wire ------------------------------------------------------------------

def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_S = {"type": "string"}
_SS = {"type": "array", "items": _S}
_ISSUE = _schema({
    "key": {**_S, "description": "a short name other issues use in needs"},
    "title": _S,
    "brief": {**_S, "description": "the context and the work: what exists now and where, what to change, decisions already made"},
    "acceptance": {"type": "array", "description": "what must be true, each with how someone checks it; cabal numbers them",
                   "items": _schema({"text": _S, "verify": {**_S, "description": "the test, command or look that shows it"}}, ["text", "verify"])},
    "non_goals": {**_SS, "description": "what a worker might be tempted to do and must not"},
    "files": {**_SS, "description": "the files this issue creates or changes, from the repo's root; it owns them"},
    "needs": {**_SS, "description": "keys of issues in this plan, or ids of issues in others, that must be done first"},
    "repo": {**_S, "description": "owner/name; required for pr_merged"},
    "done_kind": {**_S, "enum": ["pr_merged", "check"]},
    "done_check": {**_S, "description": "for check only: the exact command ergon runs on the default branch; exit 0 is done"},
}, ["key", "title", "brief", "acceptance", "done_kind"])
_TOOLS: list[dict[str, Any]] = [
    {"name": "create_task", "description": "Dispatch a brief to an agent or group:<name>, detached. Returns the task id. When it settles, ergon records it (no model runs) and reports it in your next wake; to be woken by it, name it in wait_for. budget is this task's allowance, a label: the run as a whole is held to its budget by cabal's meter, by measured spend, and a run whose budget is spent has its model calls refused. not_before (ISO 8601 with a UTC offset, e.g. 2026-12-08T17:00:00-05:00) holds the task until then (a build window, say); a held task counts as open, so the run waits for it. Refused if it is after this run's login expires. A task to yourself, or to a group whose first member is you, is refused, with or without not_before: to wait, use wait_for. In a run of a plan, issue (its number or id) starts that issue: the worker gets the approved text of the issue with your brief after it as notes, and it is refused if the issue can't start now or another task has it.",
     "inputSchema": _schema({"agent_or_group": _S, "brief": _S, "budget": {"type": "integer"}, "not_before": _S, "issue": _S}, ["agent_or_group", "brief"])},
    {"name": "wait_for", "description": "Say what you wait for, then end your turn: nothing runs while you wait, and ergon wakes you once, when the wait fires, with what changed, every task that settled since your last wake, and your note. It fires when the tasks settle (mode any: one of them; all: every one), when a pull request's head commit, review decision, labels or state change from what they are now (a pull request GitHub updated after you set the wait but before ergon first looks at it, which can be minutes or, across a restart, longer, wakes you too, comments included), when cabal's review of a pull request you named ends (stopped, failed, changes, approved, unmerged or canceled; read it with review; one that ended before this call doesn't fire it, so call review first), or at until, whichever comes first. until is required (ISO 8601 with a UTC offset; not after this run's login expires) and is also a plain clock wake. note is your own text, given back in the wake: put the brief's key points and where you stand in it. A new call replaces the earlier wait; a fired wait is cleared, so call it again before you end a later turn. Some wakes don't fire the wait (an answered question, or a watched pull request ergon can't read or can read again): the wake says your wait still stands, so end your turn to keep it. With no wait, a batch of settled tasks still wakes you, at most every few minutes.",
     "inputSchema": _schema({"until": _S, "tasks": {"type": "array", "items": _S}, "mode": {"type": "string", "enum": ["any", "all"]},
                             "prs": {"type": "array", "items": _S, "description": "owner/repo#123"}, "note": _S}, ["until"])},
    {"name": "outcome", "description": "A task's state and whole reply, read from cabal (the inbox cuts replies). task_id may be a unique prefix of at least 6 characters; the answer carries the full id.",
     "inputSchema": _schema({"task_id": _S}, ["task_id"])},
    {"name": "review", "description": "cabal's newest review of a pull request: its state (queued, running, approved, changes, stopped, failed, canceled, merging, merged, unmerged), the reason, the round, the commit it read, and each review seat's state and reply with its findings. A review a seat stopped is not posted on GitHub: read it here. A new round needs a new commit and the review label put back on. state is null when cabal has no review of it.",
     "inputSchema": _schema({"pr": {**_S, "description": "owner/repo#123"}}, ["pr"])},
    {"name": "inbox", "description": "The run's tasks that settled or wait for input since your last wake (one that failed, was cancelled or was rejected doesn't count), oldest first: task_id, target, state, the first 300 characters of the reply, reply_chars (its whole length) and updated_at. At most 50 come back; `more` counts the rest. outcome has a whole reply.",
     "inputSchema": _schema({}, [])},
    {"name": "answer", "description": "Answer a task that stopped input-required; it goes back in the queue.",
     "inputSchema": _schema({"task_id": _S, "text": _S}, ["task_id", "text"])},
    {"name": "ask", "description": "Ask the operator (or whoever for_whom names) a question without stopping. It records the question with a deadline (the set's ask_deadline_h, a day by default, never past this run's login) and returns {question_id, deadline, next}. ergon delivers it (the set's ask_command, then ask_fallback_command), reminds at half the deadline, and wakes you once when it is answered or when the deadline passes with no answer; it does not use your wait_for. Carry on with other work, or wait_for something else. Every wake lists the questions still open: do not ask one again (the same text while open, ignoring case and spacing, returns the same question_id; past the set's ask_max_open open questions, 5 by default, ask is refused). Open questions are withdrawn when the run ends (not when it only pauses to resume). question is at most 4000 characters.",
     "inputSchema": _schema({"question": _S, "for_whom": _S}, ["question", "for_whom"])},
    {"name": "brief", "description": "The run's brief and its done-check ([done] repo and check), and the run id. Call it first in every wake, before you decide anything: a wake after the first carries only its own text, not the brief.",
     "inputSchema": _schema({}, [])},
    {"name": "finish", "description": "End the run. Before you call it, check the work against the done-check in `brief`: ergon runs that check when you finish, and a failing one ends the run failed. This is the only thing that ends it: a turn that merely stops does not. It writes the end where ergon reads it, and ergon finishes once your turn has stopped and none of your other wakes is running. It is final and cannot be withdrawn. While a task of the run is still open (submitted, working or scheduled), or when cabal can't say, it is refused and records nothing; the refusal names the open tasks: wait for them with wait_for, then call it again. force true finishes anyway and abandons that work: open tasks get up to 60 seconds and are then stopped. End your turn with the summary as your whole reply; ergon builds the report from cabal's state, not from your summary.",
     "inputSchema": _schema({"summary": _S, "force": {"type": "boolean"}}, ["summary"])},
    {"name": "consult", "description": "Ask a curator persona; returns its answer, or 'no knowledge: <reason>' (for a consult that failed, with what the curator said).",
     "inputSchema": _schema({"curator": _S, "question": _S}, ["curator", "question"])},
    {"name": "propose_plan", "description": "Store a plan: a goal split into issues that agents work through over as many runs as it takes. It starts nothing. A person reads it and approves it, and you have no tool for that. Once approved its text can't change, so each issue must say everything a worker with no other context needs. cabal refuses a plan with a circle in `needs`, and one where two issues own the same file and neither needs the other, directly or through others; the refusal says which. To change a plan nobody has approved yet, send the whole plan again with `replaces` set to its id.",
     "inputSchema": _schema({"title": _S, "goal": {**_S, "description": "what is true when the plan is done, and why it is wanted"},
                             "issues": {"type": "array", "items": _ISSUE}, "replaces": {**_S, "description": "the id of a proposed plan this one replaces"}},
                            ["title", "goal", "issues"])},
    {"name": "plan", "description": "The plan this run works through (or the one it proposed): the goal, and for each issue its state, whether it is ready to start, who acts next and why, its pull request and what it needs. An issue whose next is lead is yours. With issue (its number or id), everything about that one, its whole text and why earlier tries failed included.",
     "inputSchema": _schema({"issue": _S}, [])},
    {"name": "record_pr", "description": "Note the pull request that holds an issue's work, and its branch. cabal watches it and marks the issue done when it merges. Until you do this, the issue can't be finished.",
     "inputSchema": _schema({"issue": _S, "pr": {"type": "integer", "description": "the pull request's number, in the issue's repo"}, "branch": _S}, ["issue", "pr"])},
    {"name": "run_check", "description": "Have ergon run an issue's check, the exact command a person approved, on the default branch. It returns at once and you are woken with the result; if it passes, the issue is done. Call it when the work is on the default branch: if a pull request holds it, after that merged.",
     "inputSchema": _schema({"issue": _S}, ["issue"])},
    {"name": "block_issue", "description": "Stop an issue until a person acts, for when its text is wrong, a worker says it can't be done as written, or it needs something only a person has. The reason is what they read, so say what you need from them. for_whom names someone other than the operator. Only a person can unblock it.",
     "inputSchema": _schema({"issue": _S, "reason": _S, "for_whom": _S}, ["issue", "reason"])},
]
_ARGS = {t["name"]: (set(t["inputSchema"]["properties"]), set(t["inputSchema"]["required"])) for t in _TOOLS}


def tools_for(cfg: Config) -> list[dict[str, Any]]:
    """The tool list, with the primus's own agent name in create_task's description, so the model
    knows which name the self-dispatch refusal is about (issue 116)."""
    out = [dict(t) for t in _TOOLS]
    for t in out:
        if t["name"] == "create_task":
            t["description"] += (f" Your own agent name is {cfg.primus}; a task to it is refused. "
                                 "Use wait_for, then end your turn.")
    return out


def call_tool(ledger: Ledger, name: str, args: Any) -> tuple[str, bool]:
    """(text, is_error) for one tools/call."""
    if name not in _ARGS:
        return f"unknown tool {name}", True
    if not isinstance(args, dict):
        return "arguments must be an object", True
    allowed, required = _ARGS[name]
    if set(args) - allowed or required - set(args):
        return f"{name} takes {sorted(allowed)}, requires {sorted(required)}", True
    try:
        result = getattr(ledger, name)(**args)
    except ToolError as exc:
        return str(exc), True
    except Exception as exc:  # noqa: BLE001 -- a tool never takes the server down
        return f"{name} failed: {exc.__class__.__name__}", True
    return (result if isinstance(result, str) else json.dumps(result)), False


def handle(ledger: Ledger, msg: Any) -> dict[str, Any] | None:
    """One JSON-RPC message in, the response out (None for a notification)."""
    if not isinstance(msg, dict) or "method" not in msg:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = msg["method"], msg.get("id")
    if mid is None:
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ergon-ledger", "version": "0.1"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools_for(ledger.cfg)}
    elif method == "tools/call":
        text, is_error = call_tool(ledger, str(params.get("name")), params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(ledger: Ledger, stdin: Any = None, stdout: Any = None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            reply = handle(ledger, json.loads(line))
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def main() -> int:
    try:
        cfg = Config.from_env()
    except ToolError as exc:
        print(f"ergon.ledger_mcp: {exc}", file=sys.stderr)
        return 2
    serve(Ledger(cfg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
