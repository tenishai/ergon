# 13 Where things run, and what's next

As of the night of 2026-12-22, ergon main `4e12432`. This page goes stale fastest; check the PR
numbers before relying on it.

## What's running

| Where | What | Shape |
|---|---|---|
| team server, container `bento` | A bento box. Its k3s also runs the Fates in namespace `fates` on Claude Code with the operator's Claude login (ergon PR 185), watching a scratch repo. A full round passed there on 2026-12-22, with Prudence's runner pod on gVisor (before Temperance and Constance had theirs) | bento, plus standalone ergon on Kubernetes |
| team server, container `bento-fates` | A scratch k3s on bento's recipe running the Fates on Claude Code with the operator's Claude login (ergon PR 185). No gVisor, so the Fates' runner pods can't start there | standalone ergon on Kubernetes |
| team server, `gateway-litellm-1` | The LiteLLM model gateway (`:4000`), with a budgeted key per use (`fates`, `wrights`). The `fates` key is nearly spent, which is why reviews moved to Claude Code | |
| a laptop | The wright set under `ergon up`: a primus, three wrights and the three Fates on Claude Code. It reviews ergon PRs until the deployed Fates take over | `ergon up` |

## What's on main

- `ergon up`, `status`, `down`/`restart` with drain, `cbl`, `logs`, schedules, the meter, colleague
  passes, worktree receipts with `carry` and `reap`.
- `ergon run` with the primus seat, its ledger tools, code-driven waits and questions, resume.
- The Fates built into ergon (`src/ergon/archetypes/fates/`), used when `[fates]` names no
  agents tag; cabal's review engine with the merge gate.
- `ergon render` and `ergon apply`: Fate and wright seats, deny-all egress through Smokescreen, a
  register Job, the Fates' runner pods on gVisor. `[deploy] api_server` is read from the cluster
  when left out. cabal and the Fate seats restart themselves when their config changes.
- Fate seats on Claude Code with the operator's Claude login, one login per seat, and the move
  between a gateway and Claude Code. Wright seats on Claude Code render the same way (issue 45),
  checked by render tests only so far.
- The primus and wright archetypes, and the `archetype =` key that names any of ergon's agents in a
  set file (`fate =` still works).
- `ergon serve`: the Work page, a read-only page of every piece of work in flight, who has it and what
  it waits on, one section per set; the same as JSON and as MCP tools for chat, with `request_review`,
  `cancel`, `start_work` and `answer` limited by the set's `[serve]` table, and `setup_status`. `ergon render` runs it beside a set that has one
  (see the [command reference](../reference.md)). It can sign people in through bento's Dex (issues 48
  and 51), and `ergon render` passes those settings from the `[serve]` table. bento's Dex lists
  its callback for the `ergon` client (tenishai/bento PR 42), and the setup helper passes the box's
  sign-in to the set it installs.
- MIT licence, with CI on GitHub-hosted runners.
- One image, `ghcr.io/tenishai/ergon:<version>`, with kubectl and Claude Code, and a `-dev` variant
  with toolchain packs and pi.
- bento: the suite in a box, kobo's first-run model page, sign-in, Slack, agentgateway per agent,
  gVisor.

## In review

| PR | What |
|---|---|
| ergon 175 | This guide |

## Next: getting ergon to the other teams

The aim is a working ergon that Shaz's and Kyle's teams run and improve with us. The first shape is
a bento with the Fates applied into it, on each person's own Claude login, reviewing their own
repos. What stands in the way:

- **Cut a release** that includes PRs 185 and 190, so the image and the install name one version.
- **A starter set file and walkthrough** are in [11 First install](11-first-install.md); ergon issue
  77 asks for one that `ergon` writes itself.

## Designed, not built

- **The Fates and wrights in bento's own cabal**, as kobo agents, with kobo as the one place
  definitions come from.
- **Per-seat identities** under `ergon up`: today every agent is the operator's Unix user
  (ergon issue 26).
- **agentgateway as the Fates' model gateway**, in place of LiteLLM. Deferred: bento's
  agentgateway has no Claude route yet. (Render now reaches a gateway that is a Service in the cluster by its
  namespace and port, as well as one written by IP or hostname.)

## Open issues worth knowing

| Issue | Why it matters |
|---|---|
| ergon 179 | The rest of Claude Code seats: the set's Claude Code config files, a terms check (wrights: issue 45) |
| ergon 26 | Under `ergon up`, agents run as you and can read your credentials |
| ergon 59 | `restart --drain` once stopped a set without draining it |
| ergon 124 | Nothing bounds a cabal or agent that is alive but not answering |
| bento 27 | Try running without `--privileged` |
| bento 8 | kobo can't read the runtime version from bento's image tag |
