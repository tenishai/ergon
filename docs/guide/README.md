# ergon and bento: a guide

What every moving part is, and how to use ergon, for people and for their agents. It describes the
version it ships with. When this guide and the code disagree, the code is right; please
[open an issue](https://github.com/tenishai/ergon/issues).

## The short version

- **bento** is the whole tenish suite in one container: a single-node k3s with kobo, Chat, cabal,
  agentgateway, sero and bab installed and wired. You run it with one `docker compose up`,
  and kobo's web page is where you make and talk to agents.
- **ergon** runs a *set* of agents that do work: the Fates (three review agents) and the wrights
  (coding agents), each a daedalus agent, all talking through one cabal. It has two shapes:
  `ergon up` runs a set as processes on one machine, and `ergon render` / `ergon apply` run it
  on Kubernetes.
- **Together:** in a bento you ask for ergon in Chat, and approve the plan on a page.

## Reading order

| Page | What it covers | Read it if you |
|---|---|---|
| [01 The moving parts](01-moving-parts.md) | Every service, what it does, and how a task travels between them | read nothing else |
| [02 ergon concepts](02-ergon-concepts.md) | Sets, seats, the set file, state, the two shapes | will touch ergon at all |
| [03 Using ergon](03-using-ergon.md) | Install, `up`, `status`, dispatch, `down`, logs | want to run a set |
| [04 The set file](04-set-file.md) | Every table and key, with a worked example | write or review a set file |
| [05 Reviews: the Fates](05-fates.md) | How a labelled PR becomes three reviews and a verdict | want PRs reviewed |
| [06 Coding: the wrights](06-wrights.md) | What a wright does with a task, its engines, how to give it work, what it can reach | want code written |
| [07 Jobs: `ergon run` and the primus](07-ergon-run.md) | Briefs, the primus seat, waits, questions, exit codes, plans | want a set to do a job and stop |
| [08 ergon on Kubernetes](08-ergon-on-kubernetes.md) | `render`, `apply`, egress, runner pods | deploy a set to k3s |
| [09 Egress](09-egress.md) | What a rendered set can reach, the Smokescreen proxies, their allowlists and logs | a seat can't reach something, or you need to know why it can |
| [10 bento](10-bento.md) | What's in the box, and how ergon runs in it | have a bento, or want one |
| [11 First install](11-first-install.md) | The Fates in your own bento, on your Claude login, reviewing your repos, step by step | want reviews on your repos |
| [12 Troubleshooting](12-troubleshooting.md) | Symptoms and fixes we've already hit | something is wrong |
| [13 Known limits](13-known-limits.md) | What ergon doesn't do yet, or doesn't do well | are about to rely on it |
| [14 Glossary](14-glossary.md) | Every named component and term, in a sentence or two | meet a word you don't know |
| [15 Install it for someone (for an AI agent)](15-ai-agent-install.md) | The whole path for an agent setting ergon up for a person: in a bento through the setup helper, or on their machine; then using it, plans included | you're an agent asked to install or use ergon |
| [16 Security: Nemesis](16-nemesis.md) | Scanning whole repositories for security problems, and who judges them | want what's already merged checked |

## Words used throughout

| Word | Meaning |
|---|---|
| **set** | A group of agents that ergon runs together with one cabal. Defined by a set file (`ergon.toml`). |
| **seat** | One agent's place in a set. "Prudence's seat" is the agent that runs her bundle. |
| **bundle** | A daedalus agent as a directory: `agent.yaml`, `persona.md`, `agent-card.json`, optional tools and skills. |
| **the Fates** | Constance, Temperance and Prudence: the review agents that ship with ergon. |
| **wright** | A coding agent. The wright set's agents write code and open PRs. |
| **primus** | The seat that leads a job under `ergon run`: it hands out tasks and decides when the job is finished. It can't write code. |
| **task** | One piece of work cabal dispatches to one agent. Tasks form trees: a job's root task and everything dispatched under it. |
| **operator** | The person running the set. ergon logs the operator into cabal and uses that login for admin calls. |
| **room** | bento's word for one running box and the agents in it. |
