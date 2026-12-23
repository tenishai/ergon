# ergon

**A small team of AI agents that works on your repository: one builds, three review.**

[![CI](https://github.com/tenishai/ergon/actions/workflows/ergon.yml/badge.svg)](https://github.com/tenishai/ergon/actions/workflows/ergon.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/tenishai/ergon/blob/main/LICENSE)
[![Image](https://img.shields.io/badge/image-ghcr.io%2Ftenishai%2Fergon-2496ED)](https://github.com/tenishai/ergon/pkgs/container/ergon)

> **Status: early.** ergon runs a set of agents on one machine or on k3s today. The team that takes
> a problem end to end without you is still being built.

ergon (ἔργον, *the work*) starts the [tenish suite](https://github.com/tenishai) as one supervised
set: a [cabal](https://github.com/tenishai/cabal) that passes work between agents, a
[liminal](https://github.com/tenishai/liminal) gateway for their tools, and a handful of
[daedalus](https://github.com/tenishai/daedalus) agents.

![An ergon set: you hand cabal a brief; cabal passes it to a wright, which writes code, and to the Fates, who review your pull request.](https://raw.githubusercontent.com/tenishai/ergon/main/docs/images/ergon-set.svg)

## What it does

- **Reviews your pull requests.** Label a PR `ready-for-review` and three review agents read it in
  turn: Constance checks the claims agree, Temperance checks they're true, Prudence reviews the code
  and gives the verdict.
- **Does a job and stops.** `ergon run` hands a brief to the set and ends when a check you wrote
  passes.
- **Runs where you do.** As processes on your machine with `ergon up`, or on k3s (including
  [bento](https://github.com/tenishai/bento)) with `ergon render` and `ergon apply`.

## Install

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/tenishai/ergon
```

## Quick start

```sh
ergon up                         # the packaged lab set, on 127.0.0.1
ergon status                     # each child, and each agent busy or idle
ergon cbl dispatch agent-a hi    # send an agent a task
ergon down                       # stop the set
```

The lab set has no model, so its agents start but can't answer. That's on purpose: it proves the
wiring without a key.

## Use it on your repository

`ergon init` writes a set file and a starter brief for your repo, naming nothing of ours. Its agents
run on Claude Code.

```sh
ergon init ~/src/my-repo         # then follow what it prints
```

To get only the reviews, inside a bento:

```sh
ergon init --bento ghcr.io/tenishai/ergon:<version> --watch you/your-repo --reviewer your-bot
```

[First install](https://github.com/tenishai/ergon/blob/main/docs/guide/13-first-install.md) walks through that step by step.

## Documentation

| | |
|---|---|
| [Guide](https://github.com/tenishai/ergon/blob/main/docs/guide/README.md) | The moving parts, the set file, reviews, jobs, Kubernetes, bento |
| [Command reference](https://github.com/tenishai/ergon/blob/main/docs/reference.md) | Every command, flag, file and exit code |
| [Design](https://github.com/tenishai/ergon/blob/main/docs/design.md) | Why ergon is shaped the way it is |
| [Contributing](https://github.com/tenishai/ergon/blob/main/CONTRIBUTING.md) | Tests, pull requests, the DCO |

Questions and feedback: [open an issue](https://github.com/tenishai/ergon/issues).

### Seeing the work: `ergon serve`

```
ergon serve <set file> [<set file> ...] [--listen 127.0.0.1:8090]
```

`ergon serve` answers what the named sets are doing, in two forms built by the same code, so they can't disagree (issues 48 and 49). It stores nothing and reads every source afresh on each request.

- `GET /work` returns JSON: one block per set (`?set=<name>` for one), with the seats (status, ready, restarts, age, and what each is working on), the work items grouped as `needs_you`, `in_progress` and `done_today`, and `errors`, which names any source that failed. A failed source's fields come back empty, never stale.
- `POST /mcp` is an MCP server with three read-only tools: `list_work`, `get_work` (one item, with each reviewer's reply) and `list_workers`. It answers JSON-RPC as plain JSON, the Streamable HTTP transport without a stream, so Open WebUI, Claude Code and other MCP clients can connect to it.

A work item is keyed by its PR (`owner/repo#N`) once cabal has a review run for it, and only the PR's newest run counts. Runs that ended more than 7 days ago are left out. An approved PR waits on your merge, and a failed review waits on you; a task that stopped with a question is keyed by its task id and waits on your answer. A running task that isn't a review seat's is keyed by its task id too: cabal's task rows don't name a PR, so a wright's coding task isn't joined to the PR it opens later. Title, state and checks come from GitHub, cached for 60 seconds, with `GITHUB_TOKEN` or `GH_TOKEN` if set (without one, only public repositories answer). A PR that GitHub shows merged or closed today counts as done today; one closed earlier is left out.

The seats come from the processes `ergon up` recorded, or, when `ergon serve` runs in the cluster beside a rendered set (`KUBERNETES_SERVICE_HOST` is set and the set has `[deploy]`), from the set's pods through the pod's ServiceAccount, which needs only to list pods in the set's namespace. cabal is read with the operator login in the set's cabal home; that token never leaves for anywhere but cabal.

On loopback it needs no token, and refuses a request whose browser `Origin` isn't loopback. Anywhere else it refuses to start without `ERGON_SERVE_TOKEN`, and then every request but `GET /healthz` must carry that token as a bearer. One token means cabal records every request as the operator; per-person sign-in comes before a second person uses it.

## License

MIT. Copyright (c) 2026 tenish and the ergon contributors. See [LICENSE](https://github.com/tenishai/ergon/blob/main/LICENSE) and
[NOTICE](https://github.com/tenishai/ergon/blob/main/NOTICE).
