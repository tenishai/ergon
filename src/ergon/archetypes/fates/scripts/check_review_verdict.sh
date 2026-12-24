#!/usr/bin/env bash
# agents#4 — does the posted verdict match the highest open tier?
#
# THE ONE LINK IN THE CHAIN A MACHINE CAN CHECK. The chain from observation to
# artifact is notice -> record -> tier -> verdict -> state -> post, and
# tenishai/agents-archive#37 walked it looking for where unease could still bite. Only some of
# it
# leaves evidence:
#
#     notice / record   no artifact at all — a suppressed finding is invisible
#     tier              on the page
#     verdict           on the page   <- THIS, and it is checkable from the
# body alone
#     state             in the API    (tenishai/agents-archive#35 territory)
#     post              in the API    (tenishai/agents-archive#35, shipped)
#
# The hole this closes was live in persona.md until tenishai/agents-archive#37 r3: write
# "Critical: X", write "Verdict: LGTM", post --approve. Every other rule in the
# file satisfied, and the artifact reads "Critical finding, APPROVED".
#
# Usage:
#     check_review_verdict.sh <file>        # a review body on disk
#     check_review_verdict.sh --pr <n>      # the latest posted review on a PR
set -uo pipefail

body=""
if [ "${1:-}" = "--pr" ]; then
  [ -n "${2:-}" ] || { echo "usage: $0 --pr <number>" >&2; exit 2; }
  slug="$(git remote get-url origin 2>/dev/null \
    | sed -E 's#^git@[^:]+:##; s#^https?://[^/]+/##; s#\.git$##')"
  case "$slug" in
    */*) ;;
    *) echo "could not read owner/repo from origin ($slug)" >&2; exit 2 ;;
  esac
  if ! body="$(gh api "repos/$slug/pulls/$2/reviews" --jq '.[-1].body' 2>/dev/null)"; then
    echo "could not fetch reviews for $slug#$2" >&2; exit 2
  fi
  [ -n "$body" ] || { echo "no posted review on $slug#$2" >&2; exit 2; }
else
  [ -n "${1:-}" ] && [ -r "${1:-}" ] || { echo "usage: $0 <file> | --pr <n>" >&2; exit 2; }
  body="$(cat "$1")"
fi

# FENCED CODE BLOCKS ARE STRIPPED FIRST, and this is not hygiene — it is the
# commonest shape in this corpus. Reviews of THIS checker quote example review
# bodies inside fences to show what is misjudged, so the quoted `### Critical`
# and `**LGTM**` were read as the review's own structure. Her own review of
# this
# PR fails the shipped checker for exactly that reason: ten fences, four quoted
# headings, one of them an illustration of a verdict the checker should refuse
# (tenishai/agents-archive#45 r1, found by running the corpus rather than by reading).
# A fence leaves a BLANK LINE, not nothing: it ends a paragraph, and the inline-code
# pairing below must see that boundary (Prudence, PR 250 r2, probe N2).
body="$(awk '/^[[:space:]]*```/{f=!f; print ""; next} !f' <<<"$body")"

# CORPUS BASELINE, measured across both repos: 188 pass / 39 fail. The count is
# unchanged by the r4 refactor but the COMPOSITION is not — techne#444 and #548
# moved out of "malformed" (their ruling is written into the Verdict heading
# and
# is now read) and into a tier/verdict mismatch. That HAS HAD a human eye now:
# both name the tier Critical, argue explicitly for that tier, say the finding
# blocks merge, and then rule one step below it. They are the precise drift
# this
# checker exists to detect — and both are the reviewer's OWN reviews, which
# makes
# the finding more useful rather than less: the tool caught its author. The
# failures are not noise to be excused — every one
# examined so far has been a true positive, including tenishai/agents-archive#25 r1, which I
# wrongly filed as a "pre-format artifact" until she checked the timestamp:
# submitted 2026-08-11, four days old, one of the NEWEST bodies in the set, and
# missing any ruling token at all. persona.md calls that malformed, so the
# NO-VERDICT branch is right about it — and this file already cited that same
# body as evidence for the modern bold-tier form, so it could not be current
# format for one recogniser and pre-format for another (tenishai/agents-archive#45 r3).
#
# TIERS. Matched as HEADINGS only — `### Critical`, `## Nits`, `### Important 3
# —
# …`. Deliberately not a bare word search: every one of these reviews discusses
# its own tiers in prose ("not Critical because…", "I am holding this at
# Important"), so a substring match would fire on the reasoning rather than on
# the finding. Measured against six real reviews.
# SCOPED THE SAME WAY THE VERDICT IS. The verdict is read only from its own
# section because reviews quote previous rulings; tiers were read from the
# WHOLE
# body, and the identical rationale applies — a review carrying a "Previously
# raised / FIXED in <sha>" section listed a resolved Critical as an open one
# and
# forced Needs Major on a correct LGTM (tenishai/agents-archive#45 r1).
#
# Everything from the Verdict heading down is dropped, and so is any section
# whose own heading says the findings in it are historic.
# DEPTH-AWARE, because the findings inside a resolved section are themselves
# headings. A `## Previously raised` block contains `### Critical 1 — FIXED`,
# and
# a flag that re-evaluates on every heading is cleared by the nested one — the
# section is skipped and its contents are not. Skipping therefore persists
# until
# a heading at the SAME OR SHALLOWER level ends the section.
# ONE PASS, ONE BOUNDARY, USED TWICE. Four rounds produced the same shape four
# times: a recogniser is corrected and its TWIN is not. `istier` guarded the
# skip
# predicate and not the exit (r3); the exit was made exact and the verdict
# anchor
# was left a prefix over the UNFILTERED body (r4), so the two disagreed about
# where the Verdict section begins and a Critical above a posted LGTM passed
# the
# gate. The structural answer is to stop having two answers to one question, so
# the resolved-section filter runs ONCE and both halves are sliced from its
# output with the SAME predicate (tenishai/agents-archive#45 r4, her suggestion).
#
# DEPTH-AWARE, because the findings inside a resolved section are themselves
# headings: a `## Previously raised` block contains `### Critical 1 — FIXED`,
# and
# a flag re-evaluated on every heading is cleared by the nested one. Skipping
# persists until a heading at the SAME OR SHALLOWER level ends the section.
#
# A TIER HEADING IS NEVER A SECTION MARKER, however its title reads —
# `### Critical 2 — the previously passing test now silently skips` opened a
# skip
# section and was swallowed by it, the finding erased by its own name.
#
# NOTE: no apostrophes anywhere in this awk program; it is single-quoted.
filtered="$(awk '
  /^#+[[:space:]]/ {
    n = 0; while (substr($0, n + 1, 1) == "#") n++
    if (skip && n <= skiplevel) skip = 0
    istier = (tolower($0) ~ /^#+[[:space:]]*(critical|important|nit)s?([^a-z]|$)/)
    if (!skip && !istier && tolower($0) ~ /previously|already (raised|filed|fixed)|resolved|carried over|from the last round/) {
      skip = 1; skiplevel = n
    }
  }
  !skip
' <<<"$body")"

# THE ONE BOUNDARY. Exact rather than a prefix, so a finding titled `###
# Verdict
# anchor widening would be wrong` is not mistaken for the section — but it does
# admit `## Verdict: Needs Minor Changes`, which techne#444 and techne#548 both
# write and which the checker was calling malformed. persona.md does not
# require
# the ruling to be bold or to sit below the heading (tenishai/agents-archive#45 r4).
#
# `##?#?`, NOT `#{1,3}`: this regex runs in awk, and Debian's default mawk
# (1.3.4-20200120) has no interval expressions, so `#{1,3}` matched nothing
# there and every heading-form verdict read as NO VERDICT FOUND (agents#150).
# test_verdict_awk_portable.sh runs this checker under every awk it can find.
_VERDICT_RE='^##?#?[[:space:]]*[Vv]erdict[[:space:]]*(:.*)?$'

issues="$(awk -v re="$_VERDICT_RE" '$0 ~ re { exit } { print }' <<<"$filtered")"
# A TIER LABEL QUOTED IN INLINE CODE IS NOT A TIER (agents#239). Spans pair as Markdown
# pairs them: a run of N backticks closes at the next run of exactly N, within a block.
# SOUND BY CONSTRUCTION, NOT BY A LIST OF SHAPES (Prudence, PR 250 r2): a block ends at
# every line that COULD start one, so it never spans two rendered paragraphs; and if any
# block has an unpaired run, or raw HTML outside a span, nothing in the section is
# defused. Over-splitting can then only cost a false block, never hide a finding.
# A tab indent and a link reference definition also start blocks (agents#255).
issues="$(awk '
function pair(b,   out, i, n, c, k, run, j, m, found, seg) {
  out = ""; i = 1; n = length(b)
  while (i <= n) {
    c = substr(b, i, 1)
    if (c == "\\") {                       # an ODD run of backslashes escapes a backtick
      k = 0; while (substr(b, i + k, 1) == "\\") k++
      out = out substr(b, i, k); i += k
      if (k % 2 == 1 && substr(b, i, 1) == "`") { out = out "`"; i++ }
      continue
    }
    if (c == "<" && substr(b, i + 1, 1) ~ /[A-Za-z\/!?]/) bad = 1
    if (c != "`") { out = out c; i++; continue }
    run = 0; while (substr(b, i + run, 1) == "`") run++
    j = i + run; found = 0
    while (j <= n) {
      if (substr(b, j, 1) != "`") { j++; continue }
      m = 0; while (substr(b, j + m, 1) == "`") m++
      if (m == run) { found = 1; break }
      j += m
    }
    if (!found) { bad = 1; return b }
    seg = substr(b, i + run, j - i - run); gsub(/\*\*/, "__", seg)
    out = out substr(b, i, run) seg substr(b, j, run); i = j + run
  }
  return out
}
function flush() { if (have) { nb++; blk_in[nb] = blk; blk_out[nb] = pair(blk) }; blk = ""; have = 0 }
function starts(l) {
  return l ~ /^[[:space:]]*$/ || l ~ /^[[:space:]]*[#>|<]/ || l ~ /^    / || l ~ /^ ? ? ?\t/ \
    || l ~ /^[[:space:]]*~~~/ || l ~ /^[[:space:]]*\[[^]]*\]:/ \
    || l ~ /^[[:space:]]*([-*+]|[0-9]+[.)])([[:space:]]|$)/ || l ~ /^[[:space:]]*[=]+[[:space:]]*$/ \
    || l ~ /^[[:space:]]*[-*_][[:space:]]*[-*_][[:space:]]*[-*_][-*_[:space:]]*$/
}
{
  # GFM splits a table row into cells BEFORE it pairs backticks, so any table turns
  # defusing off; a table needs a delimiter row (Prudence, PR 250 r3; agents#255).
  if ($0 ~ /^[[:space:]>|:-]*$/ && $0 ~ /[|]/ && $0 ~ /-/) bad = 1
  # A link definition can run over three lines, so any line that opens like one does too,
  # inside a blockquote or a list item as well.
  if ($0 ~ /^[[:space:]>]*(([-*+]|[0-9]+[.)])[[:space:]]+[[:space:]>]*)*\[/ && $0 ~ /\]:/) bad = 1
  s = starts($0)
  if (have && (s || prevs)) flush()
  if (have) blk = blk "\n" $0; else { blk = $0; have = 1 }
  prevs = s
}
END {
  flush()
  for (x = 1; x <= nb; x++) print (bad ? blk_in[x] : blk_out[x])
}' <<<"$issues")"
# TWO SHAPES, BECAUSE THE CORPUS USES TWO. A tier is a heading — `### Critical`
# —
# OR a bold line on its own: `**Important**`. Three of the 43 bodies here use
# the
# second form (pr25_r1, pr28_r1, pr29_r1), none of them fenced, all under a
# real
# `## Issues`, and pr25_r1 writes `**Critical**` that way. The shipped checker
# reported important=0 about two of them and passed them FOR THE WRONG REASON —
# not because the tiers were cleared but because neither ruling was LGTM.
#
# The shape is not exotic: `persona.md` never says the tiers must be headings,
# and renders them as bold in its own Review Structure (tenishai/agents-archive#45 r2).
# SEGMENTED AT TIER LABELS FIRST, THEN EACH SEGMENT JUDGED ON ITS OWN. Four
# rounds went into the VOCABULARY after `none` — a word boundary, then case and
# dashes, then a four-phrase whitelist — and every widening was paid for by a
# defect in the other direction: a fail-open on `None of the callers…`, then a
# false block on `none identified.` and nine other ordinary phrasings. The
# question was wrong. It is not which adverb follows `none`; it is whether the
# clause says anything beyond "no" (tenishai/agents-archive#45 r6, her suggestion).
#
# The split is deliberately NOT at every `**`: these reviews argue about their
# own tiers in bold prose, and an unconditional split would manufacture tiers
# out
# of the reasoning. Only a label that FOLLOWS A SENTENCE TERMINATOR starts a
# new
# segment — which is exactly the shape that hid a live finding:
# `**Important:** none. **Critical:** the migration drops the column
# unguarded.`
#
# KNOWN EDGE, measured rather than argued: a BOLDED tier word used
# argumentatively after a full stop — `I considered this. **Critical** would be
# wrong` — would be segmented into a tier. I wrote a test for it, then counted:
# across 227 corpus bodies the pattern occurs TWICE, and both are the
# `**Important:** none.` negative this split exists to read. Zero argumentative
# uses. So the case is constructed rather than observed, and per the standard
# she
# applied to the ordered-list and bolded-heading tier shapes — leads, not
# evidence of live damage — the test was removed rather than the segmenter
# complicated for it. Recorded so the next reader knows it was looked at.
# THE LABEL TOLERATES A NUMBER — `**Critical 1:**` — because its heading twin
# always did (`### Important 3 — long title still counts`). It did not, so a
# single unmasked Critical passed under a posted LGTM: the fifth instance in
# this
# file of one recogniser corrected and its twin left behind (tenishai/agents-archive#45 r7).
#
# NO SPACE IS NEEDED AFTER THE TERMINATOR (agents#9 part 4): `none.**Critical:** x`
# splits too, as the truncation below already cut at any `[.;]`.
# THE SPLIT SET AND THE TRUNCATION SET ARE DELIBERATELY THE SAME `[.;]`. A
# separator that does not split also does not shorten, which is what keeps the
# two halves of this rule in agreement — change one without the other and the
# masking hole reopens silently.
_segment() { sed -E 's/([.;])[[:space:]]*(\*\*(Critical|Important|Nit)s?([[:space:]]*[0-9]+)?:?\*\*)/\1\n\2/g'; }

has_tier() {
  local seg; seg="$(_segment <<<"$issues")"
  # 1. Heading form: `### Critical`.
  grep -qE "^#{2,4}[[:space:]]+$1s?([[:space:]]|$|[^A-Za-z])" <<<"$seg" && return 0
  # 2. Bold-label form, with or without the finding on the same line, a list
  #    marker, leading whitespace, or the colon inside the emphasis. persona.md
  #    renders the tiers this way in its own Review Structure.
  #
  # A NEGATIVE IS A CLAUSE THAT SAYS NOTHING. Measured by LENGTH of the
  # first
  #    sentence rather than by vocabulary: every real negative in the 188-body
  #    corpus is one to five words (`none.`, `none found.`, `none of note.`,
  #    `none that I can see.`), and every finding that opens with the word runs
  # on (`none of the callers of _mask_quoted were updated — the rename
  # leaves
  #    three live references…`). The trade is stated rather than hidden: a
  #    genuine finding written in five words or fewer AND opening with `none`
  # would be missed. I could construct none that reads like real review
  # prose,
  #    and the corpus has none, but it is the fail-open edge of this rule.
  # THE BOUND IS THE OBSERVED MAXIMUM, NOT A MARGIN: `none that I can see.`
  # is
  # five words and admitted, six words blocks. A cliff rather than a slope,
  # and
  #    calibrated to the data with no headroom — stated so the next reader does
  #    not mistake it for a safety margin (tenishai/agents-archive#45 r7).
  #
  # ALSO A DEFAULT WITH A LOSER: a bare `**Critical**` whose negative sits
  # on
  #    the FOLLOWING line counts as a tier, because both shapes leave the same
  #    empty remainder. Fail-closed, and the right default, but it is a choice
  #    rather than a consequence.
  # THE SEPARATOR IS NOT MATCHED AT ALL NOW, AND THAT IS THE POINT OF tenishai/agents-archive#66.
  # `[-—:]` looks like it admits an em-dash and does not: a bracket expression
  # matches ONE CHARACTER, which is one BYTE only in the C locale — under
  # LC_ALL=en_US.UTF-8 the original class works correctly, so the mechanism is
  # locale-dependent and a reader who carries away "one byte" will mark the
  # other classes safe when they are not (Prudence, #67 r1 nit 3). In C, `—` is
  # three bytes (E2 80 94), so the
  # strip removed E2 and left `80 94` as leading garbage. The remainder then
  # began with an invalid byte instead of `none`, the negative test failed, and
  # `**Critical** — none found.` scored as a real Critical — the cleanest
  # possible review reported as the worst one. ASCII `-` and `:` both worked,
  # which is why 70 of 72 cases passed and why reading the pattern could not
  # find it. An alternation matches the byte SEQUENCE and is locale-independent,
  # which setting LC_ALL would not be.
  grep -E "^[[:space:]]*(([-*+]|[0-9]+[.)])[[:space:]]+)?\*\*$1s?([[:space:]]*[0-9]+)?:?\*\*" <<<"$seg" \
    | sed -E "s/^[[:space:]]*(([-*+]|[0-9]+[.)])[[:space:]]+)?\*\*$1s?([[:space:]]*[0-9]+)?:?\*\*:?[[:space:]]*//" \
    | awk '{
        line = $0
        sub(/[.;].*/, "", line)
        n = split(line, w, /[[:space:]]+/)
        # SKIP LEADING TOKENS THAT SCRUB TO NOTHING, rather than enumerating
        # separators (Prudence, tenishai/agents-archive#67 r1 — she prototyped this and I took it).
        # An earlier fix listed `(—|–|-|:)` in the strip, which was incomplete the
        # moment it was written: U+2010, U+2011 non-breaking hyphen, U+2012 figure
        # dash, U+2015, U+2212 minus and plain ASCII `--` all still read as a tier.
        # A LIST CANNOT BE COMPLETE; this rule needs none. The scrub below already
        # dissolves a GLUED separator (`**Critical**—none found.` always worked);
        # a SPACED one becomes its own token, so skipping empty-after-scrub tokens
        # covers both with one mechanism.
        #
        # COUNTING FROM `s` IS LOAD-BEARING: counting from 1 would let the skipped
        # separator inflate `c` and push a genuine five-word negative over the bound.
        first = ""; s = 1
        while (s <= n) {
          first = tolower(w[s]); gsub(/[^a-z\/]/, "", first)
          if (first != "") break
          s++
        }
        c = 0; for (i = s; i <= n; i++) if (w[i] != "") c++
        # `No issues found.` / `Nothing blocking.` still count as a tier (agents#9 part 3).
        # Left fail-closed on purpose: `no`/`nothing` would also admit a short real
        # finding (`No auth check.`), and on 2026-12-18 none of her 203 latest reviews
        # used a bold tier label at all: 270 tier headings, each over a finding.
        neg = (first == "none" || first == "n/a") && c <= 5
        # A MARKER, not the line: the bare `**Critical**` form leaves an EMPTY
        # remainder after the label is stripped, and `grep -q .` rejects an
        # empty
        # line — so the oldest supported shape silently stopped counting.
        if (!neg) print "TIER"
      }' \
    | grep -q .
}


crit=0; imp=0
has_tier "Critical"  && crit=1
has_tier "Important" && imp=1

# VERDICT. The first bold token inside the Verdict section, so a "Needs Minor"
# quoted in the body above cannot be mistaken for the ruling.
# SLICED FROM THE SAME FILTERED TEXT WITH THE SAME PREDICATE as `issues` above.
# Previously this was a second, looser recogniser run over the UNFILTERED body:
# a prefix match at any depth, so a quoted `### Verdict` inside a Previously-
# raised section became this round's ruling while the real Critical below was
# erased — both halves wrong, and wrong in the direction that approves
# (tenishai/agents-archive#45 r4). The heading line is KEPT, so a ruling written into it is
# readable.
verdict_block="$(awk -v re="$_VERDICT_RE" 'f { print } $0 ~ re { f = 1; print }' <<<"$filtered")"
# PUNCTUATION MAY SIT INSIDE THE EMPHASIS. A real posted review — tenishai/agents-archive#16 —
# writes `**Needs Minor Changes.**`, with the full stop inside the bold. The
# original regex demanded `**` immediately after the word, so that legitimate,
# correctly-BLOCKING review was reported as malformed. My validation set was
# twelve reviews all posted on one day, which shared one punctuation habit:
# real
# data, but one week wide (tenishai/agents-archive#45 r1).
#
# NORMALISED, not merely tolerated: the captured token feeds string comparisons
# below, so leaving the punctuation on turns a correct `**Needs Major
# Changes.**`
# into a mismatch against 'Needs Major Changes'.
# AND THIS CLASS IS THE TWIN OF THE ONE IN `has_tier`, EXCEPT IT FAILS OPEN
# (Prudence, tenishai/agents-archive#67 r1). `[[:punct:][:space:]]` does not match an em-dash, so
# `**LGTM —**` — one character's slip from `**LGTM** —`, in a house style dense
# with em-dashes — is UNREADABLE to this recogniser. `head -1` then falls through
# to the next bolded ruling token anywhere in the verdict section, which is
# routinely the alternative ruling named in prose. Measured: a Critical above a
# posted `**LGTM —**` that also mentions `**Needs Major Changes**` returned rc=0
# — the gate BLESSING the exact arrangement this file's header says it exists to
# refuse. The ASCII control `**LGTM.**` correctly returns rc=1, so the multibyte
# character is the only difference.
#
# THE GENERAL RULE, worth more than either instance: POSITIVE bracket classes are
# the hazard, NEGATED ones are immune. `[^a-z]` and `[^A-Za-z]` above match any
# single byte not listed, so a multibyte character simply matches as N bytes.
# A THIRD REMAINS AND IS NOT FIXED HERE (Prudence, tenishai/agents-archive#67 r2): `_segment`'s
# `[[:space:]]+` is masked by a non-breaking space. It is named rather than
# repaired because segmentation is a different mechanism from tier and verdict
# recognition and belongs in its own change — but the earlier claim that these
# were 'the only two' was false, and a wrong completeness claim is what stops
# the next audit before it starts.
#
# The NORMALISER needs the same treatment, not just the grep: `s/[[:punct:][:space:]]+$//`
# will not strip a trailing em-dash either, so a matched `LGTM —` would still
# fail the string comparison below.
# LIST-FREE, for the reason her finding 2 gives about the other class: an
# enumeration of dashes is incomplete the moment it is written. `[^*]*` is
# bounded by the closing `**` and by `grep -oE` working one line at a time, so it
# admits any trailing decoration without naming any of it. The normaliser strips
# to the same rule from the right — anything that is not a letter.
# EXTRACT THE RULING, DO NOT NORMALISE THE SPAN (Prudence, tenishai/agents-archive#67 r2 — my
# first fix introduced a regression here and this is her repair).
#
# `[^*]*` correctly bounds the match, but it admits LETTERS, and stripping only
# from the right leaves interior prose in `$verdict`. Both directions broke:
# `**LGTM (hand trace)**` above an open Important returned rc=0 — FAIL-OPEN, in
# the approving direction, and worse than the bug the first commit fixed — while
# a correct `**Needs Major Changes, verification: executed**` was falsely
# blocked.
#
# Two greps, not one: the outer match still spans to the closing `**` so any
# trailing decoration is admitted (that is the em-dash fix), and the inner
# anchored match then lifts out the ruling ALONE. Nothing has to be normalised
# away afterwards, so nothing can survive the normaliser.
verdict="$(grep -oE '\*\*[[:space:]]*(LGTM|Needs Minor Changes|Needs Major Changes)[^*]*\*\*' <<<"$verdict_block" \
  | head -1 \
  | grep -oE '^\*\*[[:space:]]*(LGTM|Needs Minor Changes|Needs Major Changes)' \
  | sed -E 's/^\*\*[[:space:]]*//')"
# ...and if the ruling is written INTO the heading, read it there. Two real
# bodies do this and were reported malformed (tenishai/agents-archive#45 r4).
if [ -z "$verdict" ]; then
  verdict="$(grep -oiE '^#{1,3}[[:space:]]*Verdict[[:space:]]*:[[:space:]]*(LGTM|Needs Minor Changes|Needs Major Changes)' <<<"$verdict_block" \
    | head -1 | sed -E 's/^#+[[:space:]]*[Vv]erdict[[:space:]]*:[[:space:]]*//')"
fi

# THE BOLD-LABEL FORM, `**Verdict: LGTM** — …`, which is what she posts (agents#64):
# on the first line (seat.md, Posting), under a title heading, or as the last
# paragraph. Read from `filtered`, so fences and resolved sections are already gone;
# anchored at line start, so a blockquote or list item quoting a ruling is not one.
# `[^A-Za-z*]` after the tier refuses `LGTMish` (negated class: locale-safe).
_LABEL_RE='^[[:space:]]*\*\*[[:space:]]*Verdict[[:space:]]*:[[:space:]]*(LGTM|Needs Minor Changes|Needs Major Changes)([^A-Za-z*][^*]*)?\*\*'
label_lines="$(grep -E "$_LABEL_RE" <<<"$filtered")"
label_rulings="$(grep -oE "$_LABEL_RE" <<<"$label_lines" \
  | sed -E 's/^[[:space:]]*\*\*[[:space:]]*Verdict[[:space:]]*:[[:space:]]*//' \
  | grep -oE '(LGTM|Needs Minor Changes|Needs Major Changes)')"
# THE LABEL BOLD, THE RULING AFTER IT: `**Verdict** Needs Minor Changes, ...` or
# `**Verdict:** LGTM`. A 9B wrote the first on a live run (knowledge #4013), although its
# brief spelled out the colon form, `**Verdict: <tier>**`. The bold label at the start of a line marks the ruling as
# plainly as a bold tier does, so it is read, not refused as missing, and the tier
# check below then runs on it. The ruling must follow the label directly, and every
# tier named on the rest of the line counts, so `**Verdict** LGTM or Needs Major
# Changes` conflicts rather than reading as LGTM.
_BARE_LABEL_RE='^[[:space:]]*\*\*[[:space:]]*Verdict[[:space:]]*:?[[:space:]]*\*\*[[:space:]]*:?[[:space:]]*(LGTM|Needs Minor Changes|Needs Major Changes)([^A-Za-z].*)?$'
bare_lines="$(grep -E "$_BARE_LABEL_RE" <<<"$filtered")"
bare_rulings="$(printf '%s\n' "$bare_lines" \
  | sed -E 's/^[[:space:]]*\*\*[[:space:]]*Verdict[[:space:]]*:?[[:space:]]*\*\*//' \
  | grep -oE '(LGTM|Needs Minor Changes|Needs Major Changes)')"
label_rulings="$(printf '%s\n%s\n' "$label_rulings" "$bare_rulings" | grep -v '^$')"
# Its lines join label_lines, so Rule 5 below reads a round claim stated on them too.
label_lines="$(printf '%s\n%s\n' "$label_lines" "$bare_lines" | grep -v '^$')"
# Every tier named inside the bold span counts, so `**Verdict: LGTM or Needs Major
# Changes**` conflicts rather than reading as LGTM (Temperance, PR #65).
# Every ruling the body states must be the same one; two different ones is no ruling.
rulings="$(printf '%s\n%s\n' "$verdict" "$label_rulings" | grep -v '^$' | sort -u)"
if [ "$(grep -c . <<<"$rulings")" -gt 1 ]; then
  echo "CONFLICTING VERDICTS — the review states more than one ruling:" >&2
  sed 's/^/  /' <<<"$rulings" >&2
  exit 1
fi
verdict="$rulings"

if [ -z "$verdict" ]; then
  echo "NO VERDICT FOUND — expected **Verdict: <tier>** at the start of a line (or" >&2
  echo "  **Verdict** <tier>), '## Verdict: <tier>', or **LGTM**, **Needs Minor Changes** or" >&2
  echo "  **Needs Major Changes** under a '## Verdict' heading. A review whose ruling cannot" >&2
  echo "  be read is malformed." >&2
  exit 1
fi

# RULE 5, the round cap, is a legitimate LGTM over an open Important — but it
# must be STATED. REVIEW-PROCESS §4 rule 5 converts sub-Critical findings into
# filed issues at the end of round 3; it does not touch a Critical, which
# "still blocks without limit". So the override is honoured for Important and
# refused for Critical, and an unstated override is just a downgrade.
# ANCHORED ON THE ROUND CLAIM, NOT ON THE WORDS "rule 5", and that fixes both
# directions at once. Matching the phrase was TOO LOOSE — a verdict saying
# "under §4 rule 5 those are yours to file. This is round 1." set the flag
# while
# explicitly disclaiming the round cap, reopening this checker's own hole one
# clause later — and TOO TIGHT, refusing "Rule 5 applies: this is the end of
# round 3." on capitalisation alone. What actually licenses the override is the
# CLAIM THAT THE ROUND CAP HAS BEEN REACHED, so that is what is detected
# (tenishai/agents-archive#45 r1).
# PER CLAUSE, AND A NEGATED, QUESTIONED OR CONDITIONAL CLAUSE CLAIMS NOTHING: the
# label line is long prose, and `this is not the final round`, `cannot be`, `no
# longer` and `is this the final round?` all set the override (Temperance, PR #65).
# Fails closed: a real claim sharing a clause with a negation is refused.
rule5=0
_r5="$(printf '%s\n%s\n' "$verdict_block" "$label_lines" | tr '.;' '\n\n' \
  | grep -iE '(end of (the )?(final |last )?round( 3| three)?|final round|last round|round 3 of 3|third and final)' \
  | grep -viE "(^|[^a-z])(not|never|cannot|no longer|if|whether)([^a-z]|\$)|n('|’)t([^a-z]|\$)|[?]")"
[ -n "$_r5" ] && rule5=1

fail() { echo "VERDICT DOES NOT FOLLOW THE TIERS: $*" >&2; exit 1; }

if [ "$crit" = 1 ] && [ "$verdict" != "Needs Major Changes" ]; then
  fail "an open Critical is present, verdict is '$verdict', expected 'Needs Major Changes'.
  Rule 5 does not apply to a Critical — it blocks without limit."
fi
if [ "$crit" = 0 ] && [ "$imp" = 1 ] && [ "$verdict" = "LGTM" ] && [ "$rule5" = 0 ]; then
  fail "an open Important is present and the verdict is LGTM.
  LGTM is available only when every remaining issue is a Nit. If this is the end
  of round 3, say so in the verdict — an unstated override is a downgrade."
fi

note=""
[ "$rule5" = 1 ] && note="  (rule 5 override, stated)"
echo "verdict '$verdict' follows the tiers — critical=$crit important=$imp$note"
