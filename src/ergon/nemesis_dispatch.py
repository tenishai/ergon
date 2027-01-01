"""Nemesis's two dispatch scripts (dispatch.py): `python -m ergon.nemesis_dispatch prepare|collect <file>`.

`prepare` scans the target and writes the brief, or exits 3 when nothing waits for a verdict and no
flaw was asked about. `collect` lists the verdicts she gave, by id: what she found stays in the
set's own folder, because cabal stores a result.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import nemesis
from .dispatch import NOTHING_TO_JUDGE
from .state import StateDir

#: The `look_for` choices of her dispatch.yaml. Fixed, because free text would be instructions.
LOOK_FOR = {
    "leaked-secrets": "Can a key, token or password reach a log line, an error message, a stored result or a process's arguments?",
    "missing-checks": "Is there a route, tool or command that reads or changes something without checking who is asking?",
    "outside-input": "Can input from outside reach a shell command, a database query, a file path, a template or a request "
                     "to another host without a check?",
    "cross-site-requests": "Can a web page the user happens to visit make their browser change something here?",
}
#: What prepare leaves in the workspace for collect.
RUN = "run.json"
MAX_LINES = 50


def _target(given: dict[str, Any]) -> tuple[str, str]:
    """(the set whose findings these are, the one repository or "")."""
    kind, _, name = given["target"].partition(":")
    ours = os.environ.get("ERGON_SET", "")
    if kind == "set":
        if ours and name != ours:
            raise nemesis.NemesisError(f"this Nemesis keeps the findings of set {ours}, not {name}")
        return name, ""
    if not ours:
        raise nemesis.NemesisError("which set's findings? Give --set, or set ERGON_SET")
    return ours, name


def prepare(given: dict[str, Any]) -> int:
    set_name, repo = _target(given)
    store = nemesis.Store(StateDir(set_name).nemesis)
    cfg = nemesis.load_config(store.home / "nemesis.toml")
    if missing := nemesis.missing_tools(cfg):
        raise nemesis.NemesisError(f"not installed: {', '.join(missing)}")
    began = nemesis._now()
    new, problems = nemesis.scan(store, cfg, full=given["options"]["full"], only=repo)
    for p in problems:
        print(p, file=sys.stderr)
    # The name as GitHub writes it, which is how the store has it.
    repo = next((r["name"] for r in store.repos() if r["name"].casefold() == repo.casefold()), "") if repo else ""
    waiting, question = store.groups(verdicts=["new"], repo=repo), LOOK_FOR.get(given["options"]["look_for"])
    print(f"{new} new findings, {len(waiting)} groups waiting for a verdict", file=sys.stderr)
    Path(RUN).write_text(json.dumps({"since": nemesis._now(), "repo": repo, "problems": problems,
                                     "partly": store.notes(began, repo),
                                     "commit": nemesis.commit(store, repo) if repo else ""}))
    if not waiting and not question:
        return NOTHING_TO_JUDGE
    where = f"the repository {repo}" if repo else "every repository"
    brief = []
    if waiting:
        brief.append(f"Go through the new findings in {where}: {len(waiting)} groups have no verdict."
                     + (f' Give `pending` the repo "{repo}"; leave the others alone.' if repo else ""))
    if question:
        brief.append(f"{'Then read' if waiting else 'Read'} {where} for one kind of flaw. {question}")
    Path("brief.md").write_text("\n\n".join(brief) + "\n")
    return 0


def collect(given: dict[str, Any]) -> int:
    set_name, _ = _target(given)
    store, run = nemesis.Store(StateDir(set_name).nemesis), json.loads(Path(RUN).read_text())
    repo, not_checked = run["repo"], run["problems"][:MAX_LINES]
    if (more := len(run["problems"]) - MAX_LINES) > 0:
        not_checked.append(f"{more} more problems; the runner's log has them")
    if left := len(store.groups(verdicts=["new"], repo=repo)):
        not_checked.append(f"{left} groups still have no verdict")
    # A scanner skips some files every night, so that is said and doesn't make the run a failed one.
    complete, partly = not not_checked, run["partly"]
    not_checked += partly[:MAX_LINES]
    if (more := len(partly) - MAX_LINES) > 0:
        not_checked.append(f"{more} more repositories have files not checked in full")
    evidence = [f"ergon nemesis --set {set_name} list" + (f" --repo {repo}" if repo else "")]
    if given["reply"]:
        # Her own words describe unfixed problems, so they stay here, readable only by the owner.
        saved = store.home / "last-reply.md"
        saved.touch(mode=0o600)
        saved.write_text(store.mask(Path(given["reply"]).read_text()))
        evidence.append(str(saved))
    settled = store.settled(run["since"], repo) if given["reply"] else []
    Path(given["out"]).write_text(json.dumps({
        "commit": run["commit"], "evidence": evidence, "not_checked": not_checked, "complete": complete,
        "findings": [{"id": r["grp"], "severity": r["severity"], "status": r["verdict"]} for r in settled]}))
    return 0


def main(argv: list[str]) -> int:
    step, given = {"prepare": prepare, "collect": collect}[argv[0]], json.loads(Path(argv[1]).read_text())
    try:
        return step(given)
    except nemesis.NemesisError as e:
        print(f"nemesis: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
