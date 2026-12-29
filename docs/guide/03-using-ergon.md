# 03 Using ergon

This page runs a set under `ergon up`, the processes-on-one-machine shape. For Kubernetes, see
[08](08-ergon-on-kubernetes.md).

## Install

ergon (the distribution is `tenish-ergon`) pins the whole suite (cabal 0.10.0,
techne 0.22.0, daedalus 0.19.1, kobo 0.3.139). All of it comes from PyPI:

```sh
uv tool install tenish-ergon
```

cryptography publishes no Intel Mac build after version 48, so an Intel Mac gets 48.0.1 and every other machine gets
51.0.1. Three flaws fixed in 49 and 50 stay open there: GHSA-jwv3-5hgf-82ww and GHSA-m2h6-j472-rp4c, in checking
certificate chains, and GHSA-g6cj-pr64-35w5, in decrypting PKCS#7 messages. ergon's own code uses neither. To avoid them,
run ergon on Linux or an Apple silicon Mac.

From a clone, `uv tool install ./ergon` does the same. To install one commit into an existing venv:

```sh
<venv>/bin/python -m pip install --no-deps --force-reinstall \
  "tenish-ergon @ git+https://github.com/tenishai/ergon@<sha>"
```

(`ergon @ git+...` fails: the package is `tenish-ergon`, the import and command are `ergon`.)

## First run: the packaged lab set

```sh
ergon check lab-6b              # validate the set file, check its ports are free (not for a [deploy] set)
ergon up                        # start the packaged lab-6b set; Ctrl-C or `ergon down` stops it
ergon status                    # each child, its pid, whether its port answers, busy or idle
ergon cbl dispatch agent-a hi   # cabal's own CLI, pointed at this set
ergon down
```

The lab set has no model, so its agents start and serve but every task fails at the model. That
is deliberate: it tests the wiring with no key.

## Your own set

1. Make a directory with an `ergon.toml` and one bundle directory per agent (see
   [04](04-set-file.md) for the keys, and `src/ergon/sets/lab-6b/` for bundles).
2. `ergon check path/to/ergon.toml`.
3. If any agent uses `engine = "claude-code"`: `ergon login path/to/ergon.toml` once. It opens
   `claude auth login` in the set's own config dir, `~/.ergon/<set>/claude`.
4. If any seat is a Fate: `ergon fates path/to/ergon.toml` to render the bundles from ergon's
   built-in Fates (or fetch the agents release `[fates] agents` names).
5. `ergon up path/to/ergon.toml`. It stays in the foreground and supervises. To run it in the
   background, detach it fully:

   ```sh
   nohup ergon up path/to/ergon.toml >> ~/.ergon/<set>/logs/ergon-up.log 2>&1 < /dev/null & disown
   ```

## Day to day

| To | Run |
|---|---|
| See what's running and who's busy | `ergon status --set <set>` |
| Follow a child's log | `ergon logs --set <set> -f <child>` (child is `cabal` or an agent name) |
| Send an agent a task and wait | `ergon cbl --set <set> dispatch <agent> "brief"` |
| Send without waiting | `ergon cbl --set <set> dispatch --detach <agent> "brief"` |
| Send to the first idle agent of a group | `ergon cbl --set <set> dispatch --detach group:<name> "brief"` |
| Be told when it ends | add `--notify <agent>` (needs `--detach`) |
| Hold it until later | add `--not-before <ISO time or HH:MM>` (needs `--detach`) |
| Chat | `ergon cbl --set <set> chat --no-stream <agent>` |
| List tasks | `ergon cbl --set <set> tasks` (`--scheduled`, `--tree <root>`) |
| Read one task | `ergon cbl --set <set> task <id>` |
| Answer a question an agent asked | `ergon cbl --set <set> task <id> --answer "text"` |
| Cancel | `ergon cbl --set <set> task <id> --cancel` |
| Stop | `ergon down --set <set>` (refuses while tasks run) |
| Stop once the running tasks finish | `ergon down --set <set> --drain [--timeout S]` |
| Stop now; running tasks fail | `ergon down --set <set> --force` |
| Restart, e.g. after changing the set file | `ergon restart --drain <set file>` |
| Upgrade ergon | back up cabal's database first: [Upgrading](#upgrading) |
| Do one job and stop | `ergon run <set file> --brief <brief>` ([07](07-ergon-run.md)) |
| Split a big goal into issues, approve them, and work through them | `ergon plan new`, `show` and `approve`, then `ergon run --plan` ([07](07-ergon-run.md#plans)) |

`ergon cbl` is cabal's own `cbl` with the set's address and operator login filled in, so anything
`cbl --help` lists works through it.

## Upgrading

A new ergon can bring a new cabal, which changes its database when it first starts. An older cabal can't be relied on to
read the changed one, so back it up first. It holds the set's tasks, review runs, spend and plans. The
[changelog](../../CHANGELOG.md) says when a version changes the database.

```sh
ergon down --set <set> --drain                            # let running tasks finish, then stop
cd ~/.ergon/<set>/cabal/data
sqlite3 cabal.db ".backup cabal-before-upgrade.db"        # a plain file copy can miss recent writes
sqlite3 cabal-before-upgrade.db "pragma quick_check"      # prints ok
uv tool upgrade tenish-ergon
ergon fates path/to/ergon.toml                            # only if a seat is a Fate
ergon up path/to/ergon.toml
```

To go back, stop the set and install the version you had (`uv tool install tenish-ergon==<version>`). In the same
directory, delete `cabal.db-wal` and `cabal.db-shm` if they're there, and copy `cabal-before-upgrade.db` over `cabal.db`.
Run `ergon fates` again if a seat is a Fate, then start the set. Anything done since the backup is lost.

These steps are for a set under `ergon up`, with cabal's database where ergon puts it.

## Watching and asking: `ergon serve`

`ergon serve` runs beside a set. Open `/work` on it for a page of what needs you, what's in progress
and what's done, or connect a chat client to its MCP server at `/mcp` to look, ask for a review, or
give a wright a task. On your own machine it answers on loopback only and needs no token. The set
file's `[serve]` table limits what a chat client may start. Every setting is in the
[command reference](../reference.md#commands).

## Scheduled work

A `[[schedule]]` entry in the set file books a recurring task while the set is up:

```toml
[[schedule]]
name = "nightly-sweep"
at = "02:30"
days = ["mon", "tue", "wed", "thu", "fri"]
tz = "America/New_York"
agents = ["wright-secundus"]
message_file = "briefs/nightly.md"
notify = "primus"            # optional: tell this agent how each one ended
```

ergon books each next start in cabal as a scheduled task (it shows in `tasks --scheduled`); cabal
fires it. Nothing is booked while the set is down. Bookings are signed with the operator login, so
a set with schedules needs `[cabal] operator_token_ttl_s` of at least 8 days (the default is 30),
and the set needs a restart within about three weeks to keep booking.

## Worktrees

Coding agents work in git worktrees. ergon keeps a receipt for each one it makes, so it only ever
touches its own:

```sh
ergon worktree new --set S --repo ~/src/proj --branch feat/x --key x   # makes ~/src/proj-wt-x
ergon worktree bind --set S x TASK_ID      # which task it's for
ergon carry --set S --all                  # is each worktree's work pushed or in a PR? exit 0/1/3
ergon reap --set S                         # what would be removed; --apply removes merged ones
```

`reap` removes a worktree only when its PR is merged, it is clean, and no running task holds it.
If its tip isn't the merged head, it pushes the tip to `wright/rescue/<key>` first,
or, if that push fails, saves a git bundle in `<state>/rescue`.

## Spend: the meter

`[cabal] meter = true` routes each agent's model calls through cabal, which counts input and output
tokens per task and per task tree. Add `meter_task_budget` or `meter_root_budget` (tokens) to cap
them; without a budget it only measures. A call refused for budget ends its task `failed` with
reason code 702. The meter forwards each call unchanged with the agent's own key or login and
stores no credential.
