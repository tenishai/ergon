"""The runner: the part of an agent that takes its dispatches (ergon issue 150).

An agent with a `dispatch.yaml` is two processes. cabal knows only this one, which has no model:

    cabal --task--> runner: check, prepare --brief--> daedalus (the model) --reply--> runner: collect --result--> cabal

`ergon up` starts both: `python -m ergon.runner <the agent's folder>`. A rendered set runs them as two
containers of one pod (k8s.py). It decides nothing about the
work, and names no agent. dispatch.py has the formats and runs the two scripts.

- **Who may ask.** Every request needs a token cabal signed for this agent. The model part accepts a
  different audience, and only this process holds a token for it, so nothing reaches the model
  except through here.
- **What comes back.** The task's metadata holds the result (`ergon_result`), and its message says the
  same in words. The model's own reply isn't in either: cabal stores the task, and a reply can describe
  a problem nobody has fixed. `collect` gets the reply.
- **Stopping.** cabal's cancel, or a shutdown, stops whichever step is running, with what it started.
  cabal gives a cancel four seconds, so one that takes longer is answered `working`, and the task
  itself ends `canceled`.
- **After a crash** the next start removes the workspaces left behind.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from . import dispatch
from .config import LOOPBACK

log = logging.getLogger("ergon.runner")

CARD_PATH = "/.well-known/agent-card.json"
TASKS_PATH = "/a2a/tasks"
MAX_BODY = 1024 * 1024
LEEWAY_S = 30
KEYS_TTL_S = 60.0  # so a key cabal withdraws stops working here
KEYS_REFETCH_S = 10.0  # at most this often for a token whose key we don't have
CANCEL_ANSWER_S = 3.0  # cabal waits 4
STOPPED_S = 5.0  # how long the model part gets to answer once told to stop
CLOSE_S = 8.0  # the supervisor kills us after 10
_POLL_S = 0.2

# Straight to this machine, whatever HTTP_PROXY says.
_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class Unauthorized(Exception):
    """The token doesn't check out. The message never holds it."""


class Keys:
    """Checks a bearer token as daedalus does: cabal's signature, issuer, audience and times."""

    def __init__(self, jwks_url: str, issuer: str, audience: str) -> None:
        self.jwks_url, self.issuer, self.audience = jwks_url, issuer, audience
        self._lock = threading.Lock()
        self._keys: KeySet | None = None
        self._at = 0.0

    def _get(self, max_age: float) -> KeySet:
        with self._lock:
            if self._keys is None or time.monotonic() - self._at >= max_age:
                try:
                    with _open(self.jwks_url, timeout=5) as r:
                        self._keys = KeySet.import_key_set(json.load(r))
                except (OSError, ValueError, JoseError) as e:
                    raise Unauthorized(f"cabal's keys can't be read: {type(e).__name__}") from None
                self._at = time.monotonic()
            return self._keys

    def sub(self, header: str | None) -> str:
        """Who the token names."""
        scheme, _, token = (header or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise Unauthorized("a bearer token is required")
        claims: dict[str, Any] = {}
        for max_age in (KEYS_TTL_S, KEYS_REFETCH_S):
            try:
                claims = jwt.decode(token.strip(), self._get(max_age), algorithms=["RS256"]).claims
                break
            except (JoseError, ValueError):
                continue  # perhaps signed with a key newer than ours
        now, sub, exp, iat = time.time(), claims.get("sub"), claims.get("exp"), claims.get("iat")
        if not claims:
            raise Unauthorized("the signature doesn't check out")
        if claims.get("iss") != self.issuer or claims.get("aud") != self.audience:
            raise Unauthorized("the token isn't for this agent")
        if not isinstance(exp, (int, float)) or not isinstance(iat, (int, float)) or now > exp + LEEWAY_S or iat > now + LEEWAY_S:
            raise Unauthorized("the token has expired, or isn't valid yet")
        if not isinstance(sub, str) or not sub:
            raise Unauthorized("the token names nobody")
        return sub


def _message(role: str, text: str) -> dict[str, Any]:
    return {"kind": "message", "role": role, "parts": [{"kind": "text", "text": text}]}


class Model:
    """The model part: this agent's daedalus, which only the runner has a token for."""

    def __init__(self, url: str, token: str | Path) -> None:
        """`token` is the token, or a file that holds the current one: in a rendered set, cabal's pod
        renews it there (k8s_login.py)."""
        self.url, self._token = url, token

    def _post(self, path: str, body: Any, timeout: float) -> dict[str, Any]:
        token = self._token.read_text().strip() if isinstance(self._token, Path) else self._token
        req = urllib.request.Request(self.url + path, json.dumps(body).encode(), {
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with _open(req, timeout=timeout) as r:
            got = json.load(r)
        if not isinstance(got, dict):
            raise ValueError("not a task")
        return got

    def card(self) -> bytes:
        """The agent's card, once a dispatch could reach the model: a rendered set's pod isn't ready before
        its token is there, so no scan is run for a model that can't be asked."""
        if isinstance(self._token, Path):
            self._token.read_text()
        with _open(self.url + CARD_PATH, timeout=5) as r:
            return r.read()

    def judge(self, brief: str, metadata: dict[str, Any], timeout: float, stop: threading.Event) -> str:
        """The agent's reply to the brief. StepFailed if it fails or runs out of time, Canceled if
        `stop` is set; in both of those it has been told to stop."""
        task_id = uuid.uuid4().hex
        task = {"kind": "task", "id": task_id, "status": {"state": "submitted", "message": _message("user", brief)},
                "history": [], "metadata": metadata}
        answers: queue.SimpleQueue[Any] = queue.SimpleQueue()

        def ask() -> None:
            try:
                answers.put(self._post(TASKS_PATH, task, timeout + 60))
            except urllib.error.HTTPError as e:
                log.error("the agent answered HTTP %d: %s", e.code, e.read(2000).decode(errors="replace"))
                answers.put(dispatch.StepFailed(f"the agent answered HTTP {e.code}"))
            except (OSError, ValueError) as e:
                answers.put(dispatch.StepFailed(f"the agent didn't answer: {type(e).__name__}"))

        threading.Thread(target=ask, daemon=True).start()
        deadline = time.monotonic() + timeout
        while True:
            try:
                got = answers.get(timeout=_POLL_S)
                break
            except queue.Empty:
                if stop.is_set() or time.monotonic() >= deadline:
                    self._stop(task_id, answers)
                    if stop.is_set():
                        raise dispatch.Canceled("the agent") from None
                    raise dispatch.StepFailed(f"the agent ran out of time ({timeout:.0f}s)") from None
        if isinstance(got, Exception):
            raise got
        status = got.get("status") if isinstance(got.get("status"), dict) else {}
        state, said = status.get("state"), status.get("message")
        parts = said.get("parts") if isinstance(said, dict) else None
        text = "\n".join(p["text"] for p in parts or [] if isinstance(p, dict) and isinstance(p.get("text"), str))
        if state != "completed":
            # Its words go to our log only, as a reply does to collect only.
            log.error("the agent ended %s: %s", state, text)
            raise dispatch.StepFailed(f"the agent ended {state}")
        return text

    def _stop(self, task_id: str, answers: queue.SimpleQueue[Any]) -> None:
        try:
            self._post(f"{TASKS_PATH}/{task_id}/cancel", {}, STOPPED_S)
            answers.get(timeout=STOPPED_S)
        except (OSError, ValueError, queue.Empty) as e:
            log.error("the agent may still be working on what it was told to stop: %s", type(e).__name__)


@dataclass
class Work:
    """One dispatch being done."""
    task_id: str
    sub: str
    target: str = ""
    state: str = "working"
    stop: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)


class Runner:
    def __init__(self, spec: dispatch.Spec, work_dir: Path, model: Model) -> None:
        self.spec, self.work_dir, self.model = spec, work_dir, model
        self._lock = threading.Lock()
        self._works: dict[str, Work] = {}
        self._closing = False
        self._answering = 0
        self._answered = threading.Condition(self._lock)
        work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for left in work_dir.glob(dispatch.WORKSPACE_PREFIX + "*"):
            log.warning("removing %s, left by a run that was cut off", left)
            dispatch.remove_workspace(left)

    # -- a dispatch -----------------------------------------------------------------------
    def take(self, task: Any, sub: str) -> tuple[int, dict[str, Any]]:
        """Do one task to its end. (HTTP status, body)."""
        task_id = task.get("id") if isinstance(task, dict) else None
        if not isinstance(task_id, str) or not task_id or not isinstance(task.get("metadata", {}), dict):
            return 422, {"error": "the body isn't an A2A task"}
        work = Work(task_id, sub)
        with self._lock:
            if self._closing:
                return 503, {"error": "shutting down"}
            if task_id in self._works:
                return 409, {"error": f"task {task_id!r} is already running"}
            self._works[task_id] = work
        started = time.monotonic()
        try:
            result, why = self._do(work, task.get("metadata", {}))
            work.state = "completed" if result.outcome in ("done", "nothing_to_judge") else "failed"
            log.info("task %s for %s on %s: %s in %.0fs%s", task_id, sub, result.target or "no target", result.outcome,
                     time.monotonic() - started, f" ({why})" if why else "")
            text = result.summary() + (f"\n{why}" if why else "")
            return 200, self._answer(task, work.state, text, {dispatch.RESULT_KEY: result.to_json()})
        except dispatch.Canceled:
            work.state = "canceled"
            log.info("task %s for %s: canceled after %.0fs", task_id, sub, time.monotonic() - started)
            return 200, self._answer(task, "canceled", "canceled by the caller")
        finally:
            with self._lock:
                del self._works[task_id]
            work.done.set()

    def _do(self, work: Work, metadata: dict[str, Any]) -> tuple[dispatch.Result, str]:
        """(the result, why it isn't a good one)."""
        spec = self.spec

        def ended(outcome: str, why: str, seconds: dict[str, int] | None = None) -> tuple[dispatch.Result, str]:
            nothing = "nothing was judged" if outcome != "collect_failed" else "the agent finished, but its result can't be read"
            return dispatch.Result(spec.agent, work.target, outcome, (nothing,), seconds=seconds or {}), why

        try:
            if dispatch.METADATA_KEY not in metadata:
                raise dispatch.Refused(f"{spec.agent} takes a dispatch, not a message: use `ergon dispatch {spec.agent} "
                                       "--target ...`, or give a [[schedule]] a target")
            req = dispatch.from_record(spec, metadata[dispatch.METADATA_KEY])
            with self._lock:
                if other := next((w.task_id for w in self._works.values() if w.target == req.target), None):
                    raise dispatch.Refused(f"task {other} is already running on {req.target}")
                work.target = req.target
        except dispatch.Refused as e:
            return ended("refused", str(e))
        log.info("task %s for %s on %s: %s", work.task_id, work.sub, req.target, json.dumps(dict(req.options)))
        seconds: dict[str, int] = {}

        def timed(step: str, fn: Callable[[], Any]) -> Any:
            began = time.monotonic()
            try:
                return fn()
            finally:
                seconds[step] = round(time.monotonic() - began)

        step, workspace = "prepare", dispatch.make_workspace(self.work_dir)
        try:
            brief, reply = timed(step, lambda: dispatch.prepare(spec, req, workspace, work.stop)), None
            if brief is not None:
                step = "judge"
                # Only cabal's own keys: another key could be one daedalus acts on.
                ours = {k: v for k, v in metadata.items() if k.startswith("cabal_")}
                reply = timed(step, lambda: self.model.judge(brief, ours, spec.judge_timeout, work.stop))
            step = "collect"
            return dispatch.collect(spec, req, workspace, reply, seconds, work.stop), ""
        except dispatch.StepFailed as e:
            return ended(f"{step}_failed", str(e), seconds)
        finally:
            dispatch.remove_workspace(workspace)

    def _answer(self, task: dict[str, Any], state: str, text: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        status = task.get("status")
        asked = status.get("message") if isinstance(status, dict) else None
        history = task["history"] if isinstance(task.get("history"), list) else []
        said = _message("agent", text)
        return {"kind": "task", "id": task["id"], "contextId": task.get("contextId") or task["id"],
                "status": {"state": state, "message": said},
                "history": [*history, *([asked] if isinstance(asked, dict) else []), said],
                "metadata": {**task.get("metadata", {}), **(extra or {})}}

    # -- stopping -------------------------------------------------------------------------
    def cancel(self, task_id: str, sub: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            work = self._works.get(task_id)
        if work is None or work.sub != sub:
            return 404, {"error": f"no task {task_id!r} of yours is running"}
        work.stop.set()
        work.done.wait(CANCEL_ANSWER_S)
        # It may have finished as it was told to stop; then this says so, and its result stands.
        return 200, {"kind": "task", "id": task_id, "contextId": task_id, "status": {"state": work.state}, "metadata": {}}

    @contextmanager
    def answering(self) -> Iterator[None]:
        """Around a request until its answer is sent, so close() doesn't cut the answer off."""
        with self._answered:
            self._answering += 1
        try:
            yield
        finally:
            with self._answered:
                self._answering -= 1
                self._answered.notify_all()

    def close(self) -> None:
        """Stop everything, and wait until every caller has its answer."""
        with self._answered:
            self._closing = True
            for w in self._works.values():
                w.stop.set()
            if not self._answered.wait_for(lambda: not self._answering, CLOSE_S):
                log.error("%d requests had no answer after %.0fs; still working: %s", self._answering, CLOSE_S,
                          ", ".join(self._works) or "none")


def serve(runner: Runner, keys: Keys, port: int, host: str = LOOPBACK) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        server_version = "ergon-runner"
        timeout = 30  # for a caller that stops sending; no limit applies while a task runs

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log.debug("%s %s", self.address_string(), format % args)

        def _send(self, status: int, data: bytes) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError as e:
                log.warning("the caller had gone before its answer: %s", type(e).__name__)

        def _json(self, status: int, body: dict[str, Any]) -> None:
            self._send(status, json.dumps(body).encode())

        def do_GET(self) -> None:
            if self.path != CARD_PATH:
                return self._json(404, {"error": "not found"})
            try:
                card = runner.model.card()
            except OSError as e:
                return self._json(502, {"error": f"the agent isn't answering: {type(e).__name__}"})
            self._send(200, card)

        def do_POST(self) -> None:
            try:
                sub = keys.sub(self.headers.get("Authorization"))
            except Unauthorized as e:
                log.warning("refused a request: %s", e)
                return self._json(401, {"error": str(e)})
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= MAX_BODY:
                    return self._json(413, {"error": f"the body is over {MAX_BODY} bytes, or its length is wrong"})
                raw = self.rfile.read(size)
                task = json.loads(raw) if self.path == TASKS_PATH else None
            except (ValueError, TimeoutError):
                return self._json(400, {"error": "the body isn't JSON"})
            if self.path == TASKS_PATH:
                with runner.answering():
                    return self._json(*self._take(task, sub))
            head, _, tail = self.path.rpartition("/")
            if tail == "cancel" and head.startswith(TASKS_PATH + "/"):
                with runner.answering():
                    return self._json(*runner.cancel(head.removeprefix(TASKS_PATH + "/"), sub))
            self._json(404, {"error": "not found"})

        def _take(self, task: Any, sub: str) -> tuple[int, dict[str, Any]]:
            try:
                return runner.take(task, sub)
            except Exception as e:  # noqa: BLE001 -- one task's failure mustn't take the others down
                log.exception("a task failed in the runner")
                return 500, {"error": f"the runner failed: {type(e).__name__}"}

    server = ThreadingHTTPServer((host, port), H)
    server.daemon_threads = True
    server.block_on_close = False  # close() waits for the tasks, for a bounded time
    return server


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    folder = Path((argv or sys.argv[1:])[0])
    env = os.environ
    host = env.get("ERGON_RUNNER_HOST", LOOPBACK)
    try:
        spec = dispatch.load(folder, env["ERGON_AGENT"])
        token = Path(env["ERGON_JUDGE_TOKEN_FILE"]) if "ERGON_JUDGE_TOKEN_FILE" in env else env["ERGON_JUDGE_TOKEN"]
        runner = Runner(spec, Path(env["ERGON_WORK_DIR"]), Model(env["ERGON_JUDGE_URL"], token))
        server = serve(runner, Keys(env["ERGON_JWKS_URL"], env["ERGON_ISSUER"], env["ERGON_AUDIENCE"]),
                       int(env["ERGON_RUNNER_PORT"]), host)
    except (dispatch.Refused, KeyError, OSError) as e:
        print(f"ergon.runner: {e!r}", file=sys.stderr)
        return 78
    for sig in (signal.SIGTERM, signal.SIGINT):
        # From another thread: shutdown() waits for serve_forever, which this handler interrupts.
        signal.signal(sig, lambda *_: threading.Thread(target=server.shutdown).start())
    log.info("%s takes dispatches on %s:%d", spec.agent, host, server.server_address[1])
    server.serve_forever(poll_interval=_POLL_S)
    runner.close()
    server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
