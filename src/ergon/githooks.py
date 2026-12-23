"""Commit hooks for the agents ergon runs (ergon issue 61).

Our own checkouts run three commit checks as git hooks, through tenishai/agents'
scripts/pre-commit.hook.sh as core.hooksPath: check_staged_symlinks.sh and
check_comment_blocks.sh before a commit, check_commit_msg_paths.sh on its message. Each
target repo carries its own copies under scripts/, and the loader runs whatever it finds.

ergon points core.hooksPath at a copy of LOADER for every agent that isn't a Fate, so a
wright's commits get the same checks. One difference from the agents loader: that one runs
a repo's checks only after `git config --local` opts the repo in, because a cloned repo must
not run its own scripts on a person's machine at their next commit. A wright already runs
each repo's test suite, so running the repo's check scripts gives it nothing new; ergon's
loader needs no opt-in.
"""
from __future__ import annotations

from pathlib import Path

#: The names git runs the loader under. pre-merge-commit, because git runs it, not
#: pre-commit, for a merge commit.
NAMES = ("pre-commit", "pre-merge-commit", "commit-msg")

LOADER = """#!/usr/bin/env bash
# ergon's commit hooks for an agent's checkouts (ergon issue 61; src/ergon/githooks.py).
# Runs the repo's own scripts/check_*.sh, as tenishai/agents' pre-commit.hook.sh does, with
# no per-repo opt-in. A repo without the scripts is not checked.
set -uo pipefail
top=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
check() {
  local script="$top/scripts/$1"
  shift
  [ -f "$script" ] || return 0
  bash "$script" "$@" || exit 1
}
name=$(basename -- "$0")
case "$name" in
  commit-msg) check check_commit_msg_paths.sh "${1:-}" ;;
  *) check check_staged_symlinks.sh; check check_comment_blocks.sh ;;
esac
# git reads one hooks path, so run a hook the repo itself installed, too.
repo_hook="$(git rev-parse --git-common-dir 2>/dev/null)/hooks/$name"
if [ -x "$repo_hook" ]; then exec "$repo_hook" "$@"; fi
exit 0
"""


def install(directory: Path) -> Path:
    """Write the loader under each name in NAMES, executable, and return the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        path = directory / name
        path.write_text(LOADER)
        path.chmod(0o755)
    return directory


def env(directory: Path) -> dict[str, str]:
    """core.hooksPath for git, through the environment: it outranks every config file and
    leaves the rest of the user's git config alone."""
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(directory)}
