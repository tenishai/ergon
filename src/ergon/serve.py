"""`ergon serve`: what the sets this ergon houses are doing, as `GET /work` and as MCP tools at
`/mcp` (ergon issues 48 and 49).

Both doors call `build()`, so the Work page and a chat can't disagree about what is in flight.
Nothing is stored: every request reads the sources afresh.

- cabal (the set's own, with the operator login in the set's cabal home): review runs, running
  tasks, tasks waiting on a question, groups;
- the seats: pods in the set's namespace when this ergon runs in the cluster beside a rendered set
  (a ServiceAccount that can list pods), else the processes `ergon up` recorded;
- GitHub: a PR's title, state and checks, cached for `GITHUB_CACHE_S` (GITHUB_TOKEN or GH_TOKEN
  if set; without one only public repositories answer).

A source that fails is named in the set's `errors` and its fields come back empty, never stale.

A work item is keyed by its PR (`owner/repo#N`) once cabal has a review run for it. A task with no
review run (a wright coding, or a question) is keyed by its cabal task id: cabal's task rows carry
no PR, so v1 doesn't join a wright's task to the PR it later opens.

The MCP wire is JSON-RPC over HTTP POST, answered as `application/json` (the Streamable HTTP
transport without a stream), written by hand for the reason ledger_mcp.py gives (issue 4). Every
tool here only reads.

Security: off loopback the server refuses to start without ERGON_SERVE_TOKEN, and with a token
every request but /healthz must carry it as a bearer. On loopback without a token, a request
whose Host or browser Origin isn't loopback is refused, so a web page can't read it through DNS
rebinding. The cabal operator token is never sent anywhere but cabal.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import work
from .cabal_client import Cabal, CabalError
from .config import LOOPBACK_HOSTS, Set
from .k8s import SET_LABEL
from .state import StateDir

log = logging.getLogger(__name__)

TOKEN_ENV = "ERGON_SERVE_TOKEN"
DEFAULT_LISTEN = "127.0.0.1:8090"
GITHUB_API = "https://api.github.com"
GITHUB_CACHE_S = 60.0
#: Review runs that ended this long ago are left out (open ones always show).
WINDOW = timedelta(days=7)
REVIEWS_LIMIT = 100
#: The most of one reply `get_work` returns.
REPLY_MAX = 4000
MCP_BODY_MAX = 1_000_000
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
#: cabal's caller for the seat tasks a review run dispatches.
REVIEW_CALLER = "cabal:reviews"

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
    parts = ((result.get("status") or {}).get("message") or {}).get("parts") or []
    return "\n".join(str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text"))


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
        # Never through HTTPS_PROXY: in a rendered set that is the egress proxy, which refuses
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
    if state in ("merged", "unmerged", "canceled"):
        since = _when(item.get("since"))
        return "done_today" if since and since >= today else None
    if state in ("approved", "failed", "question"):
        return "needs_you"
    return "in_progress"


def build_set(h: Housed, github: GitHub, now: datetime | None = None) -> dict[str, Any]:
    """One set's block of `GET /work`: seats, items grouped, and the sources that failed."""
    now = now or datetime.now(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    errors: list[dict[str, str]] = []
    out: dict[str, Any] = {"set": h.set.name, "seats": [], "items": {g: [] for g in GROUPS}, "errors": errors}

    try:
        out["seats"] = h.seats(now)
    except SourceError as e:
        errors.append({"source": "seats", "detail": str(e)})

    items: list[dict[str, Any]] = []
    running: list[dict[str, Any]] = []
    try:
        cabal = h.cabal()
        runs = cabal.get("/reviews", limit=REVIEWS_LIMIT).get("runs", [])
        running = [t for t in cabal.get("/admin/tasks/running").get("tasks", []) if isinstance(t, dict)]
        questions = cabal.get("/admin/conversations", state="input-required", limit=200).get("conversations", [])
    except (SourceError, CabalError) as e:
        errors.append({"source": "cabal", "detail": str(e)})
        runs, running, questions = [], [], []  # all or nothing: a part read before the failure is dropped too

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

    for q in questions:
        items.append({"key": q.get("task_id"), "kind": "task", "title": "", "state": "question",
                      "who": q.get("target_agent"), "waiting_on": ["your answer"], "since": q.get("updated_at"),
                      "question": _cut(str(q.get("result_snippet") or ""), 500), "github": None, "review": None})
    for t in running:
        if t.get("task_id") in step_of or t.get("caller_agent") == REVIEW_CALLER:
            continue
        items.append({"key": t.get("task_id"), "kind": "task", "title": "", "state": t.get("state", "working"),
                      "who": t.get("target_agent"), "waiting_on": [], "since": t.get("started_at"),
                      "github": None, "review": None})

    gh_failed = False
    for item in items:
        if item["kind"] != "pr" or gh_failed:
            continue
        repo, _, num = item["key"].rpartition("#")
        try:
            item["github"] = github.pr(repo, int(num))
            item["title"] = item["github"]["title"]
        except SourceError as e:
            errors.append({"source": "github", "detail": str(e)})
            # A missing PR is that PR's alone; anything else (rate limit, network, a bad token)
            # would repeat for every PR, so the rest are left empty.
            gh_failed = e.status != 404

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
                      **{g: [{k: i.get(k) for k in keep} for i in b["items"][g]] for g in GROUPS}}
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
                conv = h.cabal().get(f"/admin/conversations/{urllib.parse.quote(key, safe='')}").get("conversation")
            except (SourceError, CabalError):
                continue
            if conv:
                return {"set": h.set.name, "key": key, "state": conv.get("state"), "who": conv.get("target_agent"),
                        "reply": _cut(_reply_text(conv.get("result")))}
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
        replies = {}
        for st in run.get("steps") or []:
            if st.get("task_id"):
                try:
                    conv = cabal.get(f"/admin/conversations/{st['task_id']}").get("conversation") or {}
                    replies[st.get("seat")] = _cut(_reply_text(conv.get("result")))
                except CabalError as e:
                    replies[st.get("seat")] = f"(unreadable: {e})"
        out["replies"] = replies
    else:
        try:
            conv = cabal.get(f"/admin/conversations/{item['key']}").get("conversation") or {}
            out["reply"] = _cut(_reply_text(conv.get("result")))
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
        out.append({"set": h.set.name, "groups": groups, "seats": block["seats"], "errors": block["errors"]})
    return {"sets": out}


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_SET = {"type": "string", "description": "one set's name; all sets when left out"}
TOOLS: list[dict[str, Any]] = [
    {"name": "list_work", "description": "Work in flight, grouped as needs_you, in_progress and done_today. "
     "A PR item's key is owner/repo#N; a task's key is its id.",
     "inputSchema": _schema({"set": _SET}, [])},
    {"name": "get_work", "description": "One work item by key: state, who has it, the PR and its checks, "
     "and each reviewer's reply (or the task's reply or question).",
     "inputSchema": _schema({"key": {"type": "string"}, "set": _SET}, ["key"])},
    {"name": "list_workers", "description": "Groups and seats that can take work, each seat's status and what "
     "it is working on.",
     "inputSchema": _schema({"set": _SET}, [])},
]
_FUNCS = {"list_work": list_work, "get_work": get_work, "list_workers": list_workers}
_ARGS = {t["name"]: (set(t["inputSchema"]["properties"]), set(t["inputSchema"]["required"])) for t in TOOLS}


def call_tool(housed: list[Housed], github: GitHub, name: str, args: Any) -> tuple[str, bool]:
    """(text, is_error) for one tools/call."""
    if name not in _FUNCS:
        return f"unknown tool {name}", True
    if not isinstance(args, dict):
        return "arguments must be an object", True
    allowed, required = _ARGS[name]
    if set(args) - allowed or required - set(args) or not all(isinstance(v, str) for v in args.values()):
        return f"{name} takes string arguments {sorted(allowed)}, requires {sorted(required)}", True
    try:
        return json.dumps(_FUNCS[name](housed, github, **args)), False
    except (ToolError, CabalError, SourceError) as e:
        return str(e), True
    except Exception as e:  # noqa: BLE001 -- a tool never takes the server down
        log.exception("tool %s failed", name)
        return f"{name} failed: {e.__class__.__name__}", True


def handle_rpc(housed: list[Housed], github: GitHub, msg: Any) -> dict[str, Any] | None:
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
        result = {"tools": TOOLS}
    elif method == "tools/call":
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
        text, is_error = call_tool(housed, github, str(params.get("name")), params.get("arguments") or {})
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


def check_listen(host: str, token: str | None) -> None:
    """Off loopback, a token is required."""
    if host not in LOOPBACK_HOSTS and not token:
        raise ValueError(f"ergon serve listens on {host}, off loopback, so it needs a token in {TOKEN_ENV}")


def _loopback_host(host_header: str) -> bool:
    """A Host header naming loopback. A page that rebound its own name to 127.0.0.1 still sends that
    name here, and its same-origin GETs carry no Origin, so this is the check that stops it."""
    return (urllib.parse.urlsplit("//" + host_header).hostname or "") in LOOPBACK_HOSTS


def _loopback_origin(origin: str) -> bool:
    host = urllib.parse.urlsplit(origin).hostname or ""
    return host in LOOPBACK_HOSTS


def make_server(housed: list[Housed], github: GitHub, host: str, port: int, token: str | None) -> ThreadingHTTPServer:
    check_listen(host, token)

    class H(BaseHTTPRequestHandler):
        server_version = "ergon-serve"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- the base class's name
            log.debug("%s %s", self.address_string(), format % args)

        def _send(self, status: int, body: Any = None) -> None:
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self) -> bool:
            if token:
                got = self.headers.get("Authorization", "")
                if not hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                    self._send(401, {"error": "a bearer token is required"})
                    return False
            else:
                host_header = self.headers.get("Host")
                if host_header is not None and not _loopback_host(host_header):
                    self._send(403, {"error": "host refused"})
                    return False
                origin = self.headers.get("Origin")
                if origin and not _loopback_origin(origin):
                    self._send(403, {"error": "origin refused"})
                    return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/healthz":
                return self._send(200, {"ok": True})
            if not self._allowed():
                return None
            if url.path == "/work":
                only = urllib.parse.parse_qs(url.query).get("set", [None])[0]
                return self._send(200, build(housed, github, only))
            if url.path == "/mcp":  # no server-sent stream: the transport allows refusing it
                return self._send(405, {"error": "POST JSON-RPC to /mcp"})
            return self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if urllib.parse.urlsplit(self.path).path != "/mcp":
                return self._send(404, {"error": "not found"})
            if not self._allowed():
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
                replies = [r for r in (handle_rpc(housed, github, m) for m in msg) if r is not None]
                return self._send(200, replies) if replies else self._send(202)
            reply = handle_rpc(housed, github, msg)
            return self._send(202) if reply is None else self._send(200, reply)

        def do_DELETE(self) -> None:  # noqa: N802 -- no sessions to end
            self._send(405, {"error": "no sessions"})

    return ThreadingHTTPServer((host, port), H)


def housed_from(sets: list[Set], env: Mapping[str, str] | None = None) -> list[Housed]:
    in_cluster = bool((os.environ if env is None else env).get("KUBERNETES_SERVICE_HOST"))
    return [Housed(s, StateDir(s.name), in_cluster=in_cluster) for s in sets]


def github_from(env: Mapping[str, str] | None = None) -> GitHub:
    e = os.environ if env is None else env
    return GitHub(token=e.get("GITHUB_TOKEN") or e.get("GH_TOKEN") or None)
