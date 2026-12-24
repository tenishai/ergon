# Changelog

What changes for someone using ergon. Versions are the tags on PyPI (`tenish-ergon`) and the image
(`ghcr.io/tenishai/ergon`). Add a line under Unreleased in the pull request that makes the change.

## Unreleased

### Security

- **Temperance and Constance no longer run a pull request's code as the user holding the keys**. Their
  checks can start Python on the code under review. In the image they now run as the `runner` user, as
  Prudence's already did. On Kubernetes with `[fates] runner = "pod"`, each of the three gets its own
  runner pod, `runner-<seat>`, with no network, no token and gVisor. A set with no `runner`, such as
  one `ergon init` writes for `ergon up`, still runs them as your own user, on a scratch copy.
- **A Fate's mistyped `<SEAT>_RUNNER` or `<SEAT>_COMMANDS` refuses every command**.
  Before, the seat ran its checks as its own user, or could run any program.

### Added

- **Prudence gets every pre-pass report, not only the last one**, in the sets ergon writes
  (`--prepass-dir` in `prepare_command`). It needs cabal 0.9.0; with an older cabal she gets the last one.
- **`ergon setup serve`, bento's setup helper:** someone asks in Chat or Claude Code for ergon, and
  the model proposes a plan it can't approve. The person approves it on a page and enters the
  GitHub token there, never in chat. The plan installs or removes ergon, adds or removes
  developers, or changes the repos, on the box's own model or on Claude Code. The helper holds
  rights in ergon's two namespaces only (given the API server's address, which bento passes), and
  can store secrets through sero. A set with developers has the token meter on and the developers
  as `start_work`'s targets, so they can be given work from Chat, each task held to its budget
  (on Claude Code, for the calls it sends through the meter).
  On a box with sign-in, the set's `ergon serve` gets the same sign-in, so Chat's tools and the
  Work page take the person's own token. See `docs/setup-helper.md`.
- `ergon render --cluster-scoped` prints only a set's namespaces and admission policy, for whoever
  holds cluster rights; `ergon apply --namespaced-only` puts in the rest, so a namespaced
  ServiceAccount can apply a set.
- Guide page 15: installing and using ergon for someone, written for an AI agent.
- **`ergon render` renders the token meter** (`[cabal] meter = true`; the rest of issue 45). Each
  Claude Code seat and each seat with a model sends its calls through cabal's meter, with a key
  `ergon apply` makes once per seat (`<set>-meter-<seat>`). cabal hashes the keys at start, so no
  key or hash is in a rendered file. A metered seat on a gateway has no network rule of its own to
  the gateway, so a budget on a task, from `ergon run` or `start_work`, holds for it; a Claude Code
  seat keeps its way to the Claude API for its login, so it could bypass the meter. A gateway
  written as a hostname is put in `NO_PROXY`, and one that is a Service in another namespace is
  reached by a rule on that namespace and port. cabal may reach the metered seats' gateways, and when
  it meters a Claude Code seat it moves to `egress-proxy-github-claude` to reach the Claude API.
  When apply makes a meter key for a set that already runs, cabal and that seat roll to read it,
  as below for any changed Secret.
- **What an existing rendered set sees after upgrading, without the meter** (rendered on the
  previous main and on this change, then diffed). A gateway written as an IP renders as before. One
  written as a hostname is now in `NO_PROXY` on every pod that has a proxy, so those pods roll once
  on the next apply. One that names a Service (`<svc>.<ns>.svc[.cluster.local]`) is reached by a
  rule on its namespace and port instead of on the address it resolved to (a Service's cluster IP,
  which a network rule never matches on k3s), and that address leaves `NO_PROXY`; such an
  `api_base` needs an explicit port and a namespace other than the set's, or render refuses it.
- **`ergon render` renders the token meter** (`[cabal] meter = true`). Each Claude Code seat and each
  seat with a model sends its calls through cabal's meter, with a key `ergon apply` makes once per
  seat (`<set>-meter-<seat>`). cabal hashes the keys at start, so no key or hash is in a rendered
  file. A metered seat on a gateway has no network rule of its own to the gateway, so a budget on a
  task, from `ergon run` or `start_work`, holds for it; a Claude Code seat keeps its way to the Claude
  API for its login, so it could bypass the meter. cabal may reach the metered seats' gateways, and
  when it meters a Claude Code seat it moves to `egress-proxy-github-claude` to reach the Claude API.
  When apply makes a meter key for a set that already runs, it restarts cabal and that seat, which
  read the key only at start. That restart counts as a change: with tasks running, apply is refused
  (exit 75) and names what would restart, `--drain` waits for them, and `--force` goes ahead. Each
  Deployment restarts at most once, and a drained cabal is drained again after it restarts.
- **Render handles a model gateway written as a name.** A hostname is put in `NO_PROXY` on every pod
  that has a proxy. A Service (`<svc>.<ns>.svc[.cluster.local]`) is reached by a rule on its namespace
  and port, not on its cluster IP, which a network rule never matches on k3s. Such an `api_base` needs
  an explicit port and a namespace other than the set's, or render refuses it.
- **A rendered wright can run on Claude Code**, on the operator's Claude login, as a rendered Fate
  can. Give it `engine = "claude-code"`, no `model`, and an `engine.claude_code` table in
  its bundle. Its working dir moves into its home, its config dir is scrubbed to the login on each
  start, `ergon apply` says how to sign it in, and it reaches GitHub and the Claude hosts through
  `egress-proxy-github-claude`, which also allows `ssh.github.com` when it has a push key.
- A wright's commits run the target repo's own commit checks (`scripts/check_*.sh`), as our own
  checkouts do: ergon points git's `core.hooksPath` at a loader it installs, through the agent's
  environment under `ergon up` and `ergon run`, and through the seat's gitconfig when rendered. `ergon
  check` warns about a local agent whose bundle doesn't pass the hooks path to its engine.

- **The Work page**: open `/work` on `ergon serve` in a browser to see what needs you, what
  is in progress, what finished today and what each agent is doing. It is read-only and refreshes
  every 15 seconds. Programs still get JSON there, and always at `/work/api`.
- **`ergon serve`** answers what a set is doing, for a person or a chat client.
  `GET /work` returns the seats and the work, grouped as needs you, in progress and done today.
  `POST /mcp` is an MCP server with the same data as tools: `list_work`, `get_work` and
  `list_workers`. On loopback with no token and no sign-in, it refuses a request whose `Host` or
  browser `Origin` isn't loopback, and ignores an `Authorization` header. Anywhere else it needs
  `ERGON_SERVE_TOKEN` or a sign-in (below), and with either set, every request but `GET /healthz`
  and the sign-in pages says who is asking.
- **`request_review` and `cancel`**, the first MCP tools that act. A chat client can ask
  the Fates to review a pull request, or cancel a review or a task. The set file's new `[serve]`
  table limits them: which repos (`review_repos`, none by default), how many reviews may be open at
  once (`max_open_reviews`, default 2) and how many may start per day (`max_reviews_per_day`,
  default 10). The server enforces the limits, not the chat model.
- **`start_work`, `answer` and `setup_status`** MCP tools. `start_work` gives a worker named in the
  new `[serve] work_targets` (a wright, or `group:<name>`) a task of its own, with a token budget that
  cabal's meter enforces; it's refused while the set's meter is off. A budget is at most
  `max_work_budget` (default 200,000 tokens), and at most `max_open_work` (default 2) of its tasks are
  open at once. A retry with the same `request_id` returns the first task. A send whose reply was lost
  says so (retry with the same `request_id`, not a new one) and holds a place until cabal shows its
  task, looked up by its context id; `cancel` with `request:<request_id>` frees the place of one that
  never started. `list_workers` shows each set's `work_targets`. `answer` replies to a task of one of
  the set's agents that stopped with a question. `setup_status` says what a set has and lacks (cabal,
  GitHub tokens, the model, repos, workers, start_work) with the next step for each gap; it never
  returns a secret, only where one goes and whether it's there.
- **`ergon render` runs `ergon serve`** beside a set whose set file has a `[serve]` table:
  `40-serve.yaml`, with a Service on port 8090, a ServiceAccount that may only get and list the set's pods,
  egress to cabal, the API server and `egress-proxy`, and its token from `[serve] token_secret`.
  `ergon serve --bind-all` loads a set whose seats bind every interface, as rendered seats do.
- **`ergon render` passes the sign-in** to a rendered `ergon serve`. The new `[serve]` keys are
  `oidc_issuer`, `oidc_internal_url` (the provider as a Service in another namespace, written with the
  provider pod's port; the pod may reach that namespace on that port only), `oidc_client_id` (default
  `ergon`), `oidc_secret` (a file holding the client secret), `oidc_audiences` and `public_url`.
  `ergon apply` makes the Work page's session key once and never replaces it. With a sign-in,
  `token_secret` is optional.
- **Sign-in for `ergon serve`** through an OpenID Connect provider such as bento's Dex. A chat client
  can send the person's own provider token, as Open WebUI does with `system_oauth` (the token's `aud`
  must be in `ERGON_SERVE_OIDC_AUDIENCES`, by default the client id), and a browser can sign in to the
  Work page and get a session cookie. A provider token is checked against the provider's keys; the
  cookie is signed with ergon's own key. A review request records who asked, and every write logs it.
  For now anyone the provider signs in may use every tool. Set `ERGON_SERVE_OIDC_ISSUER` to turn it
  on, with `ERGON_SERVE_OIDC_CLIENT_SECRET`, `ERGON_SERVE_PUBLIC_URL` and `ERGON_SERVE_SESSION_KEY`;
  in a rendered set, the `[serve]` keys above. The shared `ERGON_SERVE_TOKEN` still works. The JSON
  and the MCP server also answer under `/work` (`/work/api`, `/work/mcp`).
- The README describes the wrights and the primus beside the Fates, and the guide has a page on the
  wrights.

### Changed

- The Fates' tool servers start with ergon's own Python unless `[fates] python` names another. A bare
  `python3` often lacks the `mcp` package, which left a seat with no command tool.
- ergon pins daedalus 0.19.1 (was 0.18.0) and kobo 0.3.137 (was 0.3.86). No set or bundle
  change is needed. An agent on a LiteLLM model can now open tools on demand (`tools.defer_over` in its
  bundle), which is off unless you set it.
- The wright image's pi is 1.11.0, up from 1.10.0 (with minimatch 11.0.13); a pi wright on it passed a
  live task.
- A rendered Claude Code Fate's config dir is scrubbed of anything Claude Code would load: down to
  the login when the seat starts, and, in a set whose `[cabal.review]` has a `prepare_command`, its
  `CLAUDE.md`, settings, hooks, plugins and skills before each review. A review that took over a
  seat could otherwise plant instructions or hooks there for that seat's later reviews.

- The rendered register Job's container mounts only cabal's home on the set's volume, the one
  directory it reads and writes, instead of the whole volume.

- `SECURITY.md` says which release gets fixes and what's in scope, now that ergon ships. The
  glossary lists the Fates in the order they run, and `init.py`'s docstring says the `--bento` set
  posts reviews.

- A rendered set has one egress proxy per allowlist, so Constance and Temperance on Claude Code reach
  only the two Claude hosts and no longer GitHub. `egress-proxy` keeps the GitHub list for cabal, the
  render Job, `ergon serve`, Prudence on a gateway and the pi wrights; `egress-proxy-claude` serves
  Constance and Temperance on Claude Code, and `egress-proxy-github-claude` Prudence and the wrights
  on Claude Code, and cabal when it meters a Claude Code seat (see the meter entry above).

- The guide's pages are renumbered in reading order: 06 is now the wrights, and first install is
  page 11. Page 13 is now the known limits, in place of a status page about our own machines.

### Fixed

- **A job waiting for a free developer showed nowhere.** list_work and the Work page now show it (cabal holds it
  `scheduled` or `submitted`), as in progress with state `waiting`. Before, with one busy
  developer, a second job looked lost until the first ended.

- **A rendered set with `[serve] work_targets` crash-looped `ergon serve`** ("isn't one of this
  set's agents or groups") and failed the render Job: both read the render Job's copy of the set
  file, which drops the wrights. `ergon serve` now reads its own copy, `serve.toml` in the set's
  ConfigMap: every agent, and no schedules, push-key file names, `tiers` or model key paths. An
  agent given by a host `bundle` path is written as `archetype = "wright"`, or as `"primus"` when
  the bundle is ergon's primus archetype, so serve tells wrights apart as the host does. The
  render Job's copy leaves
  `work_targets` out. The first `ergon apply` after upgrading a set with `[serve]` adds
  `serve.toml`, so the ConfigMap changes: `ergon serve` rolls and the Jobs run again, and for a
  set with `work_targets` the Fate seats roll too. Like any change, it's refused with exit 75
  while tasks run, until `--drain` or `--force`.
- The setup helper's check of the box's model sends the box's key. bento's model door checks the
  key first and answers 401 without it, which the helper took as "ready", so `setup_status` said
  ready on a box with no model. A refused key now reads "key refused".
- **Reinstalling after "remove ergon and delete its data" failed on every try.** The helper
  deleted the push key in sero but kept its public half on disk, so the next install reused it,
  stored no private half, and waited for a developer's push-key Secret that never came. Deleting
  the data now deletes the helper's own copies too: the set's whole state dir under the helper (its
  secrets among it), the set file and the rendered files.
- Work given from Chat left `list_work` and the Work page as soon as it ended. A `start_work` task
  that ended today, whenever it started, now shows under `done_today`, and each task shows the
  first line of its brief, cut at 80 characters, as its title (a task given before this release
  has none). `get_work` on a task not yet started returned its brief as the reply; it returns
  none.
- A finished setup plan was described against what's installed now ("Adds 1 developer, making 4"
  when there were 3). It keeps the sentence it was approved with.
- `ergon serve` and the setup helper stop on SIGTERM. As a pod's PID 1 with no handler for it, the
  kernel dropped the signal, so each restart waited out the 30 s grace period.
- `start_work`'s schema gives `request_id`'s length and characters, so a model gets it right the
  first time.
- **A replaced GitHub token or model key reaches what reads it.** `ergon apply` used to write the
  new value and restart nothing, so cabal, ergon serve and the seats kept the old token or key
  until something else restarted them. Now each Secret has a generation in ConfigMap
  `<set>-secret-generations`, raised when its value changes (compared in memory; never printed or
  hashed). Each Deployment that reads it at start carries those generations in its pod template
  and rolls once. That counts as a change: with tasks running, apply is refused (exit 75) and names
  what would restart, `--drain` waits for them, and `--force` goes ahead. A restart that a stopped or
  refused run owes is done by the next apply. Two applies at once can't lose a raise, a trailing
  newline isn't a change, a seat running without cabal restarts too, and a wright restarts for a
  new push key, which it copies at start. The setup page does the same when a plan replaces the
  token: it stores nothing for an unchanged token, and for a new one it waits up to 10 minutes for
  running reviews, then says cabal and ergon serve were restarted. If they weren't (reviews still
  ran, or sero's value hadn't reached the Secret), it says so, and the next plan that installs or
  changes ergon finishes the restart once the value is there, never on the old one. Through sero,
  a replaced value used to take up to an hour to reach its Secret, because External Secrets saw
  the same ExternalSecret again; the helper now syncs it at a one-minute refresh until it arrives,
  then puts it back at an hour.

- **The setup page asks for the GitHub token that works.** A classic token with `repo` scope works
  in every case. A fine-grained token works only when the repos belong to an organization the
  reviewer account is a member of, because GitHub doesn't give fine-grained tokens to collaborators.

- **The setup page names the real cause when `ergon apply` fails.** Every exit 75 used to read
  "cabal has tasks running", even when apply couldn't ask cabal at all. Now only a refusal for
  running tasks, or a drain that timed out, says so; anything else says "ergon apply failed" with
  apply's own output on the page.

- `ergon check` leaves out the local port test for a set with a `[deploy]` table, whose ports
  belong to pods in the cluster, so it no longer fails a bento set on a port taken on your machine
  (issue 53). The first-install page runs it again.

- `ergon check` leaves out the local port test for a set with a `[deploy]` table, whose ports
  belong to pods in the cluster, so it no longer fails a bento set on a port taken on your machine.
- `ergon apply` fails a Job at once, with the reason, when it has no pod and its pod can't be
  created (a `FailedCreate`, such as a PodSecurity refusal), or when its pod waits on an image or
  config that won't come (`ImagePullBackOff`, `InvalidImageName`, `CreateContainerConfigError` and
  the like), instead of waiting out its 600 s.

### Removed

- **ergon starts no liminal**. Nothing in a set called it: no archetype bundle used it,
  and its archivist store stayed empty. `ergon up` and `ergon run` start one cabal and the agents,
  and agents no longer get `ERGON_LIMINAL_URL` or `ERGON_LIMINAL_TOKEN`. A set file's `[liminal]`
  table is ignored with a warning, and `ergon init` no longer writes one. The packaged `lab-6b`
  agents have no tools. tenish-liminal leaves the pinned suite: cabal is installed with its
  `memory` extra instead of `full`, which would pull liminal back in. A person's MCP client reaches
  a set through `ergon serve`.

## 0.2.0 (2026-12-22)

The first release from the public repository. Issue and PR numbers in this file are this
repository's.

- `ergon init <repo>` writes a set file and a starter brief for your own repository, and
  `ergon init --bento` writes a Fates-only set for a bento.
- tenish-ergon is published to pypi.org on every version tag by Trusted Publishing.
- A short README; the full command reference moves to `docs/reference.md`, and there's an
  AGENTS.md for coding agents.
- The image needs no login to pull: `ghcr.io/tenishai/ergon:v0.2.0` (the Fates image) and
  `:v0.2.0-dev` (the wright image).
