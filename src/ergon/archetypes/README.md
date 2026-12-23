# Archetypes

The agents ergon ships, each a daedalus bundle (ergon issue 178):

- `fates/`: the three review seats, Prudence, Temperance and Constance, with the scripts
  cabal's review engine runs. See `fates/SOURCE.md`.
- `primus/`: the seat that runs a body of work through the work ledger (`docs/primus-seat.md`).
  Copied from tenishai/agents `primus/` at v0.1.4, commit 69040245a49de2883d03b4da407fd9dda0840cfa,
  with its header comment updated and the `ERGON_RUN_BUDGET` pass-through removed (issue 109).
- `wright/`: a coding agent that takes one task and pushes a branch. It has an `engine.pi` and an
  `engine.claude_code` block, so the set file's `engine =` picks either.

A set file names one with `archetype =` in an `[[agent]]` table: `archetype = "wright"`, `"primus"`,
or a Fate's name, which is the same as `fate =`.

`tests/test_archetypes.py` greps every file here for our own host names, home paths, LAN
addresses, personal names and handles, which must never ship. It knows only the ones it lists.
