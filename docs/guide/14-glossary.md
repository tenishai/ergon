# 14 Glossary

Every named thing in ergon and bento, in a sentence or two, with where to read more. Our own
components come first, then the Kubernetes and outside pieces they're built on.

## Our components

| Term | What it is |
|---|---|
| **agents** (repo) | The private repo the Fates and the primus came from. ergon now ships its own copy of the Fates (`src/ergon/archetypes/fates/`); a set uses agents only if `[fates] agents` names a release tag. |
| **apply** (`ergon apply`) | Puts a rendered set into a cluster, creates its Secrets and waits for its Jobs. [08](08-ergon-on-kubernetes.md#apply) |
| **archetype** | An agent definition ergon ships: the Fates, the primus, a wright and Nemesis. A set file names one with `archetype =`. |
| **bab** | One allow / approve / deny decision per tool call, on OpenFGA. In bento. |
| **bento** | The whole suite in one container: k3s inside Docker, with kobo, Chat, cabal, agentgateway, sero and bab installed. [10](10-bento.md) |
| **bundle** | One daedalus agent as a directory: `agent.yaml`, `persona.md`, `agent-card.json`, optional tools and skills. |
| **cabal** | The broker every task goes through: checks the caller's token, records the task, dispatches it over A2A, schedules work, runs the PR review engine and meters model spend. One per set. |
| **cbl** | cabal's command line. `ergon cbl --set <set> ...` runs it against a set's cabal with the operator's login. |
| **Claude login dir** | A Claude Code config directory holding a Claude subscription login, plus the `CLAUDE.md`, settings and hooks Claude Code loads. Under `ergon up` a set's Claude Code agents share one (`~/.ergon/<set>/claude`, signed in with `ergon login`); a rendered Claude Code seat has its own, `claude/` in its home, signed in with `kubectl exec -it ... claude auth login`, and anything else Claude Code would load there is removed when the seat starts and, if `[cabal.review]` has a `prepare_command`, before each review. [08](08-ergon-on-kubernetes.md) |
| **Constance** | The Fate that checks a claim holds the same everywhere it appears (docs, code, comments), not whether it's true. |
| **daedalus** | The agent runtime. Loads a bundle, serves it over A2A, and runs its turns on an engine. |
| **drain** | Telling cabal to start no new tasks and waiting for running ones to end. `ergon apply --drain` and `ergon restart --drain` use it. |
| **engine** | How daedalus runs an agent's turns: `litellm` (its own loop, any model behind a gateway), `claude-code` (Claude Code through the Agent SDK, on a Claude login) or `pi` (the pi coding agent, which rendered wrights can use). |
| **ergon** | Runs a set: one cabal and its agents, as local processes (`ergon up`, `ergon run`) or on Kubernetes (`ergon render`, `ergon apply`). |
| **the Fates** | The three review agents: Constance, Temperance and Prudence. A labelled PR gets a review round from them. [05](05-fates.md) |
| **kobo** | The web app where people make, deploy and talk to agents. bento's front page; it configures agentgateway for each agent. |
| **liminal** | An MCP gateway: one connection per agent, many tool handlers behind it. Neither ergon nor bento runs one. |
| **meter** | cabal counting each task's model tokens by passing the agent's model calls through itself (`[cabal] meter = true`), under `ergon up` and in a rendered set. |
| **operator** | The person running a set. ergon logs them into cabal and uses that login for admin calls. |
| **plan** | A goal split into issues, for work too big for one run. The primus writes it, you approve it, and `ergon run --plan` works through it. It is kept in cabal's database. Not the setup helper's `propose_plan`, which proposes a change to an ergon install. [07](07-ergon-run.md#plans) |
| **primus** | The seat that leads an `ergon run` job: hands out work, waits, and decides when it's done. It can't write code. [07](07-ergon-run.md) |
| **profile** | Which seats a render or the image runs: `fates`, `wrights` or `all` (`--profile`, `ERGON_PROFILE`). |
| **Prudence** | The Fate that reviews a diff for correctness and posts the review on GitHub, as the reviewer account you give her. She can run the PR's tests in a runner pod. Her approval is what a merge is pinned to. |
| **register Job** | The Job that registers each rendered seat in cabal (`cbl persona graduate`), so cabal can dispatch to it. |
| **render** (`ergon render`) | Writes a set as Kubernetes manifests. [08](08-ergon-on-kubernetes.md#render) |
| **render Job** | The Job that runs `ergon fates --bind-all` inside the cluster, writing the Fates' bundles and config onto the set's volume. |
| **review round** | One pass of the Fates over one PR head, seat by seat in the order the run names (`cbl review start` uses `[cabal.review] seats_default`, Temperance then Prudence when unset; `--seats` replaces the list), run by cabal's review engine. A later seat is skipped when an earlier one fails. A failed run can be queued again as its next round (`cbl review retry`). |
| **room** | bento's word for one running box and the agents in it. |
| **runner pod** | A fresh, network-less pod per Fate and review in which the PR's code runs, under gVisor, through `runner-exec`. [08](08-ergon-on-kubernetes.md#the-security-model) |
| **seat** | One agent's place in a set: "Prudence's seat". On Kubernetes, one Deployment and Service. |
| **sero** | Secrets on OpenBao. In bento it holds the agents' keys. |
| **set**, **set file** | A group of agents run together with one cabal, described by a TOML file (`ergon.toml`). [04](04-set-file.md) |
| **techne** | Agent memory in SQLite. Each seat has its own techne home. |
| **Temperance** | The Fate between Constance and Prudence: checks that what a diff adds is true of the code it ships with. |
| **workspace** | The checkout of a PR that a review runs in, under the set's `workspaces/`, read-only to the seats. |
| **wright** | A coding agent. Rendered wrights run pi or Claude Code and push branches over SSH. |

## What they're built on

| Term | What it is, and how we use it |
|---|---|
| **A2A** | The agent-to-agent protocol cabal and daedalus speak: a task is sent, worked and answered over HTTP. |
| **admission policy** | A Kubernetes `ValidatingAdmissionPolicy`: rules the API server checks before it accepts an object. Ours holds every pod in the runners namespace to the rendered runner template. |
| **agentgateway** | An open-source gateway for models and MCP tools. In bento, kobo gives each agent a key and a spend limit on it. Rendered ergon sets don't use it yet. |
| **Claude Code** | Anthropic's coding agent. daedalus's `claude-code` engine drives it; on a Claude subscription its usage counts against the plan, not per-token API spend. |
| **config hash** | An annotation ergon puts on a Deployment with a hash of what the pod reads at start (from its ConfigMap, and for the Fate seats and `ergon serve` the image too), so a changed config restarts the pod. Used for cabal, the Fate seats, the egress proxies, wrights, agents that take dispatches and `ergon serve`. |
| **secret generation** | A counter per Secret in ConfigMap `<set>-secret-generations`, raised when its value changes; a Deployment that reads the Secret at start carries it in an annotation, so a new token or key restarts it once. Never the value or a hash of it. [08](08-ergon-on-kubernetes.md#apply) |
| **gVisor**, **RuntimeClass** | gVisor runs a pod against a user-space kernel, so code in it can't reach the host's kernel directly. A RuntimeClass named `gvisor` selects it; runner pods require it. |
| **init step** | A seat's short first container that makes its directories on the volume before the seat starts. A Claude Code seat's also removes everything in its Claude login dir but the login. |
| **k3s** | A small, single-binary Kubernetes. bento runs it inside a Docker container. |
| **kube-dns** | The cluster's DNS. Every pod may reach it, even under deny-all egress. |
| **LiteLLM gateway** | An OpenAI-compatible proxy in front of model providers, with a budgeted key per use. A gateway seat calls it directly, or through cabal's meter with `[cabal] meter = true`; a rendered seat's network rule names it by IP, or by namespace for a Service in the cluster. |
| **MCP** | Model Context Protocol: how an agent reaches tools. A daedalus bundle lists its MCP servers; tool servers it starts see only part of the environment ([09](09-egress.md#gotchas)). |
| **NetworkPolicy** | Kubernetes rules on which pods a pod may connect to or accept from, by label, namespace or IP. ergon denies all egress, then opens each role's paths. |
| **pi** | A coding agent that daedalus can run as an engine. Rendered wrights can use it, on a gateway. |
| **Pod Security Standard** (`restricted`) | A namespace label that makes the API server refuse pods that run as root, escalate privilege, keep capabilities or skip seccomp. The set's namespace enforces it, and so does the runners namespace when there is one. |
| **PVC**, **subPath** | A PersistentVolumeClaim is the set's one volume. A subPath mounts one directory of it, which is how each seat sees only its own parts. |
| **Smokescreen** | Stripe's HTTP CONNECT proxy that allows or refuses each connection by hostname. A set's only way to the internet, one proxy per allowlist, plus one per agent that takes dispatches. [09](09-egress.md) |
