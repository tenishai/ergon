#!/usr/bin/env bash
# Send one Fate task to a long-running agent through cabal (tenishai/agents#171).
#   FATES_WORKSPACES=<dir> scripts/fates-dispatch.sh [--prepare-only] [--notes FILE] \
#     [--prepass FILE] [--prepass-dir DIR] <prudence|temperance|constance> <owner/repo> <pr> [commit]
# --prepare-only: make the workspace and the brief, send nothing, keep the workspace, and
#   print one JSON line {"workspace", "brief", "metadata"} on stdout, for a caller that
#   dispatches itself (cabal's review engine, tenishai/cabal#399). It needs python3.
# --notes FILE: notes for the brief, as FATES_BRIEF_FILE (which it replaces when given).
# --prepass FILE: Temperance's pre-pass report, put in Prudence's brief. cabal passes the
#   reply of the last pre-pass seat that passed, so a Constance reply (its verdict line
#   counts "consistent") is put in under her name instead, never as Temperance's.
# --prepass-dir DIR: every pre-pass report that passed, one <n>-<seat>.md each in seat
#   order (cabal's {prepass_dir}, tenishai/cabal#563). Each goes into Prudence's brief under
#   its seat's name, and --prepass is then ignored. A DIR that isn't a directory, or holds
#   no .md file (an older cabal leaves "{prepass_dir}" unfilled), falls back to --prepass.
#   A directory with .md files but no non-empty <n>-<seat>.md report exits 2.
# An empty or missing FILE adds nothing, so a caller may pass "" for either.
# Clones the PR into <FATES_WORKSPACES>/<seat>.XXXXXX/src and sends the launchers' brief
# with `cbl dispatch --metadata` (cabal PR 400): the workspace, and Prudence's review
# target. FATES_WORKSPACES must be the set's PRUDENCE_/TEMPERANCE_/CONSTANCE_WORKSPACES.
# Constance (agents issue 188) also gets <workspace>/github: the PR's title, body and
# comments, and each issue its body names ("issue #N", "Closes #N"), fetched here with gh
# (fates_github), so no GitHub token reaches her run. Her claims are what the diff adds
# and what the PR body and the docs it changes say.
# Optional: FATES_CBL (default cbl), FATES_BASE (main), FATES_REPO_URL, FATES_PR_META,
# FATES_BRIEF_FILE, FATES_ISSUES (Constance's issue numbers, space-separated, in place of
# those the body names), FATES_MAX_FILE_DIFF (see brief_diff). Interim, until tenishai/cabal#399; the PR body lists what it lacks.
# Exit: cbl's code; 2 for a usage or setup error before anything is sent.
set -euo pipefail

usage() { echo "usage: FATES_WORKSPACES=<dir> $0 [--prepare-only] [--notes FILE] [--prepass FILE] [--prepass-dir DIR] <prudence|temperance|constance> <owner/repo> <pr> [commit]" >&2; exit 2; }
prepare_only=0 prepass="" prepass_dir=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prepare-only) prepare_only=1; shift ;;
    --prepass) [[ $# -ge 2 ]] || usage; prepass=$2; shift 2 ;;
    --prepass-dir) [[ $# -ge 2 ]] || usage; prepass_dir=$2; shift 2 ;;
    --notes) [[ $# -ge 2 ]] || usage; FATES_BRIEF_FILE=$2; shift 2 ;;
    --) shift; break ;;
    -*) usage ;;
    *) break ;;
  esac
done
[[ $# -ge 3 && $# -le 4 ]] || usage
seat=$1 repo=$2 pr=$3 sha=${4:-}
case "$seat" in prudence | temperance | constance) ;; *) echo "fates-dispatch: seat must be prudence, temperance or constance, not '$seat'" >&2; exit 2 ;; esac
[[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo "fates-dispatch: '$repo' is not owner/name" >&2; exit 2; }
[[ "$pr" =~ ^[1-9][0-9]*$ ]] || { echo "fates-dispatch: '$pr' is not a pull request number" >&2; exit 2; }
[[ -z "$sha" || "$sha" =~ ^[0-9a-f]{7,40}$ ]] || { echo "fates-dispatch: '$sha' is not a commit sha" >&2; exit 2; }
[[ "${FATES_MAX_FILE_DIFF:-0}" =~ ^(0|[1-9][0-9]*)$ ]] || { echo "fates-dispatch: FATES_MAX_FILE_DIFF is a byte count, not '$FATES_MAX_FILE_DIFF'" >&2; exit 2; }
[[ "${FATES_ISSUES:-}" =~ ^[0-9\ ]*$ ]] || { echo "fates-dispatch: FATES_ISSUES is space-separated issue numbers, not '$FATES_ISSUES'" >&2; exit 2; }
parent=${FATES_WORKSPACES:-}
[[ -n "$parent" ]] || { echo "fates-dispatch: set FATES_WORKSPACES to the seat's *_WORKSPACES directory" >&2; exit 2; }
[[ -d "$parent" ]] || { echo "fates-dispatch: FATES_WORKSPACES $parent is not a directory" >&2; exit 2; }
parent=$(cd "$parent" && pwd)   # the brief names the checkout; the agent resolves from elsewhere
base=${FATES_BASE:-main}
if (( prepare_only )); then
  command -v python3 >/dev/null || { echo "fates-dispatch: --prepare-only needs python3" >&2; exit 2; }
else
  read -r -a cbl <<< "${FATES_CBL:-cbl}"
  command -v "${cbl[0]}" >/dev/null || { echo "fates-dispatch: ${cbl[0]} is not on PATH" >&2; exit 2; }
  "${cbl[@]}" dispatch --help 2>/dev/null | grep -q -- --metadata \
    || { echo "fates-dispatch: this cbl has no dispatch --metadata (tenishai/cabal PR 400)" >&2; exit 2; }
fi

here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=fates-pr.sh
source "$here/scripts/fates-pr.sh"

fates_git_creds
work=$(mktemp -d "$parent/$seat.XXXXXX")
trap 'rm -rf "$work"' EXIT
fates_fetch fates-dispatch "$repo" "$pr" "$sha" "$base" "${FATES_REPO_URL:-https://github.com/$repo.git}" "$work"
sha=$FATES_SHA
mb=$FATES_MB
meta=$(fates_meta "$repo" "$pr" "${FATES_PR_META:-}")

# brief_diff <diff.patch>: the diff as the brief carries it. A file whose part of the diff
# is over FATES_MAX_FILE_DIFF bytes (default 262144; 0 turns this off) keeps its
# `diff --git` line and gets a note in place of its hunks, so one generated fixture can't
# swell the brief past what a seat reads (techne-next PR 207: a 3.9 MB fixture rewritten
# in full made an 8.2 MB brief, and Temperance never answered). The file is still in the
# checkout, and <work>/diff.patch keeps the whole diff.
brief_diff() {
  local cap=${FATES_MAX_FILE_DIFF:-262144}
  if (( cap == 0 )); then cat "$1"; return; fi
  # LC_ALL=C: length() counts bytes, not characters, under every awk (gawk in a UTF-8
  # locale counts characters). The note names the file from the +++ line (--- for a
  # deletion), so a rename names the new side and a path holding " b/" stays whole;
  # git's quotes come off, its octal escapes stay.
  LC_ALL=C awk -v cap="$cap" -v mb="$mb" '
    function name(line) {
      sub(/^(\+\+\+|---) /, "", line); sub(/\t$/, "", line)
      if (line ~ /^".*"$/) line = substr(line, 2, length(line) - 2)
      sub(/^[ab]\//, "", line)
      return line
    }
    function flush(   path) {
      if (head == "") return
      if (bytes <= cap) { printf "%s", body }
      else {
        if (newp != "" && newp != "/dev/null") path = newp
        else if (oldp != "" && oldp != "/dev/null") path = oldp
        else { path = head; sub(/^diff --git a\//, "", path); sub(/ b\/.*$/, "", path) }
        printf "%s\n(omitted from this brief: this file'"'"'s diff is %d bytes, +%d -%d lines, over the %d-byte cap per file. Read %s in the checkout, and compare it with the merge-base %s.)\n", head, bytes, add, del, cap, path, mb
      }
      head = ""; body = ""; bytes = 0; add = 0; del = 0; oldp = ""; newp = ""
    }
    /^diff --git / { flush(); head = $0; hunk = 0 }
    { body = body $0 "\n"; bytes += length($0) + 1 }
    !hunk && /^--- / { oldp = name($0); next }
    !hunk && /^\+\+\+ / { newp = name($0); next }
    /^@@ / { hunk = 1; next }
    hunk && /^\+/ { add++ }
    hunk && /^-/ { del++ }
    END { flush() }
  ' "$1"
}

# Constance's verdict counts "consistent"; Temperance's never does.
# Read whole first: under pipefail, grep -q closing the pipe early would fail the test.
fates_prepass_is_constance() {
  local verdict
  verdict=$(awk '/^##[[:space:]]*Verdict/ { v = 1; next } v && /^##[[:space:]]/ { exit } v' "$1")
  grep -qiE '[0-9]+[[:space:]]+consistent\b' <<< "$verdict"
}

# The pre-pass reports for Prudence's brief: report_files[i] by report_seats[i], in seat order.
report_files=() report_seats=()
if [[ -n "$prepass_dir" && -d "$prepass_dir" ]]; then
  # Plain bash and POSIX sort, so it reads the same with GNU or BSD tools.
  while IFS= read -r b; do
    f="$prepass_dir/$b"; who=${b%.md}; who=${who#*-}
    [[ -f "$f" && -s "$f" && "$who" =~ ^[A-Za-z0-9_.-]+$ ]] || continue
    report_files+=("$f"); report_seats+=("$who")
  done < <(for f in "$prepass_dir"/*-*.md; do [[ -e "$f" ]] && printf '%s\n' "${f##*/}"; done | sort -t- -k1,1n)
  # A folder with .md files that yields no report is an error, never a silent "no pre-pass".
  if (( ${#report_files[@]} == 0 )); then
    for f in "$prepass_dir"/*.md; do
      [[ -e "$f" ]] || continue
      echo "fates-dispatch: --prepass-dir $prepass_dir holds .md files but no non-empty <n>-<seat>.md report" >&2
      exit 2
    done
  fi
fi
if (( ${#report_files[@]} == 0 )) && [[ -n "$prepass" && -s "$prepass" ]]; then
  report_files=("$prepass")
  if fates_prepass_is_constance "$prepass"; then report_seats=(constance); else report_seats=(temperance); fi
fi
# The heading a seat's report goes under, and how the footer names it.
report_heading() {
  case "$1" in
    temperance) printf "Temperance's pre-pass report for this commit:" ;;
    constance) printf "Constance's concordance audit for this commit (it passed; it is not Temperance's pre-pass):" ;;
    *) printf "%s's pre-pass report for this commit:" "$(printf %s "${1:0:1}" | tr "[:lower:]" "[:upper:]")${1:1}" ;;
  esac
}
report_label() {
  case "$1" in
    temperance) printf "Temperance's pre-pass" ;;
    constance) printf "Constance's audit" ;;
    *) printf "%s's pre-pass" "$(printf %s "${1:0:1}" | tr "[:lower:]" "[:upper:]")${1:1}" ;;
  esac
}

if [[ "$seat" == prudence ]]; then
  intro="$here/prudence/review-only.md"
  task="Review pull request $pr in $repo at commit $sha (base $base, merge-base $mb).
The checkout root for files.read is: $work/src"
  heading="The diff under review:"
  # The footer names the report this brief carries, not one cabal may have run (issue 208).
  note="no Temperance pre-pass ran"
  if (( ${#report_seats[@]} )); then
    note="after"
    for i in "${!report_seats[@]}"; do
      (( i )) && note+=" and"
      note+=" $(report_label "${report_seats[$i]}")"
    done
  fi
  metadata=$(fates_task_metadata "$work" "$repo" "$pr" "$sha" "$note")
elif [[ "$seat" == constance ]]; then
  # The same GitHub files and task lines as constance/audit-daedalus.sh, whose claims come
  # from a brief file; here the claim set is fixed: the PR's own.
  fates_github "$repo" "$pr" "$work" "${FATES_PR_META:-}" "${FATES_ISSUES-$(fates_issue_refs "$meta")}"
  intro="$here/constance/audit-only.md"
  task="Audit for $repo, pull request $pr, at commit $sha (base $base, merge-base $mb).
The checkout is: $work/src
The GitHub files are in: $work/github
Fetched: ${FATES_FETCHED[*]:-none}"
  if (( ${#FATES_MISSED[@]} )); then task+=$'\n'"Could not fetch (say so in your report): ${FATES_MISSED[*]}"; fi
  task+="

The claims to audit: what this pull request's diff adds or changes (counts, names, limits,
defaults, round and phase labels, statements of behaviour) and what its description and
the docs it changes say about it. For each, the carriers are the checkout, its history,
and the GitHub files. No one has marked values superseded for this run: a value the
diff replaces is the superseded one."
  heading="The diff whose claims you audit:"
  metadata=$(fates_task_metadata "$work")
else
  intro="$here/temperance/prepass-only.md"
  task="Pre-pass pull request $pr in $repo at commit $sha (base $base, merge-base $mb).
The checkout root for files.read and runner.run is: $work/src"
  heading="The diff to pre-pass:"
  metadata=$(fates_task_metadata "$work")
fi
brief=$(cat "$intro"; printf '\n%s\n\n%s\n' "$task" "$meta"
  if [[ -n "${FATES_BRIEF_FILE:-}" && -s "${FATES_BRIEF_FILE:-}" ]]; then
    printf '\nNotes from whoever asked for this task:\n\n'
    cat "$FATES_BRIEF_FILE"
  fi
  if [[ "$seat" == prudence ]]; then
    # Prudence's review-only.md reads the Temperance heading as a pre-pass.
    for i in "${!report_files[@]}"; do
      printf '\n%s\n\n' "$(report_heading "${report_seats[$i]}")"
      cat "${report_files[$i]}"
    done
  fi
  printf '\n%s\n\n```diff\n%s\n```\n' "$heading" "$(brief_diff "$work/diff.patch")"
  if [[ "$seat" == prudence ]]; then
    # Issue 308: she sometimes ended with the review as text and posted nothing.
    printf '\nWhen your review is done and you have a review.post_review tool, post it with that tool before you reply. It counts only when the tool answers "Posted as".\n'
  fi)

echo "fates-dispatch: $seat on $repo#$pr at $sha, workspace $(basename "$work"), diff $(wc -c < "$work/diff.patch" | tr -d ' ') bytes" >&2
if (( prepare_only )); then
  printf '%s' "$brief" > "$work/brief.md"
  printf '%s' "$metadata" > "$work/metadata.json"
  # The marker scripts/fates-cleanup.sh requires before it removes a workspace (issue #186).
  printf 'fates-dispatch --prepare-only\nseat=%s\nrepo=%s\npr=%s\nsha=%s\n' "$seat" "$repo" "$pr" "$sha" > "$work/.fates-workspace"
  # set -e is on: a failing python3 ends the script here, and the trap removes the workspace.
  python3 -c 'import json, sys
w = sys.argv[1]
print(json.dumps({"workspace": w, "brief": open(w + "/brief.md").read(),
                  "metadata": json.load(open(w + "/metadata.json"))}))' "$work"
  trap - EXIT   # the caller owns the workspace now
  exit 0
fi
# cbl takes the brief as one argument, and Linux refuses one of 128 KiB or more.
brief_bytes=$(printf '%s' "$brief" | wc -c | tr -d ' ')
if [[ "$(uname -s)" == Linux ]] && (( brief_bytes >= 131072 )); then
  echo "fates-dispatch: the brief is $brief_bytes bytes; Linux refuses one argument of 128 KiB or more. Dispatch a smaller diff." >&2
  exit 2
fi
set +e
"${cbl[@]}" dispatch "$seat" "$brief" --metadata "$metadata"
rc=$?
set -e
exit "$rc"
