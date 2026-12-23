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
- **Shows what's in flight.** `ergon serve` answers `GET /work` and offers MCP tools, so a chat
  client can ask what needs you, and within the set's limits ask for a review or cancel one; see the
  command reference.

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

## License

MIT. Copyright (c) 2026 tenish and the ergon contributors. See [LICENSE](https://github.com/tenishai/ergon/blob/main/LICENSE) and
[NOTICE](https://github.com/tenishai/ergon/blob/main/NOTICE).
