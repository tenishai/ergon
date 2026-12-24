# Sourced by the Fates' daedalus launchers (prudence/review-daedalus.sh,
# temperance/prepass-daedalus.sh, constance/audit-daedalus.sh): fetching a pull request, its description, and the
# memory settings they share. One copy, so the seats can't drift apart on how they
# check out what they review. Those that log or refuse (fates_fetch, fates_memory)
# take the caller's log label first.

# With GH_TOKEN set, git clones through gh's credentials, passed in the environment
# (GIT_CONFIG_*). Only for the fetch: fates_fetch then resets the helper twice. In the
# environment (fates_git_no_creds): any git the calling shell starts, the venv setup
# included, has none. In the clone's config: git a seat starts inside the clone has none,
# since runner-exec's probe env (PATH, HOME, TMPDIR, LANG and any proxy variables) drops
# GIT_CONFIG_*. HOME there is the workspace's own home, so a seat's git reads no gitconfig
# of the host's.
fates_git_creds() {
  if [[ -n "${GH_TOKEN:-}" ]] && command -v gh >/dev/null; then
    local n=${GIT_CONFIG_COUNT:-0}
    export "GIT_CONFIG_KEY_$n=credential.https://github.com.helper"
    export "GIT_CONFIG_VALUE_$n=!gh auth git-credential"
    export GIT_CONFIG_COUNT=$((n + 1))
    FATES_GIT_CRED_IDX=$n
  fi
}

# fates_git_no_creds: from here on git in this environment has no credential helper (issue 102). An
# empty credential.helper resets the helper list, and environment config is read last,
# so it also clears the host's own helpers (a stored gh login, osxkeychain), URL-scoped
# ones included. With no prompt either, a push or a fetch that needs auth fails.
# SSH keys on the host are not covered; that needs the sandbox of issues 136 and 211.
fates_git_no_creds() {
  local n=${FATES_GIT_CRED_IDX:-}
  if [[ -z "$n" ]]; then n=${GIT_CONFIG_COUNT:-0}; export GIT_CONFIG_COUNT=$((n + 1)); fi
  export "GIT_CONFIG_KEY_$n=credential.helper" "GIT_CONFIG_VALUE_$n="
  export GIT_TERMINAL_PROMPT=0
  unset FATES_GIT_CRED_IDX
}

# fates_fetch <label> <repo> <pr> <sha or ""> <base> <url> <work>
# Checks the pull request out at <work>/src (at <sha>, or its head) and writes the diff
# from the merge-base to <work>/diff.patch. Sets FATES_SHA (full) and FATES_MB.
fates_fetch() {
  local label=$1 repo=$2 pr=$3 sha=$4 base=$5 url=$6 work=$7
  echo "$label: fetching $repo pull request $pr" >&2
  # A full clone, not a partial one: a partial clone fetches missing objects on demand,
  # which needs credentials for as long as the seat runs (issue 102). A reviewed commit
  # since force-pushed off the pull request is fetched by sha instead.
  git clone --quiet --no-checkout "$url" "$work/src"
  git -C "$work/src" fetch --quiet origin "pull/$pr/head" "$base"
  if [[ -n "$sha" ]] && ! git -C "$work/src" cat-file -e "$sha^{commit}" 2>/dev/null; then
    git -C "$work/src" fetch --quiet origin "$sha"
  fi
  sha=${sha:-$(git -C "$work/src" rev-parse FETCH_HEAD)}
  git -C "$work/src" -c advice.detachedHead=false checkout --quiet "$sha"
  FATES_SHA=$(git -C "$work/src" rev-parse HEAD)   # full form, so a short sha still matches later checks
  FATES_MB=$(git -C "$work/src" merge-base "origin/$base" "$FATES_SHA")
  git -C "$work/src" diff "$FATES_MB" "$FATES_SHA" > "$work/diff.patch"
  fates_git_no_creds
  # The same reset in the clone's own config, read after the host's: a seat's git runs
  # with a probe's env, which drops GIT_CONFIG_* (PR 228 review).
  git -C "$work/src" config credential.helper ''
}

# fates_meta <repo> <pr> <meta file or "">: prints "Title: ...\n\n<body>", from the file
# (for hosts without gh) or from gh; nothing if neither works.
fates_meta() {
  if [[ -n "$3" ]]; then
    cat "$3"
  elif command -v gh >/dev/null; then
    gh pr view "$2" -R "$1" --json title,body --jq '"Title: \(.title)\n\n\(.body)"' 2>/dev/null || true
  fi
}

# fates_github <repo> <pr> <work> <meta file or ""> <issue numbers, space-separated>
# Constance's GitHub surface, as files in <work>/github, so no GitHub token reaches her
# run: pr-<pr>.md (title, body and comments; the meta file instead, when given, for hosts
# without gh) and issue-<n>.md for each issue (title, state, body and comments). Sets the
# arrays FATES_FETCHED (file names) and FATES_MISSED ("pull request N", "issue N").
# Shared by constance/audit-daedalus.sh and scripts/fates-dispatch.sh.
fates_github() {
  local repo=$1 pr=$2 work=$3 meta_file=$4 issues=$5 n
  FATES_FETCHED=() FATES_MISSED=()
  mkdir -p "$work/github"
  if [[ -n "$meta_file" ]]; then
    printf '%s\n' "$(cat "$meta_file")" > "$work/github/pr-$pr.md"; FATES_FETCHED+=("pr-$pr.md")
  elif command -v gh >/dev/null && gh pr view "$pr" -R "$repo" --json title,body,comments --jq \
      '"Title: \(.title)\n\n\(.body)\n\n## Comments\n\n" + ([.comments[] | "### \(.author.login) at \(.createdAt)\n\n\(.body)"] | join("\n\n"))' \
      > "$work/github/pr-$pr.md" 2>/dev/null; then
    FATES_FETCHED+=("pr-$pr.md")
  else
    rm -f "$work/github/pr-$pr.md"
    FATES_MISSED+=("pull request $pr")
  fi
  for n in $issues; do
    if command -v gh >/dev/null && gh issue view "$n" -R "$repo" --json title,state,body,comments --jq \
        '"Title: \(.title)\nState: \(.state)\n\n\(.body)\n\n## Comments\n\n" + ([.comments[] | "### \(.author.login) at \(.createdAt)\n\n\(.body)"] | join("\n\n"))' \
        > "$work/github/issue-$n.md" 2>/dev/null; then
      FATES_FETCHED+=("issue-$n.md")
    else
      rm -f "$work/github/issue-$n.md"   # the redirect made it; an empty file would read as an empty issue
      FATES_MISSED+=("issue $n")
    fi
  done
}

# fates_issue_refs <text>: the issue numbers <text> names as "issue #N", "issues #N and
# #M", or after a closing keyword ("Closes #N", "fixes #N"), once each, first seen first,
# at most 10. A cross-repo "owner/repo#N" is skipped: her files are one repo's.
fates_issue_refs() {
  # sed, not head, reads to the end: under pipefail head's early close would end the caller.
  printf '%s\n' "$1" \
    | { grep -oiE '\b(issues?|close[sd]?|fix(e[sd])?|resolve[sd]?)([[:space:],]+(and[[:space:]]+)?#[1-9][0-9]*\b)+' || true; } \
    | { grep -oE '#[0-9]+' || true; } | tr -d '#' | awk '!seen[$0]++' | sed -n '1,10p' | tr '\n' ' ' | sed 's/ $//'
}

# fates_memory <label> <VAR> <value>: exits 2 unless <value> is none or techne, and for
# techne unless daedalus can take --recall.
fates_memory() {
  case "$3" in
    none) ;;
    techne)
      daedalus run --help 2>/dev/null | grep -q -- --recall \
        || { echo "$1: $2=techne needs daedalus with run --recall (tenishai/daedalus PR 123)" >&2; exit 2; } ;;
    *) echo "$1: $2 must be none or techne, not '$3'" >&2; exit 2 ;;
  esac
}

# fates_own_settings <label> <engine> [post]: on Claude Code a seat loads the user settings of
# CLAUDE_CONFIG_DIR, by default ~/.claude: that person's hooks, which can stop a review or put
# text from their other sessions into it (issue 325). Where that folder is theirs, say so, and
# with post=1 exit 2, since that text could end up in a public review. No ~/.claude, as in a
# fresh container, means there is nothing of anyone's to load.
fates_own_settings() {
  [[ "$2" == claude-code && -d "$HOME/.claude" ]] || return 0
  local dir=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
  [[ -d "$dir" && "$(cd "$dir" && pwd -P)" == "$(cd "$HOME/.claude" && pwd -P)" ]] || return 0
  echo "$1: this run loads your own Claude Code settings and hooks, from $HOME/.claude. Give the reviewers their own folder:" >&2
  echo "$1:   CLAUDE_CONFIG_DIR=~/.fates-claude claude     # once: sign in, then quit" >&2
  echo "$1:   then set CLAUDE_CONFIG_DIR=~/.fates-claude on this command" >&2
  [[ "${3:-}" != 1 ]] || { echo "$1: not posting a review made with your own settings; nothing was run" >&2; exit 2; }
}

# fates_need_metadata <label>: exits 2 unless daedalus can take run --metadata, which the
# seats' bundles need to name their per-task workspace (tenishai/daedalus PR 248,
# tenishai/agents#171).
fates_need_metadata() {
  daedalus run --help 2>/dev/null | grep -q -- --metadata \
    || { echo "$1: needs daedalus with run --metadata (tenishai/daedalus PR 248)" >&2; exit 2; }
}

# fates_json_string <text>: <text> as a JSON string, quotes included. `"` and `\` are
# escaped, and every control character (U+0000-U+001F, and DEL) becomes \u00XX, so the
# result is valid JSON for any input that is valid UTF-8 (RFC 8259 section 7).
fates_json_string() {
  local s=$1 out="" c i
  for ((i = 0; i < ${#s}; i++)); do
    c=${s:i:1}
    case $c in
      '"') out+='\"' ;;
      '\') out+='\\' ;;
      [[:cntrl:]]) printf -v c '\\u%04x' "'$c"; out+=$c ;;
      *) out+=$c ;;
    esac
  done
  printf '"%s"' "$out"
}

# fates_task_metadata <work> [<repo> <pr> <sha>]: the task metadata a seat's run gets.
# The workspace is <work> itself, named by its folder under its parent (the bundle's
# tools.workspace.parent, set from <work>'s parent by the launcher); the bundle's roots are
# {workspace}/src (and Constance's {workspace}/github). With a target, `review` carries
# what Prudence's bundle binds onto review.post_review.
fates_task_metadata() {
  local json
  json="{\"daedalus_workspace\": $(fates_json_string "$(basename "$1")")"
  if [[ $# -ge 4 ]]; then
    # note: the posted footer's "what ran before her" (issue 208). Never empty: a bound
    # path that is missing or empty fails the post (daedalus BindError).
    json+=", \"review\": {\"repo\": $(fates_json_string "$2"), \"pr\": $(fates_json_string "$3"), \"sha\": $(fates_json_string "$4")"
    json+=", \"note\": $(fates_json_string "${5:-no Temperance pre-pass ran}")}"
  fi
  printf '%s}' "$json"
}

# fates_recall_text <meta> <work>: the PR title and the first 50 changed paths, what a
# seat's memory recalls on. Not the brief: the diff in a brief swamps the query
# (measured on Prudence's store: the same generic lessons for any PR).
fates_recall_text() {
  local title paths
  title=$(printf '%s\n' "$1" | sed -n 's/^Title: //p' | head -1)
  # sed reads to the end: head would close the pipe early, and under pipefail git's
  # SIGPIPE on a PR with hundreds of files would end the caller silently (exit 141).
  paths=$(git -C "$2/src" diff --name-only "$FATES_MB" "$FATES_SHA" | sed -n '1,50p' | tr '\n' ' ')
  printf '%s %s' "$title" "$paths"
}

# fates_runner_json [CMD]: the runner-exec prefix as a JSON list, for Temperance's or
# Constance's <SEAT>_RUNNER, when it answers as another uid; empty otherwise, and that seat's
# probes run as this user on a scratch copy (issue 266). CMD, split on spaces, replaces the
# default sudo prefix. Prudence's launcher keeps its own inline probe, which also copies the
# checkout (prudence/review-daedalus.sh).
fates_runner_json() {
  local -a runner=(sudo -n -u runner "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/runner-exec")
  local probe a json="["
  if [[ -n "${1:-}" ]]; then read -r -a runner <<<"$1"; fi
  probe=$(env -u GH_TOKEN -u GITHUB_TOKEN "${runner[@]}" probe 2>/dev/null) || return 0
  [[ "$probe" == "runner-exec: uid "* && "$probe" != "runner-exec: uid $(id -u) "* ]] || return 0
  for a in "${runner[@]}"; do a=${a//\\/\\\\}; json+="\"${a//\"/\\\"}\","; done
  printf '%s]' "${json%,}"
}

# fates_daedalus_python: the interpreter daedalus itself runs under, parsed from its
# shebang (an env shebang like "#!/usr/bin/env python3" resolves to "python3"). Used for
# the seats' tool servers, Prudence's review_mcp.py and Temperance's and Constance's
# runner_mcp.py (each needs a python with mcp installed, by default the one daedalus runs
# under), and for fates_tier's lookup, so it runs daedalus.tiers under the same interpreter.
# FATES_PYTHON overrides it, for tests to supply a fake.
fates_daedalus_python() {
  if [[ -n "${FATES_PYTHON:-}" ]]; then
    printf '%s\n' "$FATES_PYTHON"
    return
  fi
  local shebang
  shebang=$(sed -n '1s/^#![[:space:]]*//p' "$(command -v daedalus)")
  case "$shebang" in
    */env\ *) printf '%s\n' "${shebang#* }" ;;   # "#!/usr/bin/env python3"
    *) printf '%s\n' "$shebang" ;;
  esac
}

# fates_tier <label> <tier> <python>: looks up <tier> (fast|balanced|best) in the
# deployment's DAEDALUS_TIERS file with daedalus.tiers, and prints "<engine>\t<id>" on
# stdout. If the tiers file can't be read or doesn't offer <tier>, prints the TierError
# message prefixed with <label> to stderr and exits 2 — the same failure daedalus itself
# would raise loading a bundle whose model.id names that tier
# (daedalus.agent._resolve_model, tenishai/daedalus#129).
fates_tier() {
  local label=$1 tier=$2 python=$3 out
  if ! out=$("$python" -c '
import sys
from daedalus.tiers import TIERS_ENV, TierError, load_tiers, pick, tiers_path

tier = sys.argv[1]
try:
    path = tiers_path()
    if path is None:
        raise TierError(
            f"model.id is the tier {tier!r} and {TIERS_ENV} names no tiers file; set it "
            "to this deployment'"'"'s tiers.yaml, or pin model.id to a model"
        )
    entry = pick(tier, load_tiers(path))
except TierError as exc:
    print(str(exc), file=sys.stderr)
    sys.exit(2)
print(f"{entry.engine}\t{entry.id}")
' "$tier" 2>&1); then
    echo "$label: $out" >&2
    exit 2
  fi
  printf '%s\n' "$out"
}

# fates_verdict <report>: Temperance's verdict as one line, or nothing. It is the first
# paragraph under "## Verdict", joined, because she wraps it: "10 assertions\nchecked"
# and "... leftover\nRISKY items) — 7 confirmed, 0 wrong" both stopped rounds that had
# passed (agents issue 192). With no such paragraph naming "checked", the first line
# that does is used, as before. The noun may carry a slash word, since she also writes
# "11 assertions/claims checked" (agents issue 209), and it must follow a count, so prose
# like "the assertions (see above) checked out" is never taken for the tally.
fates_verdict() {
  local v
  v=$(awk '/^##[[:space:]]*Verdict/ { v = 1; next }
           v && /^##/ { exit }
           v && NF { printf "%s ", $0; p = 1; next }
           v && p { exit }' "$1" 2>/dev/null | sed 's/[[:space:]][[:space:]]*/ /g; s/ $//')
  local re='[0-9]+ assertions?(/[A-Za-z]+)?( \([^)]*\))? checked'
  if grep -qE "$re" <<<"$v"; then printf '%s\n' "$v"; return; fi
  grep -m1 -E "$re" "$1" 2>/dev/null
}
# fates_no_tally <report>: why fates_verdict found nothing, as one line. A present report
# whose tally didn't parse is not a missing report (agents issue 209); either way the
# round still stops before Prudence.
fates_no_tally() {
  if [ ! -s "$1" ]; then printf 'NO REPORT at %s\n' "$1"; return; fi
  local first
  first=$(awk '/^##[[:space:]]*Verdict/ { v = 1; f = 1; next } v && /^##/ { exit }
               v && NF { print; d = 1; exit } END { if (f && !d) print "(empty Verdict section)" }' "$1" 2>/dev/null)
  printf 'report present, tally unparsed at %s; Verdict starts: %s\n' "$1" "${first:-(no Verdict section)}"
}
# fates_zero_wrong <verdict line>: true only when the tally says 0 wrong.
fates_zero_wrong() { grep -qiE "(^| )0 wrong" <<<"$1"; }
