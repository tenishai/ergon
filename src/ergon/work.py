"""What a set's agents are doing, from cabal's running-tasks list (ergon issue 35).

cabal (tenishai/cabal issue 405) keeps the list of dispatches running now and can drain:
stop starting new work while running tasks finish. `ergon status` shows each agent busy or
idle from it, `ergon down` refuses while anything runs, and `ergon down --drain` asks cabal to
drain and waits. This module is the HTTP client for that, with the operator token
`ergon up` or `ergon run` saved in the set's cabal home.

An older cabal has no such list (HTTP 404). That is reported as `Unsupported`, so callers
can keep today's behaviour there instead of refusing every stop.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .config import LOOPBACK
from .state import StateDir

log = logging.getLogger(__name__)

TIMEOUT_S = 10.0
#: Children that aren't agents: they never hold a task.
INFRA = frozenset({"ergon", "cabal"})


class Unknown(Exception):
    """cabal couldn't say what is running: it's down, refused the token, or answered oddly."""


class Unsupported(Unknown):
    """This cabal predates the running-tasks list (tenishai/cabal issue 405)."""


def is_agent(child: str) -> bool:
    return child not in INFRA and not child.startswith("tunnel-")


def cabal_url(state: StateDir) -> str | None:
    """The cabal URL `ergon up` or `ergon run` wrote into the set's identity.toml, or None if it never ran."""
    path = state.cabal_home / "identity.toml"
    if not path.exists():
        return None
    port = next((line.split("=", 1)[1].strip() for line in path.read_text().splitlines()
                 if line.strip().startswith("port")), "7400")
    return f"http://{LOOPBACK}:{port}"


def _call(state: StateDir, method: str, path: str, body: dict[str, Any] | None = None,
          what: str = "running-tasks list (it needs tenishai/cabal issue 405)") -> dict[str, Any]:
    """One call to cabal's admin API. `what` names the route for the `Unsupported` message (the
    404 of a cabal that lacks it), so a caller that isn't the running-tasks list says its own."""
    base = cabal_url(state)
    if base is None:
        raise Unknown(f"{state.root.name} has never been up, so there is no cabal to ask")
    token_file = state.cabal_home / "token"
    token = token_file.read_text().strip() if token_file.exists() else ""
    if not token:
        raise Unknown(f"no operator token at {token_file}")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    log.debug("cabal %s %s", method, path)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Unsupported(f"this cabal has no {what}") from e
        raise Unknown(f"cabal answered {e.code} to {method} {path}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Unknown(f"couldn't reach cabal at {base}: {e}") from e


def running(state: StateDir) -> dict[str, Any]:
    """cabal's GET /admin/tasks/running: `tasks`, `draining`, `deadline_passed`, ..."""
    return _call(state, "GET", "/admin/tasks/running")


def scheduled(state: StateDir) -> list[dict[str, Any]]:
    """cabal's GET /admin/tasks/scheduled: the tasks waiting for their start (cabal issue 406)."""
    return list(_call(state, "GET", "/admin/tasks/scheduled",
                      what="scheduled-tasks list (it needs tenishai/cabal issue 406)").get("tasks", []))


def input_required(state: StateDir, limit: int = 200) -> list[dict[str, Any]]:
    """cabal's GET /admin/conversations?state=input-required: every task of the set that stopped
    with a question and has not been answered (`cbl task --answer` makes it `scheduled` to start now, and it fails at that start if its agent is down: cabal#531)."""
    body = _call(state, "GET", f"/admin/conversations?state=input-required&limit={limit}",
                 what="open-questions list (GET /admin/conversations)")
    rows = [r for r in body.get("conversations", []) if isinstance(r, dict)]
    if len(rows) >= limit:
        raise Unknown(f"cabal has {limit} or more open questions; the list may be cut short")
    return rows


def reviews(state: StateDir, limit: int = 200) -> list[dict[str, Any]]:
    """cabal's GET /reviews: the set's review runs of pull requests, newest first (cabal 0.9.0)."""
    body = _call(state, "GET", f"/reviews?limit={limit}", what="review runs (GET /reviews)")
    return [r for r in body.get("runs") or [] if isinstance(r, dict)]


def operator_subject(state: StateDir) -> str | None:
    """The `sub` of the operator login in the set's cabal home: what cabal records as the caller of
    everything the primus's ledger tools dispatch (they use this same token). None if unreadable."""
    from .ledger_mcp import token_subject  # stdlib only, so no import cost or cycle

    token_file = state.cabal_home / "token"
    try:
        return token_subject(token_file.read_text().strip())
    except OSError:
        return None


def conversations(state: StateDir, filters: dict[str, str] | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """cabal's GET /admin/conversations with filters (`state`, `target`, `caller`), most recent first,
    cut by cabal at `limit` (200 at most). The filters are a dict because one of them is called `state`."""
    query = urllib.parse.urlencode({"limit": limit, **(filters or {})})
    body = _call(state, "GET", f"/admin/conversations?{query}", what="conversation list (GET /admin/conversations)")
    return [r for r in body.get("conversations", []) if isinstance(r, dict)]


def tree(state: StateDir, task_id: str) -> dict[str, Any]:
    """cabal's GET /admin/tasks/{id}/tree?all=true (cabal 0.7.1, issue 533): the task's root (`root_id`,
    `root_state`, `root_budget`), the metered `spend` charged to it, its `open` descendants
    (submitted, working, scheduled or input-required, each with `task_id`, `agent`, `state`), and
    with `all`, `descendants`: every task under the root in any state, with `updated_at` too."""
    return _call(state, "GET", f"/admin/tasks/{urllib.parse.quote(task_id, safe='')}/tree?all=true",
                 what="task-tree route (GET /admin/tasks/{id}/tree?all=true, cabal 0.7.1)")


def start_drain(state: StateDir, deadline_s: float | None = None) -> dict[str, Any]:
    return _call(state, "POST", "/admin/drain", {"deadline_s": deadline_s})


def cancel_drain(state: StateDir) -> dict[str, Any]:
    return _call(state, "POST", "/admin/drain/cancel")


def busy_by_agent(body: dict[str, Any]) -> dict[str, list[str]]:
    """Task ids per target agent."""
    out: dict[str, list[str]] = {}
    for t in body.get("tasks", []):
        out.setdefault(t["target_agent"], []).append(t["task_id"])
    return out


def describe(tasks: list[dict[str, Any]]) -> list[str]:
    return [f"{t['target_agent']}: task {t['task_id']} ({t.get('state', 'working')}, since "
            f"{(t.get('started_at') or '?')[:19]})" for t in tasks]


def _sleep(seconds: float) -> None:
    """The poll wait; a seam so tests replace it here, not the time module for everyone."""
    time.sleep(seconds)


def wait_idle(state: StateDir, timeout_s: float | None, body: dict[str, Any], poll_s: float = 5.0,
              clock: Callable[[], float] = time.monotonic,
              sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    """With the drain started (`body` is what `start_drain` answered), poll until no task runs
    or `timeout_s` passes. Returns the last body; its `tasks` is empty on success. The caller
    cancels the drain if it gives up, or if this raises."""
    sleep = sleep or _sleep
    deadline = None if timeout_s is None else clock() + timeout_s
    while body.get("tasks"):
        if deadline is not None and clock() >= deadline:
            break
        log.info("waiting for %d task(s) to finish", len(body["tasks"]))
        sleep(poll_s)
        body = running(state)
    return body
