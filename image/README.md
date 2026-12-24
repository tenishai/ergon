# The Fates image

`ghcr.io/tenishai/ergon` runs your own cabal with the three Fates in it, in one
container. Label a pull request and it reviews it:

1. **Constance** checks that each claim agrees everywhere it appears.
2. **Temperance** checks that what the diff claims is true.
3. **Prudence** reviews the code, with their reports in her brief (only Temperance's when
   the image carries a cabal before 0.9.0), and posts her review on the pull request.

Each Fate keeps its own memory between reviews. Nothing merges: you merge once Prudence has
approved the head you're merging.

Inside the container, `ergon up` runs a cabal core (its review engine watches your repos)
and the three Fates as daedalus agents on Claude Code. They run from the copy ergon ships, unless `FATES_AGENTS` names a tenishai/agents release. Everything they keep is
in one volume.

## What you need

- Docker (or Podman).
- A Claude subscription (Pro or Max). The Fates run on Claude Code. You log the container
  in once.
- A GitHub token on the reviewer account, `prudence-tenishai`. A maintainer makes one per
  person while logged in as that account: classic with `repo` scope, or, for an organization's repos
  the account is a member of, fine-grained with:
  - **Repositories:** the tenishai repos you want reviewed. Add `tenishai/agents` only if
    `FATES_AGENTS` names one of its releases (it is cloned, and it is private).
  - **Permissions:** **Pull requests: read and write**, **Issues: read and write** (the
    engine removes the label once it has taken a pull request), **Contents: read**.
  - **Expiry:** a date of your choosing.

  Every runner posts as the same account, so the review is what counts as the approval on
  `main`. Never share a token between people.

## Start it

```sh
docker volume create fates

# Once: log the set's Claude Code in. It prints a URL; open it, approve, paste the code back.
docker run -it --rm -v fates:/data -e FATES_REPOS=tenishai/kobo \
  ghcr.io/tenishai/ergon:<version> login

# Then run it. ~/.config/fates.env holds GH_TOKEN=<the token>, chmod 600.
docker run -d --name fates --restart unless-stopped -v fates:/data \
  --env-file ~/.config/fates.env \
  -e FATES_REPOS="tenishai/kobo tenishai/sero" \
  ghcr.io/tenishai/ergon:<version>

docker logs -f fates                # ergon's output: each child starting, then reviews
docker exec fates fates status    # see "Commands" below
```

Then add the label `ready-for-review` to a pull request in one of those repos. The engine
takes it (and removes the label), runs Constance and Temperance, then Prudence, and posts
the review. Push again and add the label again for another round.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `FATES_REPOS` | required | The repos whose pull requests it reviews, `owner/name`, space- or comma-separated. |
| `FATES_LABEL` | `ready-for-review` | The label that starts a round. Only someone with write access to the repo can start one with it. |
| `FATES_POST` | `1` | `0` runs the round and posts nothing; the reviews stay in the volume. Use it to try the Fates out first. cabal then takes Prudence's verdict from her reply (LGTM passes; anything else asks for changes) instead of looking for her posted review. Read her review with `docker exec fates fates cbl task <task id>`. |
| `FATES_POLL` | `60` | Seconds between the engine's checks for the label, at least 30. A labelled pull request can wait this long before its round starts. |
| `FATES_AGENTS` | `builtin` | `builtin` runs the Fates ergon ships. A tenishai/agents release tag, e.g. `v0.1.4`, clones and runs that release instead. |
| `GH_TOKEN` | required for `up` | The token above. The entrypoint writes it into the volume's secrets at mode 600 and removes it from the environment before ergon starts. |

The set file the entrypoint writes is at `/data/fates.toml`. It's rewritten at every start
from these variables, so change the variables, not the file. `docker run ... setfile`
prints it without starting anything.

## Commands

The image's entrypoint takes one command (`up` when none is given):

| Command | What it does |
|---|---|
| `up` | Writes the set file and the secrets, renders the Fates from their release, and runs `ergon up`. |
| `login` | Logs the set's Claude Code config dir in. Needs `-it`. Once per volume, and again if the login expires. |
| `status` | `ergon status` for the set: each child, whether it answers, and whether each Fate is busy. |
| `logs <child>` | The path of one child's log, e.g. `logs prudence`. |
| `cbl <args>` | cabal's own CLI against the set, e.g. `cbl review list`. |
| `setfile` | Prints the set file these settings make, and exits. |

With the container running, the same commands are `docker exec fates fates <command>`, e.g. `docker exec fates fates status`.

## One trust domain

cabal, ergon and the three Fates run as one user, which can read the token in `secrets/`, the
Claude Code login, and the container's environment, including `GH_TOKEN` as passed to
`docker run`. A pull request they review is untrusted input, and all three Fates run commands
on it: Constance and Temperance a fixed list (git, grep, cat, python3 and the like), Prudence
any, including the project's tests. Those commands run as a second user, `runner`, on a copy
of the checkout, and `runner` can read none of that. The three
seats share that one user, so code run for one could read or change another's copy. With `FATES_AGENTS` set to v0.1.4 or
older, only Prudence's do.

The Fates themselves still share the first user, so don't lean on this alone: give the token
only the repositories and permissions above, and an expiry. Separate identities per agent are
ergon issue 26.

## Where things are kept

Everything is in the volume, under `/data/fates/`:

- `homes/<fate>/` holds each Fate's own techne memory. They're separate stores, so
  Prudence's lessons don't mix with Temperance's. A Fate can't write knowledge itself:
  lessons go in through the operator's teach lane.
- `cabal/` holds cabal's database: review runs and their outcomes.
- `claude/` holds the set's Claude Code login. It's never your own `~/.claude`.
- `secrets/` holds the token and cabal's keys, at mode 600.
- `logs/` holds one log per child.
- `workspaces/` holds the checkout of each pull request under review. The engine removes
  each one when its step ends.

Upgrading the image keeps all of this; the volume is the state.

## Not yet

- **Local models:** the Fates run on Claude Code only. A model behind LiteLLM needs a way
  to pass the time and context limits through ergon to the Fates (tenishai/agents PR 205
  adds them to the Fates themselves).
- **Shared memory:** each Fate remembers its own reviews. Sharing lessons between Fates, and
  up to a house archivist, waits on ergon's 6b test (issue 19); since ergon stopped starting
  liminal, a set has no shared store of its own, and tenishai/ergon issue #1 has the open question.
