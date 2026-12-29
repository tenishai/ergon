"""Plans that outlive one run (issue 121): a goal split into issues, kept in cabal's database
(tenishai/cabal issue 581), written by the primus and approved by a person.

`ergon plan new` is an `ergon run` whose job is to write a plan: the primus gets the goal and a note
that says to plan and not to build, calls `propose_plan` and finishes. Nothing in a plan can start until
a person approves it, and only `ergon plan approve` does that: the primus has no tool for it.

Files, beside the run's record as the finish file is:

    runs/<id>.plan      what the run is for, `{"mode": "new"}`, written by ergon, read by the ledger server
    runs/<id>.proposed  one JSON line for each plan the primus proposed, written by the ledger server
    plans/new-<sha>.md  the brief of a planning run: the person's header and goal, with the note in front
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from .config import BRIEF_FENCE, load_brief
from .state import StateDir

log = logging.getLogger(__name__)

NEEDS = "this cabal has no plans; they need one with tenishai/cabal issue 581"

PLAN_NOTE = """\
This run writes a plan and builds nothing. The goal is below. Read "Planning" in your instructions, find out
what you need to know, call `propose_plan` once the plan is ready, then call `finish`. A person reads the plan
and approves it; another run does the work. The done-check in the header is for the finished goal, not for
this run.

The goal:

"""


def plan_file_for(record_path: Path) -> Path:
    return record_path.with_suffix(".plan")


def proposed_file_for(record_path: Path) -> Path:
    return record_path.with_suffix(".proposed")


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


def planning_brief(state: StateDir, source: Path) -> Path:
    """The brief `ergon plan new` runs: `source` with PLAN_NOTE in front of its body. The same source gives
    the same file, so a planning run that was cut off resumes, as any run does."""
    text = load_brief(source).text  # refused here, with the person's own path, if it isn't a brief
    lines = text.split("\n")
    end = next(i for i in range(1, len(lines)) if lines[i].rstrip() == BRIEF_FENCE)
    out = "\n".join(lines[: end + 1]) + "\n" + PLAN_NOTE + "\n".join(lines[end + 1:]).strip("\n") + "\n"
    folder = state.root / "plans"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / f"new-{hashlib.sha256(text.encode()).hexdigest()[:12]}.md"
    path.write_text(out, encoding="utf-8")
    return path
