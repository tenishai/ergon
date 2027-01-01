# Changelog

What changes for someone using ergon. Versions are the tags on PyPI (`tenish-ergon`) and the image
(`ghcr.io/tenishai/ergon`). Add a line under Unreleased in the pull request that makes the change.

## Unreleased

### Added

- **Nemesis, an agent that looks for security problems in code that is already merged.** `ergon nemesis scan` runs gitleaks,
  trufflehog, semgrep and osv-scanner over whole repositories, with no model. The new `nemesis` archetype then judges what is
  new and records why. A run in which a repository or scanner failed, or a finding was left without a verdict, ends `failed`, not `completed`. `ergon dispatch nemesis --target set:<set>`, or a schedule with that target, does both. `ergon nemesis list` shows the result. A secret a scanner finds is stored
  only as a keyed hash, a short checksum and a few features, and is masked in what the agent reads (the guide has the limits). See [the guide](docs/guide/16-nemesis.md).
- **One way to start an agent** (issue 150): an agent, a target and options. An agent says what it accepts in a `dispatch.yaml`
  in its folder, with a script that prepares its work and one that reads the result. `ergon dispatch`, or a `[[schedule]]` with a
  `target`, starts it. Nemesis works this way; the Fates still start from cabal's review runs.
- **`ergon render` runs agents that take dispatches**, Nemesis included, each as one pod in which only the part without a
  model holds the GitHub token. `[[agent]] image` gives that part its tools, the new `-scan` image has Nemesis's scanners, and
  `ergon dispatch --rendered <set file>` starts one. `--profile wrights` and `all` now include them.

### Fixed

- `ergon reap --apply` could lose a commit made in a worktree while reap was checking it: the worktree went and its branch was
  deleted with the new commit on it. Reap now keeps both if the branch or the worktree has moved from the commit it checked,
  and keeps the branch if it moved after the worktree was removed.
- The `-dev` image's pi uses minimatch 11.0.25, which fixes three ways a file pattern could use up CPU or memory.
- Chat couldn't show plans: `list_work` left them out, though the Work page had them. It now returns each plan with who acts
  next on every issue (issue 156).

## 0.6.0 (2026-12-29)

### Added

- **A plan that outlives one run** (issue 121). `ergon plan new` has the primus split a goal into issues and store them in
  cabal. `ergon plan show` and `ergon plan approve` let you read it and approve it. `ergon run --plan <id>` works through it:
  the primus sends out the issues that can start, ergon runs their checks, and a run that is stopped or waits for you is carried
  on by the next one. The Work page shows each plan and who acts next.
- **`[fates] efforts` sets how hard each reviewer thinks**, such as `{ prudence = "medium" }`, for reviewers on Claude Code.

### Changed

- ergon pins cabal 0.10.0 (was 0.9.0). **It migrates cabal's database when it starts, so back that up first.**
- **The built-in reviewers run newer models, cost more and block more.** Prudence runs Claude Opus 5.6 at high effort;
  Constance and Temperance run Sonnet 5.6 at medium. A review by all three goes from about $0.71 to $2.30 at list price. In
  a test on past pull requests, Prudence found the known problem in 16 of 19, up from 10, and blocked 10 of 18 she had
  approved before. To go back to the old models at about their old effort, set `models = { prudence = "claude-opus-5-5", constance = "claude-sonnet-5-5",
  temperance = "claude-sonnet-5-5" }` and `efforts = { prudence = "medium" }` under `[fates]`. A set that names an
  `agents` release without `models` gets the new models too.
- **Constance and Temperance give their whole list in one report**, and mark each problem as behaviour or wording. With
  `[cabal.review] prepass_findings = "collect"` only behaviour blocks a review.

### Fixed

- **ergon installs on an Intel Mac** (issue 135). It pinned a cryptography that has no Intel Mac build, so the install tried to
  compile it and failed without Rust. An Intel Mac now gets 48.0.1, which has three known flaws; see
  [using ergon](docs/guide/03-using-ergon.md#install). Other machines still get 51.0.1.
- **A new set with reviewers starts** (issue 143). On one machine, `ergon up` stopped with `tools.workspace.parent ... is not a
  directory`, because nothing made that folder before the first review. `ergon fates` now makes it.

## 0.5.0 (2026-12-28)

### Added

- **The primus hears when a review ends, however it ends.** In an `ergon run`, a review that Constance or Temperance stopped is not
  posted on GitHub, so the primus waited until its time limit. Waiting on a pull request now ends when its review does, and a new
  tool, `review`, gives the primus the findings to hand to a wright.

### Changed

- **The primus can't end a run by accident while work is open.** `finish` is refused and records nothing while a task of the
  run is submitted, working or scheduled, and names those tasks. It is refused too when cabal can't say. `force` ends the run anyway and abandons them.
- A wright with a question no longer has to guess. It pushes what it can, puts its questions first in its reply and ends with
  `STATUS: question`. The answers go in a new task that any wright can continue from the branch. Every wright reply now ends
  with a `STATUS:` line.
- ergon pins kobo 0.3.139 (was 0.3.138).
- ergon's tests also run on Python 3.14.

### Fixed

- **`ergon run` no longer hangs when cabal or an agent is alive but stops answering.** It retried for ever and said so only in warnings.
  After 10 minutes with no usable answer (`ERGON_RUN_UNANSWERED_S`) it tells the operator, stops the set and exits 75, and the same
  command resumes the run.
- A question from the primus, or its reminder, is no longer sent again and again when ergon can't record that it was sent, such as on a
  full disk. ergon sends it once, records it when it can, and tells the operator once per outage.
- `consult` passes on what the curator said when it failed (`workspace refused`, for example). Before, the primus saw only `ended failed`.
- The setup page also shows the plain `kubectl` command that reads the one-time code, for a helper that runs outside bento.
- **A primus wake that fails no longer loses what it reported.** In an `ergon run`, settled tasks, answers and pull request changes
  that a failed wake carried were never shown to the primus again. The next wake now repeats them.
- Prudence's reviews end with the version of her instructions (`persona: sha256:…`). In an ergon set that line always said
  `unknown`.
- **`ergon restart --drain` no longer kills running tasks in a set that `ergon restart` started.** `ergon down` and `ergon restart` didn't
  recognise such a set as running, so they stopped it without asking what was running, with or without `--drain`.
  They also ask now when the supervisor was killed and the set's cabal is still running.
- A set with a Fate on a model gateway and no `[fates] models` entry for it is refused, and the message names what to add. Before, the
  set loaded, and every review by that Fate called Anthropic with no key and failed.

## 0.4.0 (2026-12-25)

### Changed

- ergon pins kobo 0.3.138 (was 0.3.137).

### Added

- **Update ergon from Chat.** After the box is upgraded, `setup_status` and the setup page say that ergon is on
  another version than the box brings, and the setup helper has an `update_ergon` plan that moves it there.

### Fixed

- `get_work` gives the reason cabal recorded when a review stops or a task fails, and the last error of each reviewer that hasn't passed, with anything token- or key-shaped taken out.
- `start_work` says which names take work in the description of its `worker` field, and again when it refuses one.
- A developer fetches with prune at the start of a task, and checks GitHub before it says a branch is there.
- A setup plan that adds a repo checks that the stored GitHub token can work on it, when no new one is entered.
- A setup plan refuses an `engine` it can't change, instead of ignoring it.
- The setup page names both causes when a token with only `public_repo` can't see a repo.
- The setup tools and page say that the GitHub token is for ergon and its reviewers, and that developers never get it.
- **A set on Kubernetes no longer stops answering after 30 days.** Nothing renewed its login to its own
  cabal, so the Work page and the work tools failed once it ended, and applying again couldn't repair it.
  cabal's pod now has a second container, `login`, that renews it about once a week. A set whose login has already ended
  gets a new one from `ergon apply` (in bento, the next approved plan), which restarts cabal and cuts
  off tasks running then.
- `setup_status` says when that login has ended, instead of that cabal doesn't answer.
- **A setup plan is `done` only once ergon can be used.** It was marked done as soon as the manifests were
  sent, even when the image couldn't be pulled. The helper now waits for cabal, the workers'
  registration and `ergon serve`, and otherwise the plan fails and names what isn't ready.
- **The Fates no longer start on settings from an earlier install.** `ergon apply --no-wait`, which setup
  plans use, now waits for the render Job before it puts them in.

## 0.3.0 (2026-12-24)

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
  Work page take the person's own token. A GitHub token is checked against every repo of the plan before
  it is stored: one that can't see a repo, or a classic one with no `repo` scope (`public_repo` is
  enough for a public repo), is refused with the reason. On a box with no sign-in the page asks for a
  one-time code, and shows the command that prints it. See `docs/setup-helper.md`.
- `ergon render --cluster-scoped` prints only a set's namespaces and admission policy, for whoever
  holds cluster rights; `ergon apply --namespaced-only` puts in the rest, so a namespaced
  ServiceAccount can apply a set.
- Guide page 15: installing and using ergon for someone, written for an AI agent.
- **`ergon render` renders the token meter** (`[cabal] meter = true`). Each Claude Code seat and each
  seat with a model sends its calls through cabal's meter, with a key `ergon apply` makes once per
  seat (`<set>-meter-<seat>`). cabal hashes the keys at start, so no key or hash is in a rendered
  file. A metered seat on a gateway has no network rule of its own to the gateway, so a budget on a
  task, from `ergon run` or `start_work`, holds for it; a Claude Code seat keeps its way to the Claude
  API for its login, so it could bypass the meter. cabal may reach the metered seats' gateways, and
  when it meters a Claude Code seat it moves to `egress-proxy-github-claude` to reach the Claude API.
  When apply makes a meter key for a set that already runs, cabal and that seat restart to read it, as
  for any changed Secret (see Fixed).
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
- ergon pins cabal 0.9.0 (was 0.7.1) and techne 0.22.0 (was 0.20.0). A set can cap a pull request's review
  rounds with `[cabal.review.rounds] max`. cabal won't merge a pull request whose closing keyword names no
  open issue (`check_closing`, on by default). Prudence gets every pre-pass report. cabal won't start if a
  repo's `concordance_seat` isn't one of its `seats`. It updates its database when it first starts, so back up
  `~/.ergon/<set>` before you upgrade a set you want to keep.
- ergon pins daedalus 0.19.1 (was 0.18.0) and kobo 0.3.137 (was 0.3.86). No set or bundle
  change is needed. An agent on a LiteLLM model can now open tools on demand (`tools.defer_over` in its
  bundle), which is off unless you set it.
- The wright image's pi is 1.11.0, up from 1.10.0 (with minimatch 11.0.13 and semver 7.8.6); a pi wright on it passed a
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

- **A rendered set with `[serve] work_targets` crash-looped `ergon serve`** ("isn't one of this
  set's agents or groups") and failed the render Job: both read the render Job's copy of the set
  file, which drops the wrights. `ergon serve` now reads its own copy, `serve.toml` in the set's
  ConfigMap: every agent, and no schedules, push-key file names, `tiers` or model key paths. An
  agent given by a host `bundle` path is written as `archetype = "wright"`, or as `"primus"` when
  the bundle is ergon's primus archetype, so serve tells wrights apart as the host does. The
  render Job's copy leaves `work_targets` out.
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
  new push key, which it copies at start. While External Secrets hasn't yet put a new value into
  its Secret, nothing restarts on the old one.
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
