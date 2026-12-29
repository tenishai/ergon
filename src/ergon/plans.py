"""Plans that outlive one run (issue 121): a goal split into issues, kept in cabal's database
(tenishai/cabal issue 581), written by the primus and approved by a person.

`ergon plan new` is an `ergon run` whose job is to write a plan: the primus gets the goal and a note
that says to plan and not to build, calls `propose_plan` and finishes. Nothing in a plan can start until
a person approves it, and only `ergon plan approve` does that: the primus has no tool for it.

`ergon run --plan <id>` works through an approved plan (planrun.py). A run may end with issues left, because it
was stopped or because the rest waits for a person; the next one carries on, since what is left is in cabal.

Files, beside the run's record as the finish file is:

    runs/<id>.plan      what the run is for, `{"mode": "new"}` or `{"mode": "run", "plan": <id>}`, written by
                        ergon, read by the ledger server
    runs/<id>.proposed  one JSON line for each plan the primus proposed, written by the ledger server
    runs/<id>.checks    the checks the primus asked for (`run_check`) and which of them are finished
    plans/new-<sha>.md  the brief of a planning run: the person's header and goal, with the note in front
    plans/<id>.md       the brief of the runs of plan <id>: the same header, with RUN_NOTE as the body
    plans/<id>.goal     the brief the plan was made from, whose header its runs use
    plans/<id>.tried    the issues whose check was tried before their work started
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from .config import BRIEF_FENCE, ConfigError, Set, load_brief
from .state import StateDir

log = logging.getLogger(__name__)

PLAN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
NEEDS = "this cabal has no plans; they need one with tenishai/cabal issue 581"

PLAN_NOTE = """\
This run writes a plan and builds nothing. The goal is below. Read "Planning" in your instructions, find out
what you need to know, call `propose_plan` once the plan is ready, then call `finish`. A person reads the plan
and approves it; another run does the work. The done-check in the header is for the finished goal, not for
this run.

{team}The goal:

"""


RUN_NOTE = """\
This run works through plan {plan}, which a person approved. Read "Working a plan" in your instructions, then
call `plan`: the goal, the issues and where each one stands are there. The done-check in the header is for the
whole goal. ergon runs it once every issue is done.

{team}"""


def plan_file_for(record_path: Path) -> Path:
    return record_path.with_suffix(".plan")


def proposed_file_for(record_path: Path) -> Path:
    return record_path.with_suffix(".proposed")


def checks_file_for(record_path: Path) -> Path:
    return record_path.with_suffix(".checks")


def read_checks(path: Path) -> list[dict[str, Any]]:
    """The checks asked for and not finished, oldest first."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict):
            rows.append(row)
        else:
            log.warning("%s has a line that isn't a check", path)
    finished = {row.get("done") for row in rows}
    return [row for row in rows if row.get("id") and row.get("issue") and row["id"] not in finished]


def write_job(path: Path, job: dict[str, Any]) -> None:
    tmp = path.with_suffix(".plan.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(job, f)
    os.replace(tmp, path)


def read_job(path: Path | str) -> dict[str, Any] | None:
    """What the run is for, or None for a run that isn't about a plan. A file that can't be read
    raises: guessing "an ordinary run" could start work no one approved."""
    try:
        with open(path, encoding="utf-8") as f:
            job = json.load(f)
    except FileNotFoundError:
        return None
    if not isinstance(job, dict) or not isinstance(job.get("mode"), str):
        raise ValueError(f"{path} doesn't say what the run is for")
    return job


def proposed(path: Path) -> list[str]:
    """The ids of the plans a run proposed, oldest first."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    ids = []
    for line in lines:
        try:
            ids.append(str(json.loads(line)["plan"]))
        except (ValueError, KeyError, TypeError):
            log.warning("%s has a line that isn't a plan", path)
    return ids


def _team(s: Set | None, lead: str) -> str:
    """A paragraph with the agents `lead` can send work to. No tool of a primus lists them, and the goal a
    person writes may not name them."""
    names = [f"`{a.name}`" + (f" (in `group:{a.group}`)" if a.group else "")
             for a in (s.agents if s else ()) if a.name != lead and not a.fate]
    return f"The agents you can send work to: {', '.join(names)}.\n\n" if names else ""


def planning_brief(state: StateDir, source: Path, s: Set | None = None) -> Path:
    """The brief `ergon plan new` runs: `source` with PLAN_NOTE in front of its body. The same source gives
    the same file, so a planning run that was cut off resumes, as any run does."""
    head, body, text = _split(source)
    return _write(state, f"new-{hashlib.sha256(text.encode()).hexdigest()[:12]}.md", head + PLAN_NOTE.replace("{team}", _team(s, load_brief(source).agent)) + body)


def _split(source: Path) -> tuple[str, str, str]:
    """(the header with its fences, the body, the whole text) of a brief."""
    text = load_brief(source).text  # refused here, with the person's own path, if it isn't a brief
    lines = text.split("\n")
    end = next(i for i in range(1, len(lines)) if lines[i].rstrip() == BRIEF_FENCE)
    return "\n".join(lines[: end + 1]) + "\n", "\n".join(lines[end + 1:]).strip("\n") + "\n", text


def _write(state: StateDir, name: str, text: str) -> Path:
    folder = state.root / "plans"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


def keep_goal(state: StateDir, plan_id: str, text: str) -> None:
    """Keep the brief a plan was made from: `ergon run --plan` takes its agent, budget and done-check."""
    _write(state, f"{plan_id}.goal", text)


def run_brief(state: StateDir, plan_id: str, source: Path | None, s: Set | None = None) -> Path:
    """The brief of a run of the plan: the header of `source`, or of the brief the plan was made from. A run
    that was cut off resumes, because the same plan and header give the same file."""
    if not PLAN_ID.match(plan_id):
        raise ConfigError(f"{plan_id!r} is not a plan id; `ergon plan list` shows them")
    source = source or state.root / "plans" / f"{plan_id}.goal"
    if not source.is_file():
        raise ConfigError(f"ergon doesn't have the brief plan {plan_id} was made from; give one with --brief "
                          "(its agent, budget and [done] are used)")
    note = RUN_NOTE.format(plan=plan_id, team=_team(s, load_brief(source).agent))
    return _write(state, f"{plan_id}.md", _split(source)[0] + note)
