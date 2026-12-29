"""`ergon run --plan <id>`: the run loop's side of a plan (issue 121).

The primus sends the work and cabal keeps the state. What is left for ergon is what neither can do:

- run an issue's check. The primus asks with `run_check`; ergon runs the text the person approved, in a clean
  checkout of the default branch, and reports to cabal the commit, the exit code and a digest of the output.
- try each check before any work is done on its issue. One that passes already proves nothing about the work,
  so the issue is blocked and a person is asked.
- tell the primus when an issue it was waiting for can start.
- say at the end what is left and who acts next.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import plans
from .asks import append_line
from .cabal_client import Cabal, CabalError
from .state import StateDir
from .work import cabal_url

log = logging.getLogger(__name__)

LET_GO_S = 10.0  # how long the end of a run waits for cabal to release the issues of canceled tasks
LOOK_S = 30.0
OWNER_NAME = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", re.I)


class Outcome(Protocol):
    """run.CheckResult, as far as this module reads it."""

    passed: bool
    detail: str
    sha: str | None
    exit_code: int | None
    output_sha256: str | None


def ended(issue: dict[str, Any]) -> bool:
    return issue["state"] in ("done", "dropped")


def name(issue: dict[str, Any]) -> str:
    return f"issue {issue['position']} ({issue['title']})"


def for_lead(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The issues whose next step is the primus's."""
    return [i for i in plan["issues"] if (i.get("next") or {}).get("who") == "lead"]


def left(plan: dict[str, Any]) -> list[str]:
    """One line for each issue that isn't finished: who acts next, and why."""
    out = []
    for i in plan["issues"]:
        if not ended(i):
            step = i.get("next") or {}
            out.append(f"{name(i)} [{i['state']}] next: {step.get('who')}, {step.get('why')}")
    return out


def origin(repo: Path) -> str | None:
    """`owner/name` of the checkout's GitHub origin, or None."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    found = OWNER_NAME.search(r.stdout.strip()) if r.returncode == 0 else None
    return found[1] if found else None


@dataclass
class PlanRun:
    plan_id: str
    state: StateDir
    record_path: Path
    repo: Path  # the brief's done.repo: where checks run
    check: Callable[[str, Callable[[], bool]], Outcome]  # (command, should it stop now) -> what it did
    resumed: bool = False
    say: Callable[[str], None] = print
    look_s: float = LOOK_S
    _stop: threading.Event = field(default_factory=threading.Event)
    _next_look: float = 0.0
    _before: dict[str, bool] | None = None  # issue id -> was it held up (blocked, or not ready) at the last look
    _told_over: bool = False
    _job: threading.Thread | None = None
    _news: list[str] = field(default_factory=list)  # appended by the check's thread; list.append is atomic

    # -- cabal --------------------------------------------------------------------------

    def _cabal(self) -> Cabal:
        url = cabal_url(self.state)
        if url is None:
            raise CabalError("the set has no cabal")
        return Cabal(url, (self.state.cabal_home / "token").read_text().strip())

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        cabal = self._cabal()
        try:
            return cabal.call(method, f"/work{path}", body=body)["plan"]
        except CabalError as e:
            if e.status == 404 and str(e).endswith("Not Found"):
                raise CabalError(plans.NEEDS, 404) from e
            raise

    def read(self) -> dict[str, Any]:
        return self._call("GET", f"/plans/{self.plan_id}")

    def let_go(self) -> None:
        """Cancel the tasks still running on the plan's issues, before the run stops their agents. cabal counts a
        canceled task as stopped; one whose agent died under it is a failed try, and three of those block the issue."""
        held = {i["task_id"] for i in self.read()["issues"] if i["state"] == "claimed"}
        cabal = self._cabal()
        canceled = held & {t["task_id"] for t in cabal.get("/admin/tasks/running")["tasks"]}
        for task in canceled:
            log.info("canceling task %s: the run is over", task)
            cabal.call("POST", f"/admin/tasks/{task}/abort")
        until = time.monotonic() + LET_GO_S
        while canceled and time.monotonic() < until:  # so that the report says where the issues ended up
            time.sleep(0.2)
            canceled &= {i["task_id"] for i in self.read()["issues"] if i["state"] == "claimed"}

    # -- before the primus starts ----------------------------------------------------------

    def try_checks(self, plan: dict[str, Any], should_stop: Callable[[], bool]) -> None:
        """Run the check of each issue no one has worked on, once in the plan's life."""
        path = self.state.root / "plans" / f"{self.plan_id}.tried"
        tried = set(path.read_text().split()) if path.exists() else set()
        for i in plan["issues"]:
            if i["done_kind"] != "check" or i["state"] != "open" or i["failed_tries"] or i["id"] in tried:
                continue
            if should_stop():
                return
            self.say(f"ergon: trying the check of {name(i)} before any work on it")
            res = self._run(i, should_stop)
            if res.passed:
                self._call("POST", f"/issues/{i['id']}/block", {
                    "agent": "ergon",
                    "reason": f"its check already passes at {(res.sha or '')[:12]}, before any work on it. Drop the issue if "
                              "it is done, or unblock it to have it worked on anyway"})
                self.say(f"ergon: {name(i)}: its check already passes, so it waits for you")
            elif res.exit_code is None:
                self.say(f"ergon: {name(i)}: its check couldn't be tried: {res.detail}")
                continue  # not tried: the next run tries it again
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(i["id"] + "\n")

    def _run(self, issue: dict[str, Any], should_stop: Callable[[], bool]) -> Outcome:
        theirs = origin(self.repo)
        if issue["repo"] and theirs and issue["repo"].lower() != theirs.lower():
            from .run import CheckResult

            return CheckResult(False, f"the issue is about {issue['repo']} and the brief's done.repo is {theirs}")
        return self.check(issue["done_check"], should_stop)

    # -- while the run goes on --------------------------------------------------------------

    def busy(self) -> bool:
        """A check is running, or its result hasn't been told yet."""
        return bool(self._news) or (self._job is not None and self._job.is_alive()) or bool(
            plans.read_checks(plans.checks_file_for(self.record_path)))

    def step(self, now: float) -> list[str]:
        """What the primus should hear about now. Call it on every pass; it reads cabal every `look_s`."""
        out = [self._news.pop(0) for _ in range(len(self._news))]
        if self._job is None or not self._job.is_alive():
            waiting = plans.read_checks(plans.checks_file_for(self.record_path))
            if waiting:
                self._job = threading.Thread(target=self._check, args=(waiting[0],), name="plan-check", daemon=True)
                self._job.start()
        if now < self._next_look and not out:
            return out
        self._next_look = now + self.look_s
        try:
            plan = self.read()
        except (CabalError, OSError) as e:
            log.warning("plan: couldn't read %s (%s); will look again", self.plan_id, e)
            return out
        return out + self._changes(plan)

    def _changes(self, plan: dict[str, Any]) -> list[str]:
        """Issues that can start now and couldn't at the last look, and the plan's end. An issue that came
        back from a task isn't said here: the task's end wakes the primus already."""
        now = {i["id"]: i["state"] == "blocked" or (i["state"] == "open" and not i["ready"]) for i in plan["issues"]}
        before, self._before = self._before, now
        out = []
        for i in plan["issues"]:
            if not i["ready"]:
                continue
            if self.resumed if before is None else before.get(i["id"]):
                out.append(f"{name(i)} can start now")
        if plan["state"] in ("done", "abandoned") and not self._told_over:
            self._told_over = True
            out.append(f"the plan is {plan['state']}: finish the run")
        return out

    def _check(self, row: dict[str, Any]) -> None:
        """One check, in a thread of its own: it can take half an hour, and the loop has a set to watch."""
        try:
            issue = next(i for i in self.read()["issues"] if i["id"] == row["issue"])
            res = self._run(issue, self._stop.is_set)
            if self._stop.is_set():
                return  # not finished: a resumed run does it again
            if res.exit_code is None or res.sha is None or res.output_sha256 is None:
                text = f"the check of {name(issue)} couldn't be run: {res.detail}"
            else:
                self._call("POST", f"/issues/{issue['id']}/check", {
                    "command": issue["done_check"], "exit_code": res.exit_code, "sha": res.sha,
                    "output_sha256": res.output_sha256})
                text = (f"the check of {name(issue)} passed at {res.sha[:12]}: the issue is done" if res.passed
                        else f"the check of {name(issue)} failed: {res.detail}")
        except Exception as e:  # noqa: BLE001 -- told to the primus, which can ask again
            log.exception("plan: a check failed to run")
            text = f"the check of issue {row['issue']} couldn't be run or recorded: {e}"
        # Told first: a stop in between tells the primus twice, never not at all.
        self._news.append(text)
        self.say(f"ergon: {text.splitlines()[0]}")
        append_line(plans.checks_file_for(self.record_path), {"done": row["id"]})

    # -- the end ----------------------------------------------------------------------------

    def close(self) -> None:
        """Stop a check that is running; its process group is killed."""
        self._stop.set()
        if self._job is not None:
            self._job.join(timeout=30)
