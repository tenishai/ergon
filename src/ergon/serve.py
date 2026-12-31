"""`ergon serve`: what the sets this ergon houses are doing, as `GET /work` and as MCP tools at
`/mcp` (ergon issues 48 and 49).

Both doors call `build()`, so the Work page and a chat can't disagree about what is in flight. A
browser at `/work` gets the page (workpage.py); anything that doesn't ask for HTML gets the JSON.
Nothing is cached but GitHub's answers: every request reads the sources afresh.

- cabal (the set's own, with the operator login in the set's cabal home): review runs, running
  tasks, tasks waiting on a question, tasks not started yet (scheduled or submitted: a
  `start_work` task waits there for a free developer), groups, and the state of each recent task `start_work`
  gave that is no longer running or waiting, for `done_today` (those that ended today);
- the set's `serve/work.jsonl`, which `start_work` writes: which tasks it gave, when, and each
  one's title (its brief's first line, cut at TITLE_MAX);
- the plans of that cabal that are open or were done today, with who acts next on each issue (issue 121);
- the seats: pods in the set's namespace when this ergon runs in the cluster beside a rendered set
  (a ServiceAccount that can list pods), else the processes `ergon up` recorded;
- GitHub: a PR's title, state and checks, cached for `GITHUB_CACHE_S` (GITHUB_TOKEN or GH_TOKEN
  if set; without one only public repositories answer).

A source that fails is named in the set's `errors` and its fields come back empty, never stale.

A work item is keyed by its PR (`owner/repo#N`) once cabal has a review run for it. A task with no
review run (a wright coding, or a question) is keyed by its cabal task id: cabal's task rows carry
no PR, so v1 doesn't join a wright's task to the PR it later opens.

The MCP wire is JSON-RPC over HTTP POST, answered as `application/json` (the Streamable HTTP
transport without a stream), written by hand for the reason ledger_mcp.py gives (issue 4).

Two tools write (issue 50): `request_review` and `cancel`. Their limits are held here, from the
set's [serve] table, not left to the chat model: a repo outside `review_repos` is refused, and so
is a review past `max_open_reviews` or `max_reviews_per_day`. Those caps count only reviews
started through this server, which records each run it starts in the set's state dir
(`serve/reviews.jsonl`), because cabal records every request as the operator. `cancel` stops only
a review run or a task in the set's own cabal, for one of the set's agents, or gives up a lost
start_work send (`request:<id>`, below).

Two more write (issue 51): `start_work` sends a brief to one wright (or group of wrights) in
[serve] work_targets as a task of its own, with a token budget at or under max_work_budget that
cabal's meter enforces, so it is refused while the set's meter is off; at most max_open_work of its
tasks are open at once, counted from `serve/work.jsonl`, a send whose reply was lost included. Its
request_id makes a retry find the first task instead of starting a second, and is refused for
different work. A send whose reply was lost is looked up by its contextId; while cabal can't show
its task it holds a place, which `cancel request:<id>` frees. `answer` replies to a task of one of the set's agents that stopped with a question,
not a review seat's, and records who asked in `serve/answers.jsonl`. `setup_status` reads what a
set has and lacks, with the next step for each gap; it never returns a secret, an absolute path or
a source's raw error, only where a secret goes and whether it is there or works.

Security: off loopback the server refuses to start without ERGON_SERVE_TOKEN or a sign-in
(signin.py, ERGON_SERVE_OIDC_ISSUER). With either set, on loopback too, every request but /healthz
and the sign-in pages says who is asking, one of three ways:
- `Authorization: Bearer <ERGON_SERVE_TOKEN>`, which acts as the operator (Claude Code, scripts);
- `Authorization: Bearer <a token from the sign-in's provider>`, made out to one of its audiences
  (chat through Open WebUI);
- the Work page's session cookie, for GET only, so a cross-site POST can't ride on it.
A browser GET to /work that asks for HTML without one is redirected to /work/auth/login instead.
Anyone the provider signs in may do anything for now (Rich, 2026-12-23). A review request that
starts a run records who asked (`by`) in its serve/reviews.jsonl row, and every write logs it. On
loopback with neither, an Authorization header is ignored and a request whose Host or browser
Origin isn't loopback is refused, so a web page can't read it through DNS rebinding. The
cabal operator token is never sent anywhere but cabal.

Paths: `/work` and `/mcp`, and the same under the Work page's prefix for an ingress that routes
only `/work` (kobo owns `/mcp` on bento's host): `/work/api` and `/work/mcp`. The sign-in's own
pages are `/work/auth/login`, `/work/auth/callback` and `/work/auth/logout`.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import work, workpage
from .cabal_client import Cabal, CabalError
from .signin import AUTH_PATHS, CALLBACK_PATH, LOGIN_PATH, LOGOUT_PATH, ProviderError, SignIn, SignInError
from .config import LOOPBACK_HOSTS, ConfigError, Set, is_wright
from .k8s import SEAT_LABEL, SET_LABEL
from .scrub import scrub
from .state import StateDir
from .suite import claude_logged_in

log = logging.getLogger(__name__)

TOKEN_ENV = "ERGON_SERVE_TOKEN"
DEFAULT_LISTEN = "127.0.0.1:8090"
GITHUB_API = "https://api.github.com"
GITHUB_CACHE_S = 60.0
#: PRs asked about at the same time.
GITHUB_AT_ONCE = 8
#: Review runs that ended this long ago are left out (open ones always show).
WINDOW = timedelta(days=7)
PLANS_LIMIT = 50  # of each state
REVIEWS_LIMIT = 100
#: The most of one reply `get_work` returns.
REPLY_MAX = 4000
REASON_MAX = 500
#: The events cabal records for a task that ended without an answer.
FAILED_EVENTS = ("dispatch_failure", "dispatch_interrupted")
TITLE_MAX = 80  # a task's title: its brief's first line, cut
TASK_ENDED = ("completed", "failed", "canceled", "rejected")
#: Given but not started: a group task waits here for a free developer. Read from cabal's whole
#: list of each, never through CHAT_LOOKBACK, so a long wait can't drop one.
TASK_WAITING = ("scheduled", "submitted")
CHAT_LOOKBACK = 50  # the newest start_work tasks given since WINDOW before the start of today, asked about for done_today
MCP_BODY_MAX = 1_000_000
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
#: cabal's caller for the seat tasks a review run dispatches.
REVIEW_CALLER = "cabal:reviews"
#: A review run in one of these states counts against `max_open_reviews`.
OPEN_RUN_STATES = ("queued", "running", "merging")
CANCEL_REASON = "canceled from chat (ergon serve)"
#: A task in one of these states no longer counts against `max_open_work`.
ENDED_STATES = frozenset({"completed", "failed", "canceled", "rejected"})
A2A_HEADERS = {"A2A-Version": "1.0"}
#: A request id: what a client sends again on a retry, so the retry finds the first task.
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
#: A refusal that may still have been acted on: a timeout, and a rate limit.
MAYBE_ACTED = frozenset({408, 429})
BRIEF_MAX = 20_000
ANSWER_MAX = 8_000

GROUPS = ("needs_you", "in_progress", "done_today")


class SourceError(Exception):
    """A source (cabal, GitHub, the seats) couldn't answer; the message names why, never a token.
    `status` is the HTTP status of a refusal, None otherwise."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _when(value: Any) -> datetime | None:
    """A timestamp as an aware UTC datetime (naive ones are UTC), or None."""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _reply_text(result: Any) -> str:
    """The text of an A2A task's status message, as cabal stores a conversation's result."""
    if not isinstance(result, dict):
        return ""
    message = (result.get("status") or {}).get("message") or {}
    if str(message.get("role", "")).lower() in ("role_user", "user"):
        return ""  # a task not yet started still carries the brief it was sent, not a reply
    parts = message.get("parts") or []
    return "\n".join(str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text"))


def _why(body: dict[str, Any]) -> str:
    """Why a task cabal shows as failed did: cabal's own reason, or the last error it recorded for it (a
    seat that couldn't be reached, say), whether or not it replied. With neither, a task that did reply
    gives "", because its reply says why. "" for a task that didn't fail."""
    conv = body.get("conversation") or {}
    if conv.get("state") != "failed":
        return ""
    result = conv.get("result") if isinstance(conv.get("result"), dict) else {}
    said = (result.get("metadata") or {}).get("cabal_reason_message")
    if not said:
        errors = [e for e in body.get("events") or [] if e.get("event_type") in FAILED_EVENTS]
        if errors:
            last = errors[-1]
            said = (last.get("payload") or {}).get("error") or (
                "interrupted by a restart" if last["event_type"] == "dispatch_interrupted" else "")
    return _reason(said) or ("" if _reply_text(result) else "cabal recorded no reason")


def _reason(text: Any) -> str:
    """A reason or an error as it may be shown: secrets out first, so a cut can't leave part of one."""
    return _cut(scrub(str(text or "")).strip(), REASON_MAX)


def _cut(text: str, n: int = REPLY_MAX) -> str:
    return text if len(text) <= n else text[:n] + "...[cut]"


# -- GitHub ---------------------------------------------------------------------------------

class GitHub:
    """A PR's title, state and checks, cached per PR for `ttl` seconds, so a page left open
    doesn't use up the API limit."""

    def __init__(self, api: str = GITHUB_API, token: str | None = None, ttl: float = GITHUB_CACHE_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.api, self.token, self.ttl, self.clock = api.rstrip("/"), token, ttl, clock
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _get(self, path: str) -> Any:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "ergon-serve"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.api + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 -- the configured API
                return json.loads(resp.read(4_000_000))
        except urllib.error.HTTPError as exc:
            raise SourceError(f"GitHub answered {exc.code} to {path}", exc.code) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SourceError(f"GitHub unreachable: {exc.__class__.__name__}") from exc

    def head(self, repo: str, number: int) -> tuple[str, str]:
        """(state, full head sha) of a PR, read afresh: a review names the head it reviews."""
        pull = self._get(f"/repos/{repo}/pulls/{number}")
        state = "merged" if pull.get("merged") else str(pull.get("state", ""))
        return state, str((pull.get("head") or {}).get("sha", ""))

    def pr(self, repo: str, number: int) -> dict[str, Any]:
        key = f"{repo}#{number}"
        with self._lock:
            hit = self._cache.get(key)
            if hit and self.clock() - hit[0] < self.ttl:
                return hit[1]
        pull = self._get(f"/repos/{repo}/pulls/{number}")
        sha = (pull.get("head") or {}).get("sha", "")
        runs = self._get(f"/repos/{repo}/commits/{sha}/check-runs?per_page=100").get("check_runs", []) if sha else []
        checks = {"passed": 0, "failed": 0, "pending": 0}
        for r in runs:
            if r.get("status") != "completed":
                checks["pending"] += 1
            elif r.get("conclusion") in ("success", "neutral", "skipped"):
                checks["passed"] += 1
            else:
                checks["failed"] += 1
        out = {"title": pull.get("title", ""), "url": pull.get("html_url", ""),
               "state": "merged" if pull.get("merged") else pull.get("state", ""),
               "closed_at": pull.get("merged_at") or pull.get("closed_at"),
               "head": sha[:7], "checks": checks}
        with self._lock:
            self._cache[key] = (self.clock(), out)
        return out


# -- the seats ------------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def local_seats(s: Set, state: StateDir) -> list[dict[str, Any]]:
    """The agents `ergon up` started, from their sidecars: running or gone. A process has no
    restart count, so `restarts` is None."""
    agents = {a.name for a in s.agents}
    now = time.time()
    out = []
    for h in state.holders():
        if h.child not in agents:
            continue
        alive = _pid_alive(h.pid)
        out.append({"seat": h.child, "status": "Running" if alive else "Gone", "ready": alive,
                    "restarts": None, "age_s": int(now - h.started_at)})
    return out


class Pods:
    """The set's pods, through the in-cluster Kubernetes API with this pod's ServiceAccount."""

    def __init__(self, sa_dir: Path = SA_DIR, api: str | None = None) -> None:
        self.sa_dir = sa_dir
        host, port = os.environ.get("KUBERNETES_SERVICE_HOST"), os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.api = api or (f"https://{host}:{port}" if host else "")

    def list(self, namespace: str, selector: str) -> list[dict[str, Any]]:
        if not self.api:
            raise SourceError("not running in a cluster (KUBERNETES_SERVICE_HOST is unset)")
        try:
            token = (self.sa_dir / "token").read_text().strip()
        except OSError as exc:
            raise SourceError(f"no ServiceAccount token: {exc.__class__.__name__}") from exc
        ca = self.sa_dir / "ca.crt"
        ctx = ssl.create_default_context(cafile=str(ca)) if ca.exists() else ssl.create_default_context()
        q = urllib.parse.urlencode({"labelSelector": selector})
        req = urllib.request.Request(f"{self.api}/api/v1/namespaces/{namespace}/pods?{q}",
                                     headers={"Authorization": f"Bearer {token}"})
        # Never through HTTPS_PROXY: in a rendered set that is egress-proxy, which refuses
        # cluster addresses, and KUBERNETES_SERVICE_HOST is an IP that NO_PROXY doesn't name.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
        try:
            with opener.open(req, timeout=10) as resp:
                return list(json.loads(resp.read(8_000_000)).get("items", []))
        except urllib.error.HTTPError as exc:
            raise SourceError(f"the Kubernetes API answered {exc.code} listing pods") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SourceError(f"the Kubernetes API is unreachable: {exc.__class__.__name__}") from exc


def pod_seats(s: Set, items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """One row per seat pod, as a workloads page shows it: the waiting reason (CrashLoopBackOff,
    say) wins over the phase."""
    agents = {a.name for a in s.agents}
    out = []
    for pod in items:
        meta = pod.get("metadata") or {}
        seat = (meta.get("labels") or {}).get("app")
        if seat not in agents:
            continue
        statuses = (pod.get("status") or {}).get("containerStatuses") or []
        status = (pod.get("status") or {}).get("phase", "Unknown")
        for c in statuses:
            reason = ((c.get("state") or {}).get("waiting") or {}).get("reason")
            if reason:
                status = reason
                break
        born = _when(meta.get("creationTimestamp"))
        out.append({"seat": seat, "status": status,
                    "ready": bool(statuses) and all(c.get("ready") for c in statuses),
                    "restarts": sum(int(c.get("restartCount") or 0) for c in statuses),
                    "age_s": int((now - born).total_seconds()) if born else None})
    return out


# -- one set --------------------------------------------------------------------------------

@dataclass
class Housed:
    """A set this ergon serves, and where its sources are."""

    set: Set
    state: StateDir
    in_cluster: bool = False
    pods: Pods = field(default_factory=Pods)
    #: Held from a review cap's check to the record of the run it allowed, so two requests at
    #: once can't both pass a cap with one place left.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def review_log(self) -> Path:
        return self.state.root / "serve" / "reviews.jsonl"

    @property
    def answer_log(self) -> Path:
        """The answers `answer` sent, one JSON line each, with who asked."""
        return self.state.root / "serve" / "answers.jsonl"

    @property
    def work_log(self) -> Path:
        """The tasks `start_work` sent, one JSON line each: a line with no task_id is written before
        the send, so a reply lost in between is known about."""
        return self.state.root / "serve" / "work.jsonl"

    def cabal(self) -> Cabal:
        """A client for the set's cabal with the operator login, read afresh each time, since
        `ergon up` replaces it on every start."""
        if self.in_cluster and self.set.deploy:
            url: str | None = f"http://cabal.{self.set.deploy.namespace}.svc.cluster.local:{self.set.cabal_port}"
        else:
            url = work.cabal_url(self.state)
        if url is None:
            raise SourceError(f"{self.set.name} has never been up, so there is no cabal to ask")
        token_file = self.state.cabal_home / "token"
        try:
            token = token_file.read_text().strip()
        except OSError:
            token = ""
        if not token:
            raise SourceError(f"no operator token in {self.set.name}'s cabal home")
        return Cabal(url, token, timeout=10.0)

    def seats(self, now: datetime) -> list[dict[str, Any]]:
        if self.in_cluster and self.set.deploy:
            items = self.pods.list(self.set.deploy.namespace, f"{SET_LABEL}={self.set.name}")
            return pod_seats(self.set, items, now)
        return local_seats(self.set, self.state)


def _seat_line(step: dict[str, Any]) -> dict[str, Any]:
    """A review step as the page shows it: its state and the outcome's counts or verdict."""
    out: dict[str, Any] = {"state": step.get("state")}
    for k, v in (step.get("outcome") or {}).items():
        if k in ("verdict", "wrong", "risky", "confirmed", "consistent"):
            out[k] = v
    return out


def _review_item(run: dict[str, Any]) -> dict[str, Any]:
    steps = run.get("steps") or []
    active = [st.get("seat") for st in steps if st.get("state") == "running"]
    state = run.get("state", "")
    rnd = run.get("round")
    names = {"queued": "in review", "running": "in review", "merging": "merging", "approved": "approved",
             "changes": "changes asked", "stopped": "stopped", "failed": "review failed",
             "merged": "merged", "unmerged": "closed unmerged", "canceled": "canceled"}
    waiting = {"approved": ["your merge"], "failed": ["you: retry or look"],
               "changes": ["the author's fix"], "stopped": ["the author's fix"]}.get(state, [])
    return {
        "key": f"{run['repo']}#{run['pr']}", "kind": "pr", "title": "", "state": names.get(state, state),
        "who": f"{', '.join(active)} (round {rnd})" if active else None,
        "waiting_on": list(waiting), "since": run.get("updated_at"), "github": None,
        "review": {"id": run.get("id"), "round": rnd, "state": state, "sha": str(run.get("sha", ""))[:7],
                   "seats": {st.get("seat"): _seat_line(st) for st in steps}},
    }


def _group_of(item: dict[str, Any], today: datetime) -> str | None:
    """needs_you, in_progress or done_today; None leaves it out (ended before today)."""
    review = item.get("review") or {}
    gh = item.get("github") or {}
    if gh.get("state") in ("merged", "closed"):
        closed = _when(gh.get("closed_at"))
        return "done_today" if closed and closed >= today else None
    state = review.get("state") if item["kind"] == "pr" else item["state"]
    if item["kind"] == "task" and state in TASK_ENDED:
        since = _when(item.get("since"))
        return "done_today" if since and since >= today else None
    if state in ("merged", "unmerged", "canceled"):
        since = _when(item.get("since"))
        return "done_today" if since and since >= today else None
    if state in ("approved", "failed", "question"):
        return "needs_you"
    return "in_progress"


def _chat_tasks(h: Housed, cabal: Any, open_ids: set[Any], today: datetime,
                errors: list[dict[str, str]]) -> tuple[dict[str, str], set[str], list[dict[str, Any]]]:
    """The tasks start_work gave in this set: each one's title (from its brief), and the items for
    those that have ended, their state read from cabal; and the ids of every task it gave. A task has several rows in the log (sent,
    found, ended); it counts once, given at its first row's time, and its title is the one row
    that has one. It asks about the newest CHAT_LOOKBACK tasks given since WINDOW before the
    start of today, so a task that started before today and ended today shows too; _group_of
    keeps only those that ended today."""
    try:
        rows = _rows(h.work_log)
    except OSError:
        return {}, set(), []
    given: dict[str, datetime | None] = {}
    titles: dict[str, str] = {}
    for r in rows:
        if r.get("task_id"):
            tid = str(r["task_id"])
            given.setdefault(tid, _when(r.get("at")))
            if r.get("title"):
                titles.setdefault(tid, str(r["title"]))
    if cabal is None:
        return titles, set(given), []
    ended = []
    recent = [tid for tid, at in given.items() if tid not in open_ids and at is not None and at >= today - WINDOW]
    for tid in recent[-CHAT_LOOKBACK:]:
        try:
            conv = cabal.get(f"/admin/conversations/{urllib.parse.quote(str(tid), safe='')}").get("conversation") or {}
        except CabalError as e:
            errors.append({"source": "cabal", "detail": str(e)})
            break
        if conv.get("state") in TASK_ENDED:
            since = conv.get("updated_at") or (given[tid].isoformat() if given[tid] else None)
            ended.append({"key": tid, "kind": "task", "title": titles.get(tid, ""), "state": conv["state"],
                          "who": conv.get("target_agent"), "waiting_on": [],
                          "since": since, "github": None, "review": None})
    return titles, set(given), ended


def _plans(cabal: Any, today: datetime) -> list[dict[str, Any]]:
    """The plans that wait for approval, are being worked through, or were done today (issue 121), in that
    order. Empty on a cabal that has no plans."""
    rows: list[dict[str, Any]] = []
    try:
        for state in ("proposed", "approved", "done"):
            rows += cabal.get("/work/plans", state=state, limit=PLANS_LIMIT).get("plans") or []
    except CabalError as e:
        if e.status == 404:
            return []
        raise
    out = []
    for row in rows:
        ended = _when(row.get("updated_at"))
        if row.get("state") == "done" and (ended is None or ended < today):
            continue
        plan = cabal.get(f"/work/plans/{urllib.parse.quote(str(row['id']), safe='')}").get("plan") or {}
        issues = [{"position": i.get("position"), "title": i.get("title"), "state": i.get("state"),
                   "who": (i.get("next") or {}).get("who"), "why": _reason((i.get("next") or {}).get("why")),
                   "pr": f"{i['repo']}#{i['pr']}" if i.get("repo") and i.get("pr") else None,
                   "failed_tries": i.get("failed_tries") or 0} for i in plan.get("issues") or []]
        out.append({"id": plan.get("id"), "title": plan.get("title"), "state": plan.get("state"),
                    "paused": _reason(plan.get("paused_reason")), "issues": issues})
    return out


def build_set(h: Housed, github: GitHub, now: datetime | None = None) -> dict[str, Any]:
    """One set's block of `GET /work`: seats, items grouped, and the sources that failed."""
    now = now or datetime.now(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    errors: list[dict[str, str]] = []
    out: dict[str, Any] = {"set": h.set.name, "seats": [], "items": {g: [] for g in GROUPS}, "plans": [], "errors": errors}

    try:
        out["seats"] = h.seats(now)
    except SourceError as e:
        errors.append({"source": "seats", "detail": str(e)})

    items: list[dict[str, Any]] = []
    running: list[dict[str, Any]] = []
    cabal: Any = None
    try:
        cabal = h.cabal()
        runs = cabal.get("/reviews", limit=REVIEWS_LIMIT).get("runs", [])
        running = [t for t in cabal.get("/admin/tasks/running").get("tasks", []) if isinstance(t, dict)]
        questions = cabal.get("/admin/conversations", state="input-required", limit=200).get("conversations", [])
        waiting = [c for st in TASK_WAITING
                   for c in cabal.get("/admin/conversations", state=st, limit=200).get("conversations", [])]
    except (SourceError, CabalError) as e:
        errors.append({"source": "cabal", "detail": str(e)})
        runs, running, questions, waiting = [], [], [], []  # all or nothing: a part read before the failure is dropped too
        cabal = None
    if cabal is not None:
        try:
            out["plans"] = _plans(cabal, today)
        except CabalError as e:
            errors.append({"source": "plans", "detail": str(e)})

    seen: set[tuple[str, int]] = set()
    step_of: dict[str, str] = {}  # a review seat's task id -> the item key
    for run in runs:
        if not isinstance(run, dict) or "repo" not in run or "pr" not in run:
            continue
        pr = (run["repo"], run["pr"])
        if pr in seen:  # newest first: only a PR's newest run counts
            continue
        seen.add(pr)
        updated = _when(run.get("updated_at"))
        if run.get("state") not in ("queued", "running", "merging") and (updated is None or now - updated > WINDOW):
            continue
        item = _review_item(run)
        for st in run.get("steps") or []:
            if st.get("task_id"):
                step_of[st["task_id"]] = item["key"]
        items.append(item)

    open_ids = {t.get("task_id") for t in running + questions + waiting}
    titles, gave, ended = _chat_tasks(h, cabal, open_ids, today, errors)
    items.extend(ended)
    for q in questions:
        items.append({"key": q.get("task_id"), "kind": "task", "title": titles.get(q.get("task_id"), ""), "state": "question",
                      "who": q.get("target_agent"), "waiting_on": ["your answer"], "since": q.get("updated_at"),
                      "question": _cut(str(q.get("result_snippet") or ""), 500), "github": None, "review": None})
    for t in running:
        if t.get("task_id") in step_of or t.get("caller_agent") == REVIEW_CALLER:
            continue
        items.append({"key": t.get("task_id"), "kind": "task", "title": titles.get(t.get("task_id"), ""),
                      "state": t.get("state", "working"),
                      "who": t.get("target_agent"), "waiting_on": [], "since": t.get("started_at"),
                      "github": None, "review": None})
    for c in waiting:  # only start_work's own: a schedule's or a review's task isn't waiting for a developer
        if str(c.get("task_id")) in gave:
            items.append({"key": c.get("task_id"), "kind": "task", "title": titles.get(str(c.get("task_id")), ""),
                          "state": "waiting", "who": c.get("target_agent"), "waiting_on": ["a free developer"],
                          "since": c.get("created_at") or c.get("updated_at"), "github": None, "review": None})

    prs = [item for item in items if item["kind"] == "pr"]
    # Side by side: one at a time, a set with 30 recent PRs took over 20 seconds.
    with ThreadPoolExecutor(max_workers=GITHUB_AT_ONCE) as pool:
        asked = []
        for item in prs:
            repo, _, num = item["key"].rpartition("#")
            asked.append(pool.submit(github.pr, repo, int(num)))
        for item, answer in zip(prs, asked, strict=True):
            try:
                item["github"] = answer.result()
                item["title"] = item["github"]["title"]
            except SourceError as e:
                errors.append({"source": "github", "detail": str(e)})
                # A missing PR is that PR's alone; anything else (rate limit, network, a bad token)
                # would repeat for every PR, so the rest are left empty.
                if e.status != 404:
                    pool.shutdown(wait=False, cancel_futures=True)
                    break

    for item in items:
        group = _group_of(item, today)
        if group:
            out["items"][group].append(item)

    busy: dict[str, tuple[str, Any]] = {}
    for t in running:
        tid = str(t.get("task_id") or "")
        busy.setdefault(str(t.get("target_agent") or ""), (step_of.get(tid, tid), t.get("started_at")))
    for seat in out["seats"]:
        doing = busy.get(seat["seat"])
        seat["working_on"], seat["since"] = (doing if doing else (None, None))
    return out


def build(housed: list[Housed], github: GitHub, only: str | None = None) -> dict[str, Any]:
    """`GET /work`: one block per housed set, or only the set named `only`."""
    now = datetime.now(UTC)
    chosen = [h for h in housed if only in (None, h.set.name)]
    return {"generated_at": now.isoformat(), "sets": [build_set(h, github, now) for h in chosen]}


# -- the MCP tools --------------------------------------------------------------------------

class ToolError(Exception):
    pass


def _pick(housed: list[Housed], name: str | None) -> list[Housed]:
    if name is None:
        return housed
    chosen = [h for h in housed if h.set.name == name]
    if not chosen:
        raise ToolError(f"no set {name!r}; this ergon serves {', '.join(h.set.name for h in housed)}")
    return chosen


def list_work(housed: list[Housed], github: GitHub, set: str | None = None) -> dict[str, Any]:  # noqa: A002
    body = build(_pick(housed, set), github)
    keep = ("key", "title", "state", "who", "waiting_on", "since")
    return {"sets": [{"set": b["set"], "errors": b["errors"],
                      **{g: [{k: i.get(k) for k in keep} for i in b["items"][g]] for g in GROUPS}, "plans": b["plans"]}
                     for b in body["sets"]]}


def get_work(housed: list[Housed], github: GitHub, key: str, set: str | None = None) -> dict[str, Any]:  # noqa: A002
    """One item, found by its key: for a PR, each seat's whole reply; for a task, its reply."""
    for b in build(_pick(housed, set), github)["sets"]:
        for group in GROUPS:
            for item in b["items"][group]:
                if item["key"] == key:
                    return _detail(next(h for h in housed if h.set.name == b["set"]), item, group)
    if "#" not in key:  # a task that is no longer running or waiting: ask cabal for it directly
        for h in _pick(housed, set):
            try:
                body = h.cabal().get(f"/admin/conversations/{urllib.parse.quote(key, safe='')}")
            except (SourceError, CabalError):
                continue
            conv = body.get("conversation")
            if conv:
                why = _why(body)
                return {"set": h.set.name, "key": key, "state": conv.get("state"), "who": conv.get("target_agent"),
                        "reply": _cut(_reply_text(conv.get("result"))), **({"reason": why} if why else {})}
    raise ToolError(f"no work item {key!r} in flight or done today")


def _detail(h: Housed, item: dict[str, Any], group: str) -> dict[str, Any]:
    out = dict(item, set=h.set.name, group=group)
    try:
        cabal = h.cabal()
    except SourceError as e:
        out["errors"] = [str(e)]
        return out
    if item["kind"] == "pr":
        run = cabal.get(f"/reviews/{item['review']['id']}").get("run") or {}
        replies, failed = {}, {}
        for st in run.get("steps") or []:
            why = _reason((st.get("outcome") or {}).get("last_error"))
            if why and st.get("state") != "passed":  # kept on a seat that failed once and then passed
                failed[st.get("seat")] = why
            if st.get("task_id"):
                try:
                    body = cabal.get(f"/admin/conversations/{st['task_id']}")
                    replies[st.get("seat")] = _cut(_reply_text((body.get("conversation") or {}).get("result")))
                    if st.get("state") != "passed" and st.get("seat") not in failed and (why := _why(body)):
                        failed[st.get("seat")] = why
                except CabalError as e:
                    replies[st.get("seat")] = f"(unreadable: {e})"
        out["replies"] = replies
        if run.get("reason"):
            out["reason"] = _reason(run["reason"])
        if failed:
            out["errors_by_seat"] = failed
    else:
        try:
            body = cabal.get(f"/admin/conversations/{item['key']}")
            out["reply"] = _cut(_reply_text((body.get("conversation") or {}).get("result")))
            if why := _why(body):
                out["reason"] = why
        except CabalError as e:
            out["errors"] = [str(e)]
    return out


def list_workers(housed: list[Housed], github: GitHub, set: str | None = None) -> dict[str, Any]:  # noqa: A002
    out = []
    for h in _pick(housed, set):
        block = build_set(h, github)
        groups: dict[str, list[str]] = {}
        try:
            groups = dict(h.cabal().get("/admin/groups").get("groups") or {})
        except (SourceError, CabalError) as e:
            block["errors"].append({"source": "cabal", "detail": str(e)})
        out.append({"set": h.set.name, "work_targets": list(h.set.serve.work_targets), "groups": groups,
                    "seats": block["seats"], "errors": block["errors"]})
    return {"sets": out}


# -- the write tools (issue 50) -------------------------------------------------------------

def _pr_key(key: str) -> tuple[str, int]:
    repo, sep, num = key.rpartition("#")
    if not sep or "/" not in repo or not num.isdigit() or int(num) < 1:
        raise ToolError(f"a PR is owner/repo#N, not {key!r}")
    return repo, int(num)


def _started(h: Housed) -> list[dict[str, Any]]:
    """The reviews this server started for the set, oldest first; a torn line is skipped."""
    try:
        lines = h.review_log.read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("run_id"):
            out.append(row)
    return out


def _record(h: Housed, row: dict[str, Any], path: Path | None = None) -> None:
    path = path or h.review_log
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def request_review(housed: list[Housed], github: GitHub, pr: str, set: str | None = None,  # noqa: A002
                   by: str = "operator") -> dict[str, Any]:
    """Ask the set's Fates to review a PR's current head; returns the run at once."""
    repo, number = _pr_key(pr)
    chosen = [h for h in _pick(housed, set) if repo in h.set.serve.review_repos]
    if not chosen:
        raise ToolError(f"{repo} isn't in [serve] review_repos of "
                        f"{set or 'any set this ergon serves'}; a person adds it to the set file")
    if len(chosen) > 1:
        raise ToolError(f"{repo} is reviewed by more than one set ({', '.join(h.set.name for h in chosen)}); "
                        "name one with set")
    h = chosen[0]
    caps = h.set.serve
    state, sha = github.head(repo, number)
    if state != "open":
        raise ToolError(f"{pr} is {state or 'not open'}; only an open PR is reviewed")
    cabal = h.cabal()
    same = next((r for r in cabal.get("/reviews", limit=1000).get("runs", []) if isinstance(r, dict)
                 and (r.get("repo"), r.get("pr"), r.get("sha")) == (repo, number, sha)), None)
    if same is not None and same.get("state") != "failed":
        # cabal would return this run anyway; answering before the caps means a repeat of a
        # request is never refused for the cap its own first run filled. A failed run is queued
        # again by cabal, so that one goes through the caps.
        return {"set": h.set.name, "key": f"{repo}#{number}", "run_id": same.get("id"), "state": same.get("state"),
                "head": sha[:7], "seats": [st.get("seat") for st in same.get("steps") or []],
                "note": "this head already has a review run; no new review was started"}
    with h.lock:
        started = _started(h)
        today = datetime.now(UTC).date().isoformat()
        n_today = sum(1 for r in started if str(r.get("at", "")).startswith(today))
        if n_today >= caps.max_reviews_per_day:
            raise ToolError(f"{h.set.name} has started {n_today} reviews from chat today, its "
                            f"[serve] max_reviews_per_day; ask a person, or wait for tomorrow (UTC)")
        mine = {r["run_id"] for r in started}
        # `set` is the tool's argument here, so no set() call in this function.
        open_ids = {run["id"] for st in OPEN_RUN_STATES
                    for run in cabal.get("/reviews", state=st, limit=1000).get("runs", [])
                    if isinstance(run, dict) and run.get("id") in mine}
        if len(open_ids) >= caps.max_open_reviews:
            raise ToolError(f"{h.set.name} has {len(open_ids)} reviews from chat still open, its [serve] "
                            f"max_open_reviews; wait for one to end, or cancel one")
        got = cabal.call("POST", "/reviews", body={"repo": repo, "pr": number, "sha": sha})
        got = got if isinstance(got, dict) else {}
        run = got.get("run") if isinstance(got.get("run"), dict) else {}
        created = bool(got.get("created"))
        if created:
            _record(h, {"run_id": run.get("id"), "repo": repo, "pr": number, "sha": sha,
                        "at": datetime.now(UTC).isoformat(), "by": by})
    log.info("request_review %s#%s at %s in %s by %s: run %s (%s)", repo, number, sha[:7], h.set.name, by,
             run.get("id"), "new" if created else "existing")
    out = {"set": h.set.name, "key": f"{repo}#{number}", "run_id": run.get("id"), "state": run.get("state"),
           "head": sha[:7], "seats": [st.get("seat") for st in run.get("steps") or []]}
    if created:
        out["note"] = "review queued; follow it with get_work"
    else:
        out["note"] = "this head already has a review run; no new review was started"
    return out


def cancel(housed: list[Housed], github: GitHub, key: str, set: str | None = None,  # noqa: A002
           by: str = "operator") -> dict[str, Any]:
    """Stop a PR's open review run (key owner/repo#N) or a running task (key: its task id), or
    give up a start_work send whose reply was lost (key request:<request_id>). Without `set`, a set whose cabal can't be read is skipped, as get_work does (issue 63)."""
    chosen = _pick(housed, set)

    def read(h: Housed, path: str, **query: Any) -> dict[str, Any] | None:
        try:
            return h.cabal().get(path, **query)
        except (SourceError, CabalError) as e:
            if set is not None:
                raise
            log.info("cancel %s: skipping %s, its cabal can't be read: %s", key, h.set.name, e)
            return None

    if key.startswith("request:"):
        return _abandon(chosen, key.removeprefix("request:"), set, by)
    if "#" in key:
        repo, number = _pr_key(key)
        for h in chosen:
            listed = [read(h, "/reviews", state=st, limit=1000) for st in OPEN_RUN_STATES]
            if None in listed:
                continue
            cabal = h.cabal()
            runs = [r for got in listed for r in got.get("runs", [])
                    if isinstance(r, dict) and r.get("repo") == repo and r.get("pr") == number]
            for run in runs:
                got = cabal.call("POST", f"/reviews/{urllib.parse.quote(str(run['id']), safe='')}/cancel",
                                 body={"reason": CANCEL_REASON})
                log.info("cancel review run %s of %s in %s by %s", run["id"], key, h.set.name, by)
                return {"set": h.set.name, "key": key, "run_id": run["id"],
                        "state": ((got or {}).get("run") or {}).get("state"), "seats_stopped": (got or {}).get("aborted")}
        raise ToolError(f"{key} has no open review run in {set or 'the sets this ergon serves'}")
    for h in chosen:
        got_running = read(h, "/admin/tasks/running")
        if got_running is None:
            continue
        running = got_running.get("tasks", [])
        task = next((t for t in running if isinstance(t, dict) and t.get("task_id") == key), None)
        if task is None:
            continue
        if task.get("caller_agent") == REVIEW_CALLER:
            raise ToolError(f"{key} is a review seat's task; cancel the review by its PR key instead")
        if task.get("target_agent") not in {a.name for a in h.set.agents}:
            raise ToolError(f"{key} belongs to {task.get('target_agent')}, which isn't one of {h.set.name}'s agents")
        got = h.cabal().call("POST", f"/admin/tasks/{urllib.parse.quote(key, safe='')}/abort")
        log.info("cancel task %s (%s) in %s by %s", key, task.get("target_agent"), h.set.name, by)
        return {"set": h.set.name, "key": key, "who": task.get("target_agent"),
                "signalled": (got or {}).get("signalled")}
    raise ToolError(f"no running task {key!r} in {set or 'the sets this ergon serves'}")


# -- start_work and answer (issue 51) --------------------------------------------------------

def _abandon(chosen: list[Housed], rid: str, set: str | None, by: str) -> dict[str, Any]:  # noqa: A002
    """Free the place of a start_work send whose reply was lost and whose task cabal can't show:
    look it up once more by its contextId, and if it's still not there, record it abandoned. A
    task it did start, still running, then runs on outside the cap; list_work still shows it."""
    if not REQUEST_ID_RE.match(rid):
        raise ToolError("a request key is request:<request_id>, as start_work's refusal names it")
    for h in chosen:
        with h.lock:
            rows = _rows(h.work_log)
            if not any(r.get("request_id") == rid for r in rows):
                continue
            if not _lost(rows, rid):
                raise ToolError(f"request {rid} isn't a lost send in {h.set.name}: it has a task id, or was refused "
                                "or abandoned; cancel a running task by its task id")
            try:
                tid = _find_lost(h, h.cabal(), rows, rid)
            except (SourceError, CabalError) as e:
                raise ToolError("the set's cabal didn't answer, so the send can't be checked; nothing changed") from e
            if tid is not None:
                return {"set": h.set.name, "key": f"request:{rid}", "task": tid,
                        "note": "cabal has this send's task; it is counted by its task id now"}
            _record(h, {"request_id": rid, "abandoned": True, "by": by, "at": datetime.now(UTC).isoformat()},
                    h.work_log)
            log.info("cancel: abandoned lost send %s in %s by %s", rid, h.set.name, by)
            return {"set": h.set.name, "key": f"request:{rid}", "abandoned": True,
                    "note": "its place is free; if it did start a task, that task runs on outside the cap"}
    raise ToolError(f"no start_work send {rid!r} in {set or 'the sets this ergon serves'}")


class Refused(ToolError):
    """cabal answered that it didn't take the message: a JSON-RPC error, or a 4xx other than
    MAYBE_ACTED. Anything else (no answer, a 5xx, a 200 with no task) may have started a task."""


def _a2a(cabal: Cabal, target: str, params: dict[str, Any]) -> dict[str, Any]:
    """An A2A SendMessage to `target` through cabal; the task it returns."""
    body = {"jsonrpc": "2.0", "id": f"req-{os.urandom(4).hex()}", "method": "SendMessage", "params": params}
    try:
        reply = cabal.call("POST", f"/agents/{urllib.parse.quote(target, safe='')}/a2a", body=body,
                           headers=A2A_HEADERS)
    except CabalError as e:
        if e.status and 400 <= e.status < 500 and e.status not in MAYBE_ACTED:
            raise Refused(f"cabal refused it ({e.status})") from e
        raise
    if isinstance(reply, dict) and "error" in reply:
        err = reply.get("error") or {}
        raise Refused(f"cabal refused it: {err.get('message', 'error') if isinstance(err, dict) else 'error'}")
    if not isinstance(reply, dict):
        raise ToolError("cabal returned no task")
    task = (reply.get("result") or {}).get("task") if isinstance(reply.get("result"), dict) else None
    if not isinstance(task, dict) or not task.get("id"):
        raise ToolError("cabal returned no task")
    return task


def _task_state(task: dict[str, Any]) -> str:
    """`TASK_STATE_INPUT_REQUIRED` and `input_required` as `input-required`."""
    raw = str((task.get("status") or {}).get("state", ""))
    return raw.removeprefix("TASK_STATE_").lower().replace("_", "-")


def _lost(rows: list[dict[str, Any]], rid: str) -> bool:
    """Whether a send under `rid` may have reached cabal with no task id recorded: more pending
    lines than refusals, no task id and no abandon line."""
    mine = [r for r in rows if r.get("request_id") == rid]
    if any(r.get("task_id") or r.get("abandoned") for r in mine):
        return False
    return sum(1 for r in mine if not r.get("refused")) > sum(1 for r in mine if r.get("refused"))


def _context_id(request_id: str) -> str:
    return f"ergon-serve-{request_id}"


def _find_lost(h: Housed, cabal: Cabal, rows: list[dict[str, Any]], rid: str) -> str | None:
    """The task a lost send started, looked up by its contextId on each agent it could have gone
    to (a group's members). cabal 0.7.1 stores a task's contextId only once the task ends, so this
    finds a lost send that started and has ended; one still running, or never started, isn't
    found, and stays open. A found task gets its task id line. Raises CabalError if cabal can't
    be asked."""
    first = next((r for r in rows if r.get("request_id") == rid and "worker" in r), None)
    if first is None:
        return None
    worker = str(first["worker"])
    if worker.startswith("group:"):
        agents = [str(a) for a in (cabal.get("/admin/groups").get("groups") or {}).get(worker.removeprefix("group:"), [])]
    else:
        agents = [worker]
    for agent in agents:
        body = {"jsonrpc": "2.0", "id": f"req-{os.urandom(4).hex()}", "method": "ListTasks",
                "params": {"contextId": _context_id(rid)}}
        reply = cabal.call("POST", f"/agents/{urllib.parse.quote(agent, safe='')}/a2a", body=body, headers=A2A_HEADERS)
        tasks = ((reply or {}).get("result") or {}).get("tasks") if isinstance(reply, dict) else None
        for task in tasks or []:
            if isinstance(task, dict) and task.get("id"):
                _record(h, {"request_id": rid, "worker": worker, "task_id": str(task["id"]), "found": "contextId",
                            "at": datetime.now(UTC).isoformat()}, h.work_log)
                log.info("start_work: found the task %s of lost send %s in %s", task["id"], rid, h.set.name)
                return str(task["id"])
    return None


def _open_work(h: Housed, cabal: Cabal, rows: list[dict[str, Any]]) -> list[str]:
    """The tasks this server started for the set that haven't ended, by task id, or by request id
    for a send whose reply was lost: such a send is first looked up by its contextId (_find_lost),
    and stays open while it can't be found, since it may be running, until `cancel` abandons it.
    A task cabal can't find is counted open: the cap fails closed. A task seen ended gets an
    `ended` line, and isn't asked about again. If cabal can't be asked, nothing is counted and
    ToolError is raised, so nothing is sent."""
    ended = {str(r["task_id"]) for r in rows if r.get("ended") and r.get("task_id")}
    started = {str(r["request_id"]): str(r["task_id"]) for r in rows if r.get("task_id") and r.get("request_id")}
    out = []
    for rid in dict.fromkeys(str(r["request_id"]) for r in rows if r.get("request_id")):
        tid = started.get(rid)
        if tid is None and _lost(rows, rid):
            try:
                tid = _find_lost(h, cabal, rows, rid)
            except CabalError as e:
                raise ToolError("the set's cabal didn't answer, so the open tasks can't be counted; "
                                "nothing was sent") from e
            if tid is None:
                out.append(f"request:{rid}")  # sent, reply lost, not found: it may be running
                continue
        if tid is None:
            continue
        if tid in ended:
            continue
        try:
            conv = cabal.get(f"/admin/conversations/{urllib.parse.quote(tid, safe='')}").get("conversation") or {}
        except CabalError as e:
            if e.status != 404:
                raise ToolError("the set's cabal didn't answer, so the open tasks can't be counted; "
                                "nothing was sent") from e
            conv = {}
        if conv.get("state") in ENDED_STATES:
            _record(h, {"request_id": rid, "task_id": tid, "ended": conv["state"],
                        "at": datetime.now(UTC).isoformat()}, h.work_log)
        else:
            out.append(tid)
    return out


def _brief_sha(brief: str) -> str:
    return hashlib.sha256(brief.encode()).hexdigest()


def start_work(housed: list[Housed], github: GitHub, worker: str, brief: str, budget: int, request_id: str,
               set: str | None = None, by: str = "operator") -> dict[str, Any]:  # noqa: A002
    """Send a brief to one worker as a task of its own; returns its key at once."""
    if not REQUEST_ID_RE.match(request_id):
        raise ToolError("request_id must be 8 to 64 letters, digits, '.', '_' or '-'; make one up and "
                        "send the same one again if you retry")
    if not brief.strip() or len(brief) > BRIEF_MAX:
        raise ToolError(f"brief must be 1 to {BRIEF_MAX} characters")
    chosen = [h for h in _pick(housed, set) if worker in h.set.serve.work_targets]
    if not chosen:
        takes = _takes_work(_pick(housed, set))
        raise ToolError(f"{worker} isn't in [serve] work_targets of {set or 'any set this ergon serves'}. "
                        + (f"Use worker: {' or '.join(takes)}" if takes else "It has none, so nobody takes work "
                           "from here; a person adds them to the set file"))
    if len(chosen) > 1:
        raise ToolError(f"{worker} is in more than one set ({', '.join(h.set.name for h in chosen)}); name one with set")
    h = chosen[0]
    if not h.set.meter:
        raise ToolError(f"{h.set.name} has the token meter off, so a budget would not be enforced; nothing was "
                        "sent. A person sets [cabal] meter = true in the set file")
    cap = h.set.serve.max_work_budget
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= cap:
        raise ToolError(f"budget must be a whole number of tokens from 1 to {cap} ([serve] max_work_budget)")
    cabal = h.cabal()
    with h.lock:
        rows = _rows(h.work_log)
        mine = [r for r in rows if r.get("request_id") == request_id]
        first = next((r for r in mine if "brief_sha" in r), None)
        if first is not None and (first.get("worker"), first.get("budget"), first.get("brief_sha")) != \
                (worker, budget, _brief_sha(brief)):
            raise ToolError("this request_id was already used for a different worker, budget or brief; "
                            "use a new request_id for new work")
        if any(r.get("abandoned") for r in mine):
            # Its send may have started a task that still runs: sending again could start a second.
            raise ToolError("this request_id was abandoned with cancel; use a new request_id for new work")
        done = next((r for r in mine if r.get("task_id")), None)
        if done is not None:
            return {"set": h.set.name, "key": done["task_id"], "worker": worker, "budget": budget,
                    "note": "this request_id already started this task; nothing new was sent"}
        if _lost(rows, request_id):
            # Ask cabal first: a send that started and has ended is found by its contextId.
            try:
                found = _find_lost(h, cabal, rows, request_id)
            except CabalError as e:
                raise ToolError("a task was sent with this request_id but its reply was lost, and the set's "
                                "cabal didn't answer to say whether it started; nothing was sent") from e
            if found is not None:
                return {"set": h.set.name, "key": found, "worker": worker, "budget": budget,
                        "note": "this request_id already started this task (its reply was lost); nothing new was sent"}
            raise ToolError("a task was sent with this request_id but its reply was lost, and cabal can't show "
                            "its task yet (it may still be running); look for it with list_work, or cancel "
                            f"request:{request_id} and send again with a new request_id")
        opened = _open_work(h, cabal, rows)
        if len(opened) >= h.set.serve.max_open_work:
            lost = [o for o in opened if o.startswith("request:")]
            hint = (f" {', '.join(lost)} {'is a send' if len(lost) == 1 else 'are sends'} whose reply was lost and "
                    "whose task cabal can't show yet: if list_work shows no such task, `cancel` with that key frees "
                    "its place" if lost else "")
            raise ToolError(f"{h.set.name} has {len(opened)} tasks from chat still open, its [serve] max_open_work; "
                            f"wait for one to end, or cancel one.{hint}")
        target, metadata = worker, {"cabal_root_budget": budget, "ergon_serve_by": by,
                                    "ergon_serve_request": request_id}
        if worker.startswith("group:"):
            group = worker.removeprefix("group:")
            members = (cabal.get("/admin/groups").get("groups") or {}).get(group)
            if not members:
                raise ToolError(f"cabal has no group {group!r} in {h.set.name}")
            # The set file was checked at load; cabal's live group may differ from it.
            others = sorted({str(m) for m in members} - {a.name for a in h.set.agents if is_wright(a)})
            if others:
                raise ToolError(f"cabal's group {group!r} in {h.set.name} holds {', '.join(others)}, which "
                                "the set file doesn't give as a wright; nothing was sent")
            target, metadata["cabal_group"] = str(members[0]), group
        now = datetime.now(UTC).isoformat()
        _record(h, {"request_id": request_id, "worker": worker, "budget": budget, "brief_sha": _brief_sha(brief),
                    "at": now, "by": by}, h.work_log)
        message = {"messageId": f"m-{request_id}", "role": "ROLE_USER", "contextId": _context_id(request_id),
                   "parts": [{"text": brief}]}
        try:
            task = _a2a(cabal, target, {"message": message, "configuration": {"returnImmediately": True},
                                        "metadata": metadata})
        except Refused as e:
            _record(h, {"request_id": request_id, "refused": str(e)[:200], "at": now}, h.work_log)
            raise
        except (CabalError, ToolError) as e:
            # No answer, a 5xx or a 200 with no task: the send may have started one. The pending
            # line stays, so a retry under this id looks it up instead of sending again, and the
            # cap counts it.
            log.info("start_work %s in %s: reply lost (%s)", worker, h.set.name, e)
            raise ToolError(f"the send may have started a task, but cabal's reply was lost; retry this call with "
                            f"the same request_id {request_id}, which finds the task, and not with a new one "
                            f"(that could start a second). If list_work never shows it, cancel "
                            f"request:{request_id}") from e
        _record(h, {"request_id": request_id, "worker": worker, "task_id": task["id"], "at": now, "by": by,
                    "title": _cut(brief.strip().splitlines()[0], TITLE_MAX)}, h.work_log)
    log.info("start_work %s in %s by %s: task %s, budget %d", worker, h.set.name, by, task["id"], budget)
    return {"set": h.set.name, "key": task["id"], "worker": worker, "budget": budget,
            "note": "started; follow it with get_work. If it stops with a question, reply with answer. "
                    "If it completes and its reply ends with STATUS: question, start a new task with the brief, "
                    "the answers and the branch to continue"}


def answer(housed: list[Housed], github: GitHub, key: str, text: str, set: str | None = None,  # noqa: A002
           by: str = "operator") -> dict[str, Any]:
    """Answer a task that stopped with a question; it goes back in its worker's queue."""
    if not TASK_ID_RE.match(key) or "#" in key:
        raise ToolError("key is a task id, as list_work shows for a question")
    if not text.strip() or len(text) > ANSWER_MAX:
        raise ToolError(f"text must be 1 to {ANSWER_MAX} characters")
    for h in _pick(housed, set):
        try:
            cabal = h.cabal()
            conv = cabal.get(f"/admin/conversations/{urllib.parse.quote(key, safe='')}").get("conversation")
        except (SourceError, CabalError) as e:
            if set is not None:
                raise
            log.info("answer %s: skipping %s, its cabal can't be read: %s", key, h.set.name, e)
            continue
        if not conv:
            continue
        who = str(conv.get("target_agent") or "")
        if who not in {a.name for a in h.set.agents}:
            raise ToolError(f"{key} belongs to {who or 'nobody'}, which isn't one of {h.set.name}'s agents")
        if conv.get("caller_agent") == REVIEW_CALLER:
            raise ToolError(f"{key} is a review seat's task; a review's questions are answered on its PR")
        if conv.get("state") != "input-required":
            raise ToolError(f"{key} is {conv.get('state')}, not waiting on a question; nothing was sent")
        message = {"messageId": f"m-{os.urandom(6).hex()}", "role": "ROLE_USER", "taskId": key,
                   "parts": [{"text": text}]}
        try:
            task = _a2a(cabal, who, {"message": message})
        except Refused:
            raise
        except (CabalError, ToolError) as e:
            # It may have landed: the task then isn't waiting any more, so a second answer is refused.
            _record(h, {"task_id": key, "who": who, "at": datetime.now(UTC).isoformat(), "by": by,
                        "reply_lost": True}, h.answer_log)
            log.info("answer task %s in %s: reply lost (%s)", key, h.set.name, e)
            raise ToolError(f"the answer may have reached {key}, but cabal's reply was lost; get_work shows "
                            "whether the task took it (it's no longer waiting on a question if so), and an "
                            "answer to a task that isn't waiting is refused, so trying again can't send it twice") from e
        _record(h, {"task_id": key, "who": who, "at": datetime.now(UTC).isoformat(), "by": by}, h.answer_log)
        log.info("answer task %s (%s) in %s by %s", key, who, h.set.name, by)
        return {"set": h.set.name, "key": key, "who": who, "state": _task_state(task),
                "note": "answered; the task goes back in the queue. Follow it with get_work"}
    raise ToolError(f"no task {key!r} in {set or 'the sets this ergon serves'}")


# -- setup_status --------------------------------------------------------------------------

def _check(name: str, ok: bool | None, detail: str, next_step: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"check": name, "ok": ok, "detail": detail}
    if ok is not True and next_step:
        out["next"] = next_step
    return out


def _github_check(github: GitHub) -> dict[str, Any]:
    """Whether ergon serve's own GitHub token works, from /rate_limit: 401 for a bad token, and a
    limit of 60 when none is sent."""
    if not github.token:
        return _check("github", False, "ergon serve has no GitHub token, so only public repos answer",
                      "put a GitHub token in GH_TOKEN where ergon serve runs")
    try:
        limit = int(((github._get("/rate_limit").get("resources") or {}).get("core") or {}).get("limit", 0))
    except SourceError as e:
        if e.status in (401, 403):
            return _check("github", False, "GitHub refused ergon serve's token",
                          "replace the token in GH_TOKEN with one that works")
        return _check("github", False, "GitHub didn't answer", "check that ergon serve can reach api.github.com")
    except (TypeError, ValueError):
        limit = 0
    if limit <= 60:
        return _check("github", False, "GitHub didn't accept ergon serve's token",
                      "replace the token in GH_TOKEN with one that works")
    return _check("github", True, "ergon serve's GitHub token works")


def setup_status(housed: list[Housed], github: GitHub, set: str | None = None) -> dict[str, Any]:  # noqa: A002
    """What a set has and lacks, read only, with the next step for each gap. It never returns a
    secret's value, an absolute path or a source's raw error: files are named relative to the
    set's state dir (`secrets/<file>`), and the set file by its name."""
    chosen = _pick(housed, set)  # an unknown set is refused before the GitHub call
    gh = _github_check(github)
    out = []
    for h in chosen:
        s, cluster = h.set, h.in_cluster
        set_file = s.path.name
        checks = [gh]
        try:
            h.cabal().get("/admin/groups")
            checks.append(_check("cabal", True, "the set's cabal answers"))
        except (SourceError, CabalError) as e:
            if e.status == 401:  # cabal is up; only a restart makes it give a new login (ergon issue 112)
                checks.append(_check("cabal", False, "the set's login to its cabal has ended",
                                     f"kubectl -n {s.deploy.namespace} rollout restart deploy/cabal (tasks running "
                                     "then are cut off)" if cluster and s.deploy else f"restart the set: ergon restart {set_file}"))
            else:
                checks.append(_check("cabal", False, "the set's cabal doesn't answer",
                                     f"kubectl -n {s.deploy.namespace} get pods" if cluster and s.deploy
                                     else f"start the set: ergon up {set_file}"))
        secret = getattr(s, "github_token_secret", None)
        if not secret:
            checks.append(_check("review_token", False, "the set names no GitHub token for its reviews",
                                 "set [cabal] github_token_secret to a file name, and put the token in that file"))
        elif cluster:
            checks.append(_check("review_token", None, f"in the Secret made from secrets/{secret}; "
                                 "it can't be checked from here"))
        else:
            has = bool(h.state.read_secret(secret))
            checks.append(_check("review_token", has, f"secrets/{secret} is {'there' if has else 'missing or empty'}",
                                 f"put the reviewer account's GitHub token in secrets/{secret} in the set's state dir"))
        sources = sorted({a.model.split("/", 1)[0] for a in s.agents if getattr(a, "model", None)})
        claude = [a.name for a in s.agents if getattr(a, "engine", "") == "claude-code"]
        if cluster:
            checks.append(_check("model", None, ", ".join(sources + (["Claude Code login"] if claude else []))
                                 + "; keys are in the cluster's Secrets and can't be checked from here"))
        elif not sources and not claude:
            checks.append(_check("model", False, "no agent names a model", "give each agent a model or engine"))
        else:
            parts, missing = [], []
            for m in sources:
                src = s.models.get(m)
                if src is None or src.key_file is None:
                    parts.append(f"{m}: no key needed")
                elif src.key_file.is_file() and src.key_file.stat().st_size:
                    parts.append(f"{m}: key there")
                else:
                    parts.append(f"{m}: key missing")
                    missing.append(m)
            logged_in: bool | None = True
            if claude and cluster:
                parts.append("Claude Code login: in the set's Secret; it can't be checked from here")
            elif claude:
                # As `ergon up` checks it: `claude auth status` finds a login in the config dir or,
                # on a Mac, in the keychain, where a file check would miss it.
                try:
                    logged_in = claude_logged_in(h.state.claude_config)
                except (ConfigError, OSError):
                    logged_in = None
                parts.append("Claude Code login: " + {True: "there", False: "missing",
                                                      None: "can't be checked (claude didn't answer)"}[logged_in])
            if missing:
                step = f"put the key in the key_file of [models.{missing[0]}]"
            elif claude and logged_in is False:
                step = f"ergon login {set_file}"
            else:
                step = ""
            checks.append(_check("model", None if logged_in is None and not step else not step, "; ".join(parts),
                                 step))
        watched = (s.cabal_review or {}).get("repos")
        # `set` is the tool's argument here, so no set() call in this function.
        repos = sorted({*s.serve.review_repos, *(watched if isinstance(watched, dict) else ())})
        checks.append(_check("repos", bool(repos), ", ".join(repos) or "no repos",
                             "add owner/name to [serve] review_repos and [cabal.review.repos] in the set file"))
        wrights = [a.name for a in s.agents if is_wright(a)]
        try:
            seats = h.seats(datetime.now(UTC))
        except SourceError:
            checks.append(_check("workers", False, "the seats can't be listed", "check the set is up"))
        else:
            down = [x["seat"] for x in seats if not x.get("ready")]
            detail = f"{len(seats)} seats running; wrights: {', '.join(wrights) or 'none'}"
            if not seats:
                step = (f"start the set: ergon up {set_file}" if not cluster
                        else "run ergon render, then ergon apply, on the set file")
            elif down:
                detail += f"; not ready: {', '.join(down)}"
                step = (f"kubectl -n {s.deploy.namespace} logs -l {SEAT_LABEL}={down[0]}" if cluster and s.deploy
                        else f"read logs/{down[0]}.log in the set's state dir")
            else:
                step = ""
            checks.append(_check("workers", bool(seats) and not down, detail, step))
        targets = s.serve.work_targets
        checks.append(_check("start_work", bool(targets) and s.meter,
                             f"targets: {', '.join(targets) or 'none'}; meter {'on' if s.meter else 'off'}; "
                             "a budget counts tokens, whatever the model costs",
                             "set [cabal] meter = true" if not s.meter
                             else "add a wright or group:<name> to [serve] work_targets"))
        nxt = next((c["next"] for c in checks if c.get("next")), "nothing; the set is ready")
        out.append({"set": s.name, "checks": checks, "next": nxt})
    return {"sets": out}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_SET = {"type": "string", "description": "one set's name; all sets when left out"}
TOOLS: list[dict[str, Any]] = [
    {"name": "list_work", "description": "Work in flight, grouped as needs_you, in_progress and done_today "
     "(PRs, reviews and the tasks start_work gave, that ended today), and plans: those that wait for "
     "approval, are being worked through or were done today, each issue with who acts next and why. No "
     "tool here can approve a plan or edit its text. "
     "A PR item's key is owner/repo#N; a task's key is its id.",
     "inputSchema": _schema({"set": _SET}, [])},
    {"name": "get_work", "description": "One work item by key: state, who has it, the PR and its checks, "
     "and each reviewer's reply (or the task's reply or question). reason says why a review stopped "
     "or a task failed, errors_by_seat which reviewer had an error.",
     "inputSchema": _schema({"key": {"type": "string"}, "set": _SET}, ["key"])},
    {"name": "list_workers", "description": "Each set's work_targets (the names and groups start_work may give "
     "a task), its groups and seats, each seat's status and what it is working on.",
     "inputSchema": _schema({"set": _SET}, [])},
    {"name": "request_review", "description": "Ask the Fates to review a PR's current head. Returns the run "
     "id at once; follow it with get_work. Limited to the set's allowed repos and review caps.",
     "inputSchema": _schema({"pr": {"type": "string", "description": "owner/repo#N"}, "set": _SET}, ["pr"])},
    {"name": "cancel", "description": "Stop a PR's open review (key owner/repo#N) or a running task "
     "(key: its id), or free a lost start_work send (key request:<id>, as start_work names it).",
     "inputSchema": _schema({"key": {"type": "string"}, "set": _SET}, ["key"])},
    {"name": "start_work", "description": "Give a worker a task. worker: one of the set's "
     "work_targets; group:<name> gives it to a free member. budget: most tokens (input+output) it may use, on any model, up to the set's "
     "max_work_budget. request_id: any new id, 8 to 64 letters, digits, _ . or -; reuse it only to retry. "
     "Refused while the set's token meter is off. Put everything the worker needs in the brief, such as an "
     "issue's text: it may have no GitHub access beyond clone and push.",
     "inputSchema": _schema({"worker": {"type": "string"}, "brief": {"type": "string"},
                             "budget": {"type": "integer"}, "request_id": {"type": "string", "minLength": 8, "maxLength": 64,
                                                            "pattern": REQUEST_ID_RE.pattern,
                                                            "description": "one you make up, 8 to 64 letters, digits, "
                                                                           "'.', '_' or '-'; the same one again finds "
                                                                           "the task instead of starting another"},
                             "set": _SET},
                            ["worker", "brief", "budget", "request_id"])},
    {"name": "answer", "description": "Answer a task's question. key: the task's key from list_work.",
     "inputSchema": _schema({"key": {"type": "string"}, "text": {"type": "string"}, "set": _SET}, ["key", "text"])},
    {"name": "setup_status", "description": "What is set up and what is missing, with the next step. "
     "Never shows a secret.",
     "inputSchema": _schema({"set": _SET}, [])},
]
_FUNCS = {"list_work": list_work, "get_work": get_work, "list_workers": list_workers,
          "request_review": request_review, "cancel": cancel, "start_work": start_work, "answer": answer,
          "setup_status": setup_status}
_ARGS = {t["name"]: (set(t["inputSchema"]["properties"]), set(t["inputSchema"]["required"])) for t in TOOLS}
_TYPES = {t["name"]: {k: v["type"] for k, v in t["inputSchema"]["properties"].items()} for t in TOOLS}
#: The tools that act; they're told who asked, and record it.
_WRITES = frozenset({"request_review", "cancel", "start_work", "answer"})


def _takes_work(housed: list[Housed]) -> list[str]:
    return sorted({t for h in housed for t in h.set.serve.work_targets})


def tools(housed: list[Housed]) -> list[dict[str, Any]]:
    """TOOLS, with start_work's `worker` naming who takes work here, so the first call gets it right."""
    takes = _takes_work(housed)
    out = copy.deepcopy(TOOLS)
    start = next(t for t in out if t["name"] == "start_work")
    start["inputSchema"]["properties"]["worker"]["description"] = (
        f"exactly one of: {', '.join(takes)}" if takes else "nobody takes work here yet")
    return out


def _typed(value: Any, kind: str) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, str)


def call_tool(housed: list[Housed], github: GitHub, name: str, args: Any, by: str = "operator") -> tuple[str, bool]:
    """(text, is_error) for one tools/call."""
    if name not in _FUNCS:
        return f"unknown tool {name}", True
    if not isinstance(args, dict):
        return "arguments must be an object", True
    allowed, required = _ARGS[name]
    types = _TYPES[name]
    if set(args) - allowed or required - set(args) or not all(_typed(v, types[k]) for k, v in args.items()):
        shown = ", ".join(f"{k} ({types[k]})" for k in sorted(allowed))
        needs = f"; it requires {', '.join(sorted(required))}" if required else ""
        return f"{name} takes {shown}{needs}", True
    try:
        extra = {"by": by} if name in _WRITES else {}
        return json.dumps(_FUNCS[name](housed, github, **args, **extra)), False
    except (ToolError, CabalError, SourceError) as e:
        return str(e), True
    except Exception as e:  # noqa: BLE001 -- a tool never takes the server down
        log.exception("tool %s failed", name)
        return f"{name} failed: {e.__class__.__name__}", True


def handle_rpc(housed: list[Housed], github: GitHub, msg: Any, by: str = "operator") -> dict[str, Any] | None:
    """One JSON-RPC message in, the response out (None for a notification)."""
    if not isinstance(msg, dict) or "method" not in msg:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = msg["method"], msg.get("id")
    if mid is None:
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        result: dict[str, Any] = {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ergon", "version": "0.1"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools(housed)}
    elif method == "tools/call":
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
        text, is_error = call_tool(housed, github, str(params.get("name")), params.get("arguments") or {}, by)
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


# -- the HTTP server ------------------------------------------------------------------------

def parse_listen(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise ValueError(f"--listen wants HOST:PORT, not {value!r}")
    return host.strip("[]"), int(port)


def check_listen(host: str, token: str | None, signin: SignIn | None = None) -> None:
    """Off loopback, a token or a sign-in is required."""
    if host not in LOOPBACK_HOSTS and not token and signin is None:
        raise ValueError(f"ergon serve listens on {host}, off loopback, so it needs a token in {TOKEN_ENV} "
                         "or a sign-in (ERGON_SERVE_OIDC_ISSUER)")


def _loopback_host(host_header: str) -> bool:
    """A Host header naming loopback. A page that rebound its own name to 127.0.0.1 still sends that
    name here, and its same-origin GETs carry no Origin, so this is the check that stops it."""
    return (urllib.parse.urlsplit("//" + host_header).hostname or "") in LOOPBACK_HOSTS


def _loopback_origin(origin: str) -> bool:
    host = urllib.parse.urlsplit(origin).hostname or ""
    return host in LOOPBACK_HOSTS


#: The same doors under the Work page's prefix, for an ingress that routes only /work.
WORK_PATHS = {"/work": "/work", "/work/api": "/work", "/mcp": "/mcp", "/work/mcp": "/mcp"}


def make_server(housed: list[Housed], github: GitHub, host: str, port: int, token: str | None,
                signin: SignIn | None = None) -> ThreadingHTTPServer:
    check_listen(host, token, signin)

    class H(BaseHTTPRequestHandler):
        server_version = "ergon-serve"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- the base class's name
            log.debug("%s %s", self.address_string(), format % args)

        def _send(self, status: int, body: Any = None, headers: list[tuple[str, str]] = ()) -> None:
            if any("\r" in k + v or "\n" in k + v for k, v in headers):
                log.error("refused to send a header value holding CR or LF")
                status, body, headers = 500, {"error": "internal error"}, []
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            for k, v in [*workpage.OTHER_HEADERS, *headers]:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            """The base class's own refusals (an unknown method, a malformed request), which it would
            send as HTML without our headers."""
            self._send(code, {"error": HTTPStatus(code).phrase.lower()})

        def _page(self, status: int, data: bytes, headers: list[tuple[str, str]] = ()) -> None:
            self.send_response(status)
            for k, v in [*workpage.HEADERS, *headers]:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where: str, cookies: list[str]) -> None:
            self._send(302, None, [("Location", where)] + [("Set-Cookie", c) for c in cookies])

        def _who(self, method: str) -> str | None:
            """Who is asking: "operator", or the email a sign-in vouches for. None once a refusal
            has been sent."""
            got = self.headers.get("Authorization", "")
            if got and (token or signin is not None):  # with neither set, a header is ignored, as before
                if token and hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                    return "operator"
                scheme, _, value = got.partition(" ")
                if signin is not None and scheme.lower() == "bearer" and value:
                    try:
                        return signin.check_bearer(value.strip())
                    except SignInError as e:
                        log.info("refused a bearer token: %s", e)
                    except (ProviderError, urllib.error.URLError, OSError, ValueError, KeyError) as e:
                        log.warning("can't check a bearer token, the provider didn't answer: %s", e)
                        self._send(503, {"error": "the sign-in provider can't be reached"})
                        return None
                self._send(401, {"error": "a valid bearer token is required"},
                           [("WWW-Authenticate", 'Bearer error="invalid_token"')])
                return None
            if signin is not None and method == "GET":
                email = signin.session_email(self.headers.get("Cookie"))
                if email:
                    return email
            if token or signin is not None:
                self._send(401, {"error": "a bearer token or a sign-in is required"},
                           [("WWW-Authenticate", "Bearer")])
                return None
            host_header = self.headers.get("Host")
            if host_header is not None and not _loopback_host(host_header):
                self._send(403, {"error": "host refused"})
                return None
            origin = self.headers.get("Origin")
            if origin and not _loopback_origin(origin):
                self._send(403, {"error": "origin refused"})
                return None
            return "operator"

        def _auth_page(self, path: str, query: str) -> None:
            """The Work page's sign-in, sign-in callback and sign-out (signin.py)."""
            assert signin is not None
            try:
                if path == LOGIN_PATH:
                    nxt = urllib.parse.parse_qs(query).get("next", ["/work"])[0]
                    where, cookie = signin.login(nxt)
                    return self._redirect(where, [cookie])
                if path == CALLBACK_PATH:
                    _, nxt, cookies = signin.callback(urllib.parse.parse_qs(query), self.headers.get("Cookie"))
                    return self._redirect(nxt, cookies)
                where, cookie = signin.logout()
                return self._redirect(where, [cookie])
            except SignInError as e:
                log.info("sign-in refused: %s", e)
                return self._send(400, {"error": f"sign-in failed: {e}"})
            except (ProviderError, urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.warning("sign-in: the provider didn't answer: %s", e)
                return self._send(503, {"error": "the sign-in provider can't be reached"})

        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/healthz":
                return self._send(200, {"ok": True})
            if signin is not None and url.path in AUTH_PATHS:
                return self._auth_page(url.path, url.query)
            door = WORK_PATHS.get(url.path)
            if door is None:
                return self._send(404, {"error": "not found"})
            page = url.path == "/work" and workpage.wants_page(self.headers.get("Accept"))
            if (page and signin is not None and not self.headers.get("Authorization")
                    and not signin.session_email(self.headers.get("Cookie"))):
                # A browser without a session goes to sign in, and comes back here.
                where = f"{LOGIN_PATH}?{urllib.parse.urlencode({'next': self.path})}"
                return self._redirect(where, [])
            if page and token and signin is None and not self.headers.get("Authorization"):
                return self._page(401, workpage.no_sign_in(), [("WWW-Authenticate", "Bearer")])
            by = self._who("GET")
            if by is None:
                return None
            if door == "/work":
                only = urllib.parse.parse_qs(url.query).get("set", [None])[0]
                data = build(housed, github, only)
                if page:
                    return self._page(200, workpage.render(data, None if by == "operator" else by))
                return self._send(200, data)
            # /mcp: no server-sent stream; the transport allows refusing it
            return self._send(405, {"error": "POST JSON-RPC to /mcp"})

        def do_POST(self) -> None:  # noqa: N802
            if WORK_PATHS.get(urllib.parse.urlsplit(self.path).path) != "/mcp":
                return self._send(404, {"error": "not found"})
            by = self._who("POST")
            if by is None:
                return None
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > MCP_BODY_MAX:
                return self._send(413 if n > MCP_BODY_MAX else 400, {"error": "a JSON-RPC body is required"})
            try:
                msg = json.loads(self.rfile.read(n))
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "parse error"}})
            if isinstance(msg, list):
                replies = [r for r in (handle_rpc(housed, github, m, by) for m in msg) if r is not None]
                return self._send(200, replies) if replies else self._send(202)
            reply = handle_rpc(housed, github, msg, by)
            return self._send(202) if reply is None else self._send(200, reply)

        def do_DELETE(self) -> None:  # noqa: N802 -- no sessions to end
            self._send(405, {"error": "no sessions"})

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    return Server((host, port), H)


def housed_from(sets: list[Set], env: Mapping[str, str] | None = None) -> list[Housed]:
    in_cluster = bool((os.environ if env is None else env).get("KUBERNETES_SERVICE_HOST"))
    return [Housed(s, StateDir(s.name), in_cluster=in_cluster) for s in sets]


def github_from(env: Mapping[str, str] | None = None) -> GitHub:
    e = os.environ if env is None else env
    return GitHub(token=e.get("GITHUB_TOKEN") or e.get("GH_TOKEN") or None)
