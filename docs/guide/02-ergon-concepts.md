# 02 ergon concepts

ergon's job is to take a list of agents and give you a working team: one cabal to pass work
between them, one liminal to serve their shared knowledge, and each agent started, given its
tokens and kept running. You describe the team in a **set file**; ergon does the wiring.

## A set

A set is one cabal, one liminal and any number of daedalus agents. Each set has:

- a **name** (`[set] name`), which names its state directory and, on Kubernetes, its namespace;
- a **set file**, `ergon.toml`, that lists the agents and settings (reference: [04](04-set-file.md));
- a **state directory**, `~/.ergon/<set>/` (or `$ERGON_HOME/<set>/`), where everything it keeps lives.

Sets don't share anything. Two sets on one machine have two cabals on two ports and know nothing
of each other. `ergon` commands pick a set with `--set <name>` or `ERGON_SET`; with neither they
use the packaged `lab-6b` set.

## Agents and seats

Each `[[agent]]` in the set file is one seat. A seat names either:

- a **bundle** directory (`bundle = "wright-secundus"`, relative to the set file), or
- a **Fate** (`fate = "prudence"`), whose bundle ergon renders from its own built-in copy, or
  from a `tenishai/agents` release when `[fates] agents` names one (see [05](05-fates.md)).

Each seat also gets a port (its A2A listener), an optional **group** (`group = "wright"` lets cabal
dispatch to "the first idle agent in the group") and an **engine**:

| Engine | What runs the agent's turns | How it gets a model |
|---|---|---|
| `litellm` (default) | daedalus's own tool loop | `model = "<source>/<id>"` with a `[models.<source>]` table, or the bundle's own |
| `claude-code` | Claude Code through the Agent SDK | the set's own Claude Code login (its calls pass through cabal's meter when that is on) |
| `pi` | the pi coding agent over RPC | `model = "<source>/<id>"` on a gateway; one of the two engines a rendered wright runs (the other is `claude-code`) |

## The two shapes

| | `ergon up` | `ergon render` + `ergon apply` |
|---|---|---|
| Runs as | child processes of ergon on `127.0.0.1` | Kubernetes objects in a k3s cluster |
| Good for | developing ergon itself, quick local trials | the deployed Fates on a shared server, and the wrights next |
| Isolation | none between agents; they run as you | a pod per seat, deny-all egress, own volume parts |
| Seats supported | all | Fates (gateway or Claude Code) and wrights (pi or Claude Code) |
| Lifecycle | `up`, `status`, `down`, `restart` | `render`, then `apply`; re-`apply` to change |

Both read the same set file, but render takes less of it. It needs a `[deploy]` table, and a
`model` for each seat on the gateway (a Claude Code seat names none). It refuses what it can't
render yet: `[cabal] meter`, `[claude_code] config`, and wrights on Claude Code.

## Up versus run

- **`ergon up`** starts a set and keeps it until `ergon down`. You (or a schedule, or the review
  engine) send it work. This is a long-lived team.
- **`ergon run <set> --brief <file>`** starts the set, hands one agent a single root task, and
  stops the set when the job ends. It checks the result with a command you give it (the
  *done-check*) and exits with a code that says how it went. See [07](07-ergon-run.md).

## What's in the state directory

| Path | What it holds |
|---|---|
| `secrets/` | Keys and tokens, mode 600. ergon writes `master.key` and the meter keys; you add the GitHub token and any ssh key. Model keys stay wherever `key_file` points |
| `cabal/` | cabal's home: its database (tasks, review runs, spend), its `identity.toml`, the operator token |
| `homes/<agent>/` | Each agent's own techne memory. Agents can't write knowledge themselves; lessons go in through the operator's teach lane |
| `archivist.db` (and other `<domain>.db`) | The shared knowledge stores liminal serves |
| `logs/<child>.log` | One log per child: cabal, liminal, each agent |
| `run/` | A sidecar per running child (pid, port), so `status` and `down` can find them |
| `claude/` | The set's own Claude Code config dir and login, for `claude-code` agents. Never your `~/.claude` |
| `fates/` | The Fates' source (`agents-builtin`, or a release checkout) and the rendered Fate bundles |
| `runs/` | Job records for `ergon run`: the brief, waits, questions, answers, wakes |
| `worktrees.db` | Receipts for the git worktrees ergon made |

Delete a set's state directory and the set starts from nothing: new keys, an empty cabal, agents
with no memory.

## What ergon refuses, and why

ergon checks a lot before it starts anything, and most refusals name the fix. The common ones:

- **A host other than loopback.** Under `ergon up` every child binds to `127.0.0.1`; a set file
  that names a host is refused.
- **A claude-code agent with no login.** Run `ergon login <set file>` once per set.
- **A rendered Fate that doesn't match its pin.** Re-run `ergon fates <set file>` after changing
  `[fates]`, or after upgrading ergon (its built-in Fates may have changed).
- **Stopping while tasks run.** `ergon down` exits 75 and names the tasks; use `--drain` to let
  them finish or `--force` to fail them.
