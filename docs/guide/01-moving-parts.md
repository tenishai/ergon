# 01 The moving parts

Every service below is its own repo under `tenishai/`. Each runs alone and treats the others as
optional: a missing sibling degrades a feature instead of stopping the service.

## The services

| Service | What it does |
|---|---|
| **daedalus** | The agent runtime. An agent is a bundle directory; daedalus loads it, serves it over A2A, CLI or Slack, and runs its turns on an *engine*: its own LiteLLM loop, Claude Code through the Agent SDK, or the pi coding agent. Tool calls go through a fail-closed approval layer. |
| **cabal** | The broker. Every task between agents goes through its dispatch router, which checks a short-lived JWT and passes the work on. It also keeps task state, schedules tasks, runs the PR review engine, and meters model spend. |
| **liminal** | An MCP gateway. One connection per agent, many tool handlers behind it (files, web fetch, memory, notify). In ergon it serves the shared knowledge stores. |
| **techne** | Agent memory in SQLite: sessions, knowledge, recall. Each agent has its own techne home. |
| **kobo** | The web app where people compose, deploy, teach and talk to agents. In bento it is the front page. |
| **agents** (repo) | Private. Where the Fates and the primus were written. ergon now ships its own copy of the Fates (and the primus and a wright), so a set needs agents only if `[fates] agents` names a release tag. |
| **ergon** | Runs a set of daedalus agents with a cabal and a liminal, either as processes or on Kubernetes. Adds jobs (`ergon run`), worktree tracking and the primus's tools. |
| **bento** | The whole suite in one container (k3s inside Docker), with kobo, cabal, liminal, agentgateway, sero and bab installed. |
| **agentgateway** | Upstream project. In bento, kobo configures it as each agent's gateway to models and MCP tools, with a key and a spend limit per agent. |
| **sero** | Secrets on OpenBao. In bento it holds the agents' keys and passes. |
| **bab** | One allow / approve / deny check per tool call, on OpenFGA. |
| **gojira** | Deploys services to Kubernetes. bento carries a prototype of its Kubernetes target (`gojira-k8s`), which deploys the agents kobo composes. |

## How a task travels in an ergon set

A person (or the primus, or the review engine) dispatches a task to an agent by name. cabal
checks the caller's token, records the task, and sends it to the agent over A2A. The agent runs
it on its engine, calling its model and its tools, and replies. cabal records the outcome and
tells anyone who asked to be notified.

```mermaid
sequenceDiagram
    participant Op as operator (ergon cbl)
    participant C as cabal
    participant A as agent (daedalus)
    participant M as model (direct, or via cabal's meter)
    participant L as liminal
    Op->>C: dispatch agent-a "brief" (operator token)
    C->>C: check token, record task (submitted)
    C->>A: A2A task (agent's own token)
    A->>M: model calls
    A->>L: tool calls (knowledge, files)
    A-->>C: reply (completed / failed / input-required)
    C-->>Op: outcome; notify subscribers
```

Three things in that picture matter later:

- **Tokens.** Every hop carries a short-lived token cabal minted for that caller and target. ergon
  mints the tokens a set needs at start-up and keeps them in the set's state directory.
- **The meter.** With `[cabal] meter = true`, every agent's model calls go through cabal, which
  counts input and output tokens per task and per task tree, and can refuse calls past a budget.
- **Questions.** An agent can stop with `input-required` instead of guessing. The task waits until
  someone answers it through cabal.

## How the pieces sit in each shape

```mermaid
flowchart LR
  subgraph up["ergon up (one machine, loopback)"]
    E1[ergon supervisor] --> C1[cabal]
    E1 --> L1[liminal]
    E1 --> A1[agent processes]
  end
  subgraph k8s["ergon render + apply (k3s)"]
    C2[cabal pod] --- S2[one pod per seat]
    S2 -.proxy only.-> P2[Smokescreen egress proxies, one per allowlist]
    C2 --- R2[runner pod per review]
  end
  subgraph bento["bento (k3s in Docker)"]
    K3[kobo] --> G3[gojira-k8s] --> A3[agent namespaces]
    K3 --> C3[cabal]
    A3 --> AG3[agentgateway]
  end
```

- **`ergon up`** is the developer harness: every child a process on `127.0.0.1`, supervised by
  ergon. Our wright set ran this way on a laptop until December 2026; dev work is moving to a shared server.
- **`ergon render` / `ergon apply`** is the deployed shape: ergon's own k3s, built on bento's
  recipe but without bento's suite. One pod per seat, deny-all egress. The Fates' bundles come from
  ergon's own copy, not from kobo.
- **bento** is the product shape: kobo is where agents are defined. The Fates and wrights joining
  bento's cabal as kobo agents is designed but not built (see [13](13-status.md)).

## What each shape does *not* have

| | `ergon up` | `ergon render` | bento |
|---|---|---|---|
| Isolation between agents | none: one Unix user, the operator's `HOME` (ergon issue 26) | a pod per seat, own volume parts, NetworkPolicy | a namespace per agent |
| Who defines agents | the set file and bundle dirs | the set file, ergon's built-in Fates and wright bundle dirs | kobo |
| Wright seats | yes | yes, on pi or Claude Code | designed |
| Web UI | none (CLI only) | none | kobo |
