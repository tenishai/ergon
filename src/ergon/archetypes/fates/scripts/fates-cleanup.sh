#!/usr/bin/env bash
# Remove one workspace that `scripts/fates-dispatch.sh --prepare-only` made (issue #186).
#   FATES_WORKSPACES=<dir> scripts/fates-cleanup.sh <workspace>
# cabal's review cleanup_command, with {workspace} (tenishai/ergon#55). After symlinks are
# resolved it must be a direct child of FATES_WORKSPACES named <seat>.XXXXXX and hold the
# .fates-workspace marker for that seat; anything else is refused. The path check comes
# before "already gone", so a wrong FATES_WORKSPACES still fails loudly. A linked git
# worktree (the workspace or its src/) goes through `git worktree remove --force`; a
# failed git command keeps the directory.
# Exit: 0 removed or already gone; 1 refused, or a removal failed; 2 usage.
set -uo pipefail

die() { echo "fates-cleanup: $1" >&2; exit "${2:-1}"; }
[[ $# -eq 1 && -n "$1" ]] || die "usage: FATES_WORKSPACES=<dir> $0 <workspace>" 2
root=${FATES_WORKSPACES:-}
[[ -n "$root" ]] || die "set FATES_WORKSPACES to the seat's *_WORKSPACES directory" 2
[[ -d "$root" ]] || die "FATES_WORKSPACES $root is not a directory" 2
# resolve <must-exist|may-be-gone> <path>: realpath -e / -m without GNU realpath, which a
# stock Mac lacks (issue 202). may-be-gone resolves every symlink that exists and accepts
# a path that no longer does. python3 is already required by fates-dispatch.
resolve() {
  python3 -c 'import os, sys
p = os.path.realpath(sys.argv[2])
if sys.argv[1] == "must-exist" and not os.path.exists(p):
    sys.exit(1)
print(p)' "$1" "$2"
}
root=$(resolve must-exist "$root") || die "cannot resolve FATES_WORKSPACES $root" 2
ws=$(resolve may-be-gone "$1") || die "cannot resolve $1"

[[ "$ws" != "$root" ]] || die "refusing $1: it is FATES_WORKSPACES itself, not a workspace in it"
[[ "$(dirname -- "$ws")" == "$root" ]] \
  || die "refusing $1: it resolves to $ws, which is not directly under FATES_WORKSPACES $root"
name=$(basename -- "$ws")
re='^(prudence|temperance|constance)\.[A-Za-z0-9]{6}$'
[[ "$name" =~ $re ]] || die "refusing $1: '$name' is not a <seat>.XXXXXX workspace name"
seat=${name%%.*}

if [[ ! -e "$ws" && ! -L "$ws" ]]; then
  echo "fates-cleanup: $name is already gone" >&2
  exit 0
fi
[[ -d "$ws" && ! -L "$ws" ]] || die "refusing $1: $ws is not a directory"
marker="$ws/.fates-workspace"
[[ -f "$marker" && ! -L "$marker" ]] \
  || die "refusing $1: no .fates-workspace marker, so fates-dispatch --prepare-only did not make it"
[[ "$(head -n 1 -- "$marker")" == "fates-dispatch --prepare-only" ]] && grep -qx "seat=$seat" -- "$marker" \
  || die "refusing $1: its .fates-workspace marker is not fates-dispatch's for seat $seat"

# unworktree <dir>: if <dir> is a linked git worktree (a .git file, not a directory),
# remove it through its main repo. --force removes it despite untracked or changed files
# (a review's leftovers); a locked worktree still refuses, and that refusal is kept.
unworktree() {
  local dir=$1 common out
  [[ -f "$dir/.git" ]] || return 0
  common=$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>&1) \
    || die "keeping $ws: git rev-parse in $dir failed: $common"
  out=$(git --git-dir="$common" worktree remove --force "$dir" 2>&1) \
    || die "keeping $ws: git worktree remove $dir failed: $out"
}
unworktree "$ws/src"
unworktree "$ws"
if [[ -e "$ws" ]]; then
  out=$(rm -rf -- "$ws" 2>&1) || die "removing $ws failed: $out"
fi
echo "fates-cleanup: removed $name" >&2
exit 0
