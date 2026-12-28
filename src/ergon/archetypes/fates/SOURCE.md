# The Fates ergon ships

These are the three review seats, Prudence, Temperance and Constance, as daedalus bundles,
plus the scripts cabal's review engine runs to prepare each seat's workspace. A set file
runs them with `[fates] agents = "builtin"`, or with no `agents` key at all (ergon issue 178).

Copied from tenishai/agents at v0.1.5, commit 9fbb1adb8be6d6d3b784731c1a95b743e969be8d,
and licensed with the rest of ergon (see LICENSE at the repository root).

- Only the files the daedalus path loads are here. The Claude Code seat (`launch.sh`,
  `seat.md`, `claude/`) stays in tenishai/agents.
- Two changes from the source: each `agent-card.json` names `tenishai` as operator, and
  `prudence/review_mcp.py` has the fix for tenishai/agents issue 338, which v0.1.5 lacks.
- Some references point at files that stay in tenishai/agents: the cards' `spec` fields
  (`../CONSTANCE-SPEC.md`, `../TEMPERANCE-SPEC.md`), `REVIEW-PROCESS.md` in Prudence's
  persona, and the `*-daedalus.sh` launchers named in comments. None of them is loaded
  at run time.
- Issue and pull request numbers in comments (`issue 141`, `agents#171`) refer to
  tenishai/agents unless another repository is named.

To update: copy the same files from a newer tag, update `BUILTIN_FROM` in
`src/ergon/fates.py` and the tag and commit above, and run the tests.
