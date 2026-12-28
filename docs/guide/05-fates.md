# 05 Reviews: the Fates

The Fates are three review agents that ship with ergon (`src/ergon/archetypes/fates/`). In a set with
cabal's review engine on, labelling a pull request starts a review round. Nothing merges unless you
turn merging on for that repo.

## Who does what

| Seat | Kind | Checks | Can run |
|---|---|---|---|
| **Constance** | prepass | Every claim the PR makes agrees everywhere it appears (docs, comments, code) | A fixed read-only list: git, grep, cat, python3 and the like, through the runner when `[fates] runner` is set, else as the seat's own user |
| **Temperance** | prepass | What the diff claims is true: the assertions it adds, the behaviour it describes | The same list, the same way |
| **Prudence** | github_review | The code itself. She gets the prepass seats' reports in her brief and posts a tiered review on the PR | With `[fates] runner` set, anything, including the project's tests, through a runner identity with no credentials; with none, no commands |

## A round, step by step

The seats run one at a time, in the order `[cabal.review] seats_default` lists them (or a repo's
own `seats`). cabal's default is Temperance, then Prudence. The example set file in
[11 First install](11-first-install.md), `ergon init` and the Fates image put Constance first, so
Temperance is the last prepass seat. With `--prepass-dir "{prepass_dir}"` in `prepare_command`, as
those three write it, and cabal 0.9.0 or later, Prudence gets both reports. Without either she gets only
the last one; the image leaves it out when `FATES_AGENTS` names v0.1.4 or older. That is the order drawn here:

```mermaid
flowchart TD
  L[PR labelled ready-for-review] --> W[watch loop sees it, removes the label, queues a run for the head sha]
  W --> C[Constance]
  C -->|'## Verdict' with 0 wrong| T[Temperance]
  C -->|any WRONG| S[run ends: stopped]
  T -->|0 wrong| P[Prudence]
  T -->|any WRONG| S
  P -->|APPROVED at this sha| A[run approved]
  P -->|CHANGES_REQUESTED| X[run ends: changes]
  A -->|repo has merge = true and CI green| M[merge gate merges, pinned to the sha]
  A -->|merge = false| H[a person merges]
```

What the engine checks at each step (cabal `core/review_engine.py`):

- **Before each seat** it reads the PR head. If the head moved, the run stops ("head moved"); push,
  then label again.
- **A prepass seat** must reply with a `## Verdict` section giving an "N wrong" count. Any wrong
  claim stops the run (`stopped`), and a stopped run is final for that sha: push a new commit to
  review again. No verdict is a failure, never a pass.
- **Prudence's outcome is her posted review**, matched to the run's sha, not her reply. APPROVED
  passes; CHANGES_REQUESTED ends the run as `changes`. With `[fates] post = false` her seat kind is
  `reply_review` instead, and cabal reads her verdict from her reply: LGTM passes, anything else is
  `changes`.
- **A failed seat** (dispatch error, no verdict, timeout) is retried once, then fails the run. A
  failed run is queued again at the next round when the label goes back on.
- **The merge gate** (only with `merge = true` for that repo) waits for green CI at the approved
  sha and merges pinned to it. If the base has since changed one of the PR's files, it refuses, or
  with `update_branch = true` asks GitHub to merge the base in and follows that.

To run another round after fixing things: push, then add the label again.

## Turning it on in a set

```toml
[cabal]
github_token_secret = "gh-token"     # a file in ~/.ergon/<set>/secrets/

[cabal.review]
enabled = true
max_running = 1                       # reviews at once
label = "ready-for-review"            # default
watch_poll_seconds = 60
seats_default = ["constance", "temperance", "prudence"]
seat_kinds = { constance = "prepass", temperance = "prepass", prudence = "github_review" }
prepare_command = [ ...fates-dispatch.sh --prepare-only... ]   # checks out the PR for each seat

[cabal.review.repos."tenishai/kobo"]
merge = false

[fates]
post = true                           # no agents = ...: the Fates built into ergon

[[agent]]
name = "constance"
archetype = "constance"
port = 9201
group = "fates"
engine = "claude-code"                # on a gateway: model here, and [fates] models too
# ...temperance and prudence the same way
```

Then `ergon fates <set file>` (renders the three bundles from ergon's built-in Fates) and `ergon up`.
ergon derives the matching `cleanup_command` from `prepare_command` so each review's checkout is
removed when its step ends; it warns if it can't. `ergon render` doesn't derive one, so a rendered set
gives `cleanup_command` itself, as the example in [11 First install](11-first-install.md) does.

The GitHub token belongs to the reviewer account, the one `[cabal.review] review_logins` names for
`prudence`. `ergon init --bento` fills that in from `--reviewer`; in any other set, add it yourself,
because cabal's own default is our account. The token is a classic one with `repo` scope, or a
fine-grained one with pull requests and issues read/write and contents read, for an organization's
repos the account is a member of. Every runner posts as that account, so its review is what counts as
the approval.

## Following a review

```sh
ergon cbl --set <set> review list            # runs and their states
ergon cbl --set <set> review start <owner/repo> <pr> --sha <sha>   # start one by hand
ergon cbl --set <set> review retry <owner/repo> <pr>               # re-queue a failed one
ergon cbl --set <set> task <task id>         # a seat's full reply
```

## Memory

Each Fate keeps its own techne memory in `homes/<agent>/`, so Prudence's lessons don't mix with
Temperance's. A Fate can't write knowledge itself; lessons go in through the operator's teach lane.

## Trust

A PR under review is untrusted input, and all three Fates run commands on it. Under `ergon up`
they all run as the operator's Unix user, so anything that user can read (the GitHub token, the
Claude Code login) is in reach of a prompt injection in a diff, unless `[fates] runner` names a user
that holds none of it. Give the token only the repos and permissions above, with an expiry. The Fates
image has such a user. On Kubernetes, with `runner = "pod"`, each Fate's runner pod has no network and no
credentials, and each seat sees only its own part of the volume (see
[08](08-ergon-on-kubernetes.md)). With no network, Prudence can't install a project's packages: she
runs the tests that need none, and says in her review what she only traced by hand.

## The Fates image

`ghcr.io/tenishai/ergon:<version>` carries cabal and the built-in Fates.
It runs either as one container with the Fates as processes (`image/README.md`), or as the image
the pods of a rendered set run ([08](08-ergon-on-kubernetes.md)). New deployments should use the
rendered shape.
