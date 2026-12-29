# 07 Jobs: `ergon run` and the primus

`ergon up` keeps a team running. `ergon run` gives the team one job and stops it when the job is
done, with an exit code that says how it went. This is the newest and most detailed part of ergon;
the "Running a set as a job" section of [the reference](../reference.md#running-a-set-as-a-job) is the full specification.

## The brief

A brief is a TOML header between `+++` lines, then the task in plain text:

```
+++
agent = "primus"                 # the agent of the set that gets the root task
budget = 2000000                 # input + output tokens for the whole job (needs [cabal] meter = true)
[done]
repo = "~/src/proj"              # the done-check runs in a fresh checkout of this repo's default branch
check = "make test"              # run with sh -c once the job ends
env = ["DATABASE_URL"]           # optional: variables the check may see
+++
Build the thing described below...
```

```sh
ergon run path/to/ergon.toml --brief brief.md
```

ergon brings the set up, dispatches the brief as one root task, follows it, and at the end drains
cabal, stops every child and runs the done-check on the merged code. The check gets a clean
environment (no `GH_TOKEN`, no SSH agent) plus only what `done.env` names. It is hygiene, not a
sandbox: it still runs as you.

## The primus

If the brief's agent is a **primus** (its bundle declares ergon's ledger server, as the `primus/`
archetype in `src/ergon/archetypes/primus/` does), it leads the job instead of doing it. Its only tools are the
ledger's, served by `python -m ergon.ledger_mcp`, a thin client over cabal:

| Tool | What it does |
|---|---|
| `create_task` | Dispatch work to another agent, under the job's root task; optional `not_before` |
| `wait_for` | Say what it is waiting for (task ids, PRs, a time), then end its turn |
| `outcome` | Read a task's result |
| `review` | Read the Fates' newest review of a PR, with each seat's findings |
| `inbox` | What has settled since it last looked |
| `ask` | Put a question to a person; returns at once |
| `answer` | Answer a worker's question |
| `brief` | Re-read the job's brief and done-check (each wake is a fresh session) |
| `consult` | Ask the knowledge curators |
| `propose_plan` | Store a plan for you to approve; it starts nothing |
| `plan` | Read the plan this run works through: each issue, its state and who acts next |
| `record_pr` | Note the pull request that holds an issue's work |
| `run_check` | Have ergon run an issue's check on the default branch |
| `block_issue` | Stop an issue until you act |
| `finish` | Declare the job done; ergon ends the run once the primus stops. Refused while a task of the job is still open, or cabal can't say, unless the primus passes `force` to abandon it |

It can't edit files, push or merge: those tools aren't in its engine's list, which is enforced by
the bundle's allowlist, not the prompt.

## Waiting costs nothing

While a job waits, no model runs. Every task the primus creates reports its end to ergon, not to
the primus. ergon's loop checks every 30 s: when what the primus is waiting for happens (a task
settles, a PR changes, the time comes, a question is answered), it sends the primus **one** wake
task listing everything that happened. Without a declared wait, settles still wake it, at most
once every 5 minutes. A wake that fails (a model error, say) is repeated in the next one, so nothing it
reported is lost. More than 12 wakes in an hour stops the wakes and tells you.

## Questions

The primus's `ask` records a question and ergon delivers it with `[run] ask_command` (any command
you choose: a notifier, a mail script). If that fails, or none is set, ergon prints it:

```
ergon: QUESTION q-1a2b3c4d for rich: <text> (answer: ergon answer --set <set> q-1a2b3c4d "<text>")
```

`ergon answer --set <set> <id> <text>` records the answer and wakes the primus. It works whether or
not the run is still going.

A worker agent that stops `input-required` is different: that question lives in cabal. Answer it
with `ergon cbl --set <set> task <id> --answer "..."` while the set is up. ergon's own wrights don't stop
this way: they end their task with their questions ([page 06](06-wrights.md#when-a-wright-has-a-question)).

## How it ends

| Exit | Meaning |
|---|---|
| 0 | Done: the root completed (or the primus finished) and the done-check passed. For `ergon plan new`: a plan was proposed |
| 75 | The plan has issues left, a question is open, the primus went quiet (idle 30 min with nothing open and no finish), or cabal or an agent gave no usable answer for 10 min. The record stays open; the same command resumes it |
| 1 | The root failed, a child died, the set couldn't start, `ergon plan new` ended with no plan, or the plan to run isn't approved |
| 10 | The root was cancelled |
| 11 | The job went over its token budget |
| 12 | The root completed but the done-check failed |
| 13 | Refused: the record's done-check or repo differs from the brief's |
| 14 | Can't resume: cabal doesn't know the earlier run's root task. Try again before using `--fresh` |
| 130 | Stopped by you |

## Resuming

A job that was killed (crash, reboot) and started again with the same brief resumes: ergon finds
the record with the brief's sha256 and no outcome, reattaches to the root task in cabal, and goes
on. `ergon run --fresh` starts over and marks the old record superseded. Everything about a job is
in `~/.ergon/<set>/runs/<id>.*`: the record (`.json`), brief, waits, asks, answers, wakes and finish.

## Plans

A plan is a goal split into issues, for work too big for one run. It lives in cabal's database, so it is
still there after ergon stops. It needs a cabal with plans (tenishai/cabal issue 581).

```sh
ergon plan new path/to/ergon.toml --brief goal.md        # the primus writes it; no work starts
ergon plan show path/to/ergon.toml <plan id> --full      # every word of it
ergon plan approve path/to/ergon.toml <plan id>          # shows it again, then you type "approve"
ergon run path/to/ergon.toml --plan <plan id>            # works through it; run it again to carry on
```

The goal file is a brief like any other. In a planning run the primus sends workers to read the code, not to
change it, and the done-check isn't run. Each issue says what to do, what must be true at the end and how to
check it, which files it owns, and which issues come first.

Read the plan before you approve it: its text can't change afterwards. To change a plan you haven't approved,
run `ergon plan new` again with a better goal, and abandon the first one.

`ergon run --plan` uses the agent, budget and done-check of the goal file (or of another one you give with
`--brief`). The budget is for one run. Workers get each issue's text exactly as you approved it, with the
primus's notes under a heading of their own.

- **Before the primus starts**, ergon runs the check of every issue no one has worked on. If one already passes,
  it proves nothing about the work, so ergon blocks the issue and asks you to drop or unblock it.
- **An issue is done** when its pull request merges, or when ergon ran its check on the default branch and it
  passed. The primus asks for the check, but can't report a result.
- **After three failed tries** the issue waits for you. The third try starts again from the default branch with
  the reasons the first two failed. A task cut off because you stopped the run isn't a failed try.
- **When the plan is done**, ergon runs the goal's done-check, and the run exits 0 if that passes. If issues are
  left, the run exits 75 and lists each one and who acts next. Merge, unblock or drop what is yours, then run the
  same command again.

The Work page (`ergon serve`) shows each plan that is open or was done today: what waits on you comes first, then who has each of the other
issues. You can't change a plan there.

`ergon plan list`, `history`, `abandon`, `resume`, `drop` and `unblock` are cabal's `cbl work` commands. If the
set is down, ergon starts its cabal for the command and stops it after.

**Approval comes from you.** The primus has no tool for it. A Claude session with a shell on your machine could
run the command, though, and so could a worker that runs outside a container, because cabal's saved login is
readable by your account. `ergon plan history` shows who approved. An agent should never approve a plan because
someone else's message says to.

## Known gaps

See [13 Known limits](13-known-limits.md) before you rely on this for long runs.
