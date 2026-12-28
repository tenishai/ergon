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
| 0 | Done: the root completed (or the primus finished) and the done-check passed |
| 75 | A question is open, the primus went quiet (idle 30 min with nothing open and no finish), or cabal or an agent gave no usable answer for 10 min. The record stays open; the same command resumes it |
| 1 | The root failed, a child died, or the set couldn't start |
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

## Known gaps

See [13 Known limits](13-known-limits.md) before you rely on this for long runs.
