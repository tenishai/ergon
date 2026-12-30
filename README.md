# ergon

**A small team of AI agents that works on your repository: one builds, three review.**

[![CI](https://github.com/tenishai/ergon/actions/workflows/ergon.yml/badge.svg)](https://github.com/tenishai/ergon/actions/workflows/ergon.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/tenishai/ergon/blob/main/LICENSE)
[![Image](https://img.shields.io/badge/image-ghcr.io%2Ftenishai%2Fergon-2496ED)](https://github.com/tenishai/ergon/pkgs/container/ergon)

> **Status: early.** ergon runs a set of agents on one machine or on k3s today. The team that takes
> a problem end to end without you is still being built.

ergon (ἔργον, *the work*) starts the [tenish suite](https://github.com/tenishai) as one supervised
set: a [cabal](https://github.com/tenishai/cabal) that passes work between agents and a
handful of [daedalus](https://github.com/tenishai/daedalus) agents.

![An ergon set: you hand cabal a brief; cabal passes it to a wright, which writes code, and to the Fates, who review your pull request.](https://raw.githubusercontent.com/tenishai/ergon/main/docs/images/ergon-set.svg)

## What it does

- **Writes code.** Wrights are coding agents: each takes one task, changes the code on a branch,
  runs the tests it touched and pushes.
- **Reviews your pull requests.** Label a PR `ready-for-review` and three review agents read it in
  turn: Constance checks the claims agree, Temperance checks they're true, Prudence reviews the code
  and gives the verdict.
- **Does a job and stops.** `ergon run` hands a brief to the primus, which splits it into tasks for
  the wrights, and the run ends when a check you wrote passes.
- **Plans bigger work.** `ergon plan new` splits a goal into issues; you approve them, and
  `ergon run --plan` works through them.
- **Runs where you do.** As processes on your machine with `ergon up`, or on k3s (including
  [bento](https://github.com/tenishai/bento)) with `ergon render` and `ergon apply`.
- **Talks to your chat client.** `ergon serve` is an MCP server: from Claude Code or any other
  MCP client you can see the work in flight and what needs you, ask for a review or cancel one,
  give a wright a task with a token budget, answer a worker's question, and check what setup
  still lacks, within limits the set file sets. On Kubernetes, `ergon render` runs it beside a set
  that has a `[serve]` table.

## The agents

ergon ships its own agents, so you don't write one to get started.

| Agent | What it does |
|---|---|
| **wright** | Takes one task, makes a branch in a checkout, changes the code, runs the tests for what it touched, and pushes. Its instructions forbid force-pushing and pushing to main, and it opens a pull request only when the brief asks. It runs on Claude Code or on pi, locally or on Kubernetes. A set can have several wrights in a group, and cabal hands each task to the first idle one. |
| **primus** | Leads a job under `ergon run`: turns the brief into tasks for the wrights, reads what comes back, and ends the run when the done-check passes. It writes no code. |
| **the Fates** | Constance, Temperance and Prudence, the three reviewers above. Prudence posts the verdict on GitHub. |
| **nemesis** | Looks for security problems in code that has already merged. `ergon nemesis scan` runs four scanners with no model; she judges what they find and records why. Her tools only look and record, and she changes no code. |

You can also bring your own agent as a daedalus bundle. The guide covers [the wrights](https://github.com/tenishai/ergon/blob/main/docs/guide/06-wrights.md), [the primus](https://github.com/tenishai/ergon/blob/main/docs/guide/07-ergon-run.md), [the Fates](https://github.com/tenishai/ergon/blob/main/docs/guide/05-fates.md) and [Nemesis](https://github.com/tenishai/ergon/blob/main/docs/guide/16-nemesis.md).

## Install

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install tenish-ergon
```

On an Intel Mac you get cryptography 48.0.1, the last release with a prebuilt file for it. Everyone else gets 51.0.1. [What that means](https://github.com/tenishai/ergon/blob/main/docs/guide/03-using-ergon.md#install)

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

[First install](https://github.com/tenishai/ergon/blob/main/docs/guide/11-first-install.md) walks through that step by step.

## Documentation

| | |
|---|---|
| [In a bento](https://github.com/tenishai/ergon/blob/main/docs/guide/10-bento.md) | Set ergon up by asking for it in Chat |
| [Guide](https://github.com/tenishai/ergon/blob/main/docs/guide/README.md) | The moving parts, the set file, reviews, jobs, Kubernetes, bento |
| [Command reference](https://github.com/tenishai/ergon/blob/main/docs/reference.md) | Every command, flag, file and exit code |
| [Design](https://github.com/tenishai/ergon/blob/main/docs/design.md) | Why ergon is shaped the way it is |
| [Contributing](https://github.com/tenishai/ergon/blob/main/CONTRIBUTING.md) | Tests, pull requests, the DCO |

Questions and feedback: [open an issue](https://github.com/tenishai/ergon/issues).

## License

MIT. Copyright (c) 2026 tenish and the ergon contributors. See [LICENSE](https://github.com/tenishai/ergon/blob/main/LICENSE) and
[NOTICE](https://github.com/tenishai/ergon/blob/main/NOTICE).
