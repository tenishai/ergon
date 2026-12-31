# 04 The set file

One TOML file, usually `ergon.toml`, describes a set. Paths in it are relative to the file,
except `[models.*] key_file` and `[fates] python`, which are read as written (a relative one
resolves against the directory you run ergon from). ergon refuses unknown keys in `[deploy]`,
`[limits]`, `[run]`, `[serve]`, `[fates]`, `[[schedule]]` and `[claude_code]`; in `[set]`, `[cabal]`,
`[models.*]` and `[[agent]]` a misspelt key is ignored. ergon passes `[cabal.review]` to cabal as
given, and cabal ignores keys it doesn't know, so a misspelt review key fails silently: compare it
against cabal's `identity.toml.example`. A `[liminal]` table from a set file written before ergon
stopped starting liminal is ignored with a warning.

## A worked example

A set with two coders on Claude Code and the three Fates reviewing their PRs, all on one
machine:

```toml
[set]
name = "wright"

[cabal]
port = 17700
dispatch_timeout_s = 43200          # how long cabal waits on an agent's answer
meter = true                        # count every model call per task

[cabal.review]                      # cabal's PR review engine (see 05)
enabled = true
max_running = 1
seats_default = ["constance", "temperance", "prudence"]
seat_kinds = { constance = "prepass", temperance = "prepass", prudence = "github_review" }
prepare_command = ["env", "FATES_WORKSPACES=/home/me/.ergon/wright/workspaces",
  "/path/to/agents/scripts/fates-dispatch.sh", "--prepare-only",
  "--notes", "{notes}", "--prepass", "{prepass}", "--prepass-dir", "{prepass_dir}", "{seat}", "{repo}", "{pr}", "{sha}"]

[cabal.review.repos."tenishai/ergon"]
merge = false                       # review only; a person merges

[fates]
post = true                         # Prudence posts her review on the PR

[[agent]]
name = "wright-secundus"
bundle = "wright-secundus"
port = 19721
group = "wright"
engine = "claude-code"

[[agent]]
name = "wright-tertius"
bundle = "wright-tertius"
port = 19722
group = "wright"
engine = "claude-code"

[[agent]]
name = "prudence"
fate = "prudence"
port = 19733
group = "fates"
engine = "claude-code"
# ...constance and temperance the same way

[claude_code]
config = "claude-config"            # CLAUDE.md, settings.json, hooks/ copied into the set's config dir
```

`--prepass-dir` needs agents v0.1.5 or later: an older `fates-dispatch.sh` refuses it, so every review
would fail. Leave it out for an older checkout. It takes effect from cabal 0.9.0.

## Tables and keys

### `[set]`

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | The set's name: its state directory `~/.ergon/<name>/`, and its default namespace on Kubernetes |

### `[cabal]`

| Key | Default | Meaning |
|---|---|---|
| `port` | 7400 | cabal's port on loopback |
| `dispatch_timeout_s` | 43200 when unset | How long cabal waits on an agent's answer. cabal's own default (30 s) fails long tasks, so ergon sends 12 hours. A hung task holds its seat that long |
| `operator_token_ttl_s` | 30 days | Life of the operator login ergon makes. At least 8 days if the set has `[[schedule]]` |
| `github_token_secret` | none | A file in `secrets/` holding a GitHub token. Under `ergon up` only cabal's daemon gets it. On Kubernetes the same Secret also goes to the render Job (to clone), to Prudence's seat (to post), and to the runner of an agent that takes dispatches and whose scripts ask for `GH_TOKEN`, such as Nemesis (to list and clone) |
| `meter` | false | Route model calls through cabal's token meter |
| `meter_task_budget` | none | Tokens (input + output) per task; needs `meter` |
| `meter_root_budget` | none | Tokens per task tree; needs `meter_task_budget` |

`[cabal.review]` and `[cabal.review.repos."owner/name"]` are cabal's review settings, written into
its `identity.toml` as `[review]`. See [05](05-fates.md).

### `[models.<source>]`

A model source, which `[[agent]] model = "<source>/<id>"` points at.

| Key | Meaning |
|---|---|
| `api_base` | The OpenAI-style base URL, e.g. a LiteLLM gateway's `http://<host>:4000/v1`. Required when a litellm or pi agent uses this source, and for a rendered seat |
| `key_file` | A file holding the key. ergon reads it; on Kubernetes it becomes a Secret |
| `tunnel` | macOS only: `user@host`, an ssh jump host. ergon picks a free local port and forwards it to `api_base` through that host |

### `[[agent]]` (one per seat)

| Key | Meaning |
|---|---|
| `name` | Unique in the set; not `cabal`. Give one of `archetype`, `bundle` or `fate` too |
| `archetype` | One of ergon's own agents: `wright`, `primus`, `nemesis`, or a Fate (`constance`, `temperance`, `prudence`) |
| `image` | For an agent that takes dispatches, in a rendered set only: the image its runner uses, when its scripts need tools `[deploy] image` doesn't have. Nemesis's is `ghcr.io/tenishai/ergon:<version>-scan` |
| `bundle` | The bundle directory |
| `fate` | `constance`, `temperance` or `prudence`: one of ergon's built-in Fates (or from `[fates] agents`); `archetype = "<Fate>"` says the same |
| `port` | Its A2A port |
| `group` | Lets `dispatch group:<name>` pick the first idle member |
| `engine` | `litellm` (default), `claude-code` or `pi`. A rendered wright uses `pi` or `claude-code`; a rendered Fate `litellm` or `claude-code` |
| `model` | `<source>/<id>`, for litellm and pi agents (a rendered pi wright needs one). A claude-code agent takes its model from its bundle or tiers file and is refused a `model` |
| `tiers` | A tiers file (`DAEDALUS_TIERS`) mapping tier words like `fast` or `best` to models |
| `ssh_key` | Wrights only: a private key's file name in the set's secrets dir (a deploy key). On Kubernetes it becomes a Secret and the seat pushes with git over SSH through its proxy |

### `[fates]`

| Key | Default | Meaning |
|---|---|---|
| `agents` | `"builtin"` | `"builtin"` (or no key, or no `[fates]` table) runs ergon's own Fates; a `tenishai/agents` release tag such as `"v0.1.5"` runs that release instead |
| `post` | false | Prudence posts her review to GitHub as the reviewer account, with the token in `secrets/prudence-gh-token` |
| `models` | none | Seat to model id, for the rendered bundles, e.g. `{ prudence = "openai/<model id>" }`. A Fate that isn't on Claude Code needs its entry: the id in its `model` isn't used, so without one it would call Anthropic with no key, and ergon refuses the set (only a `[models.<source>]` with no `api_base` is let through). On Claude Code the defaults are `claude-opus-5-6` for Prudence and `claude-sonnet-5-6` for the other two |
| `efforts` | Prudence `high`, the others `medium` | Seat to Claude Code's effort level: `low`, `medium`, `high`, `xhigh` or `max`, e.g. `{ prudence = "medium" }`. Only for a Fate on Claude Code, and not with an `agents` release before v0.2.0 |
| `python` | ergon's own | The interpreter for the Fates' tool servers. It needs the `mcp` package |
| `repo` | | Where the release comes from; only with a release tag, refused with the built-in Fates |
| `runner` | none | How the Fates run PR code without holding a credential: a command prefix list that runs `runner-exec` as another user, or `"pod"` (a fresh runner pod per seat and review, Kubernetes only). With none, Prudence runs no commands, and Temperance's and Constance's run as the seat's own user |

### `[claude_code]`

`config = "<dir>"`: your `CLAUDE.md`, `settings.json` and `hooks/` for the set's Claude Code
agents. `ergon up` copies them into `~/.ergon/<set>/claude` every start and leaves the login alone.
A dir holding a login file is refused, and so is `config` when no agent has `engine = "claude-code"`.

### `[[schedule]]`

`name`, `at = "HH:MM"`, `days` (default every day), `tz` (IANA, default the machine's), `agents`,
`message` or `message_file`, optional `metadata` table, optional `notify = "<agent>"`. For an agent
that takes dispatches, such as Nemesis, give `target` and optional `options` in place of the message
([reference](../reference.md#starting-an-agent-ergon-dispatch)). See [03](03-using-ergon.md#scheduled-work).

### `[limits]`

Caps on what the set's agents use on a build host through `mash-run`: `runs` (2), `cpus` (4),
`memory` (`"16g"`). Only add it once the build hosts have a `mash-run` with set slots.

### `[run]`

How `ergon run` delivers the primus's questions to you: `ask_command`, `ask_fallback_command`
(argv lists with `{run}`, `{set}`, `{id}`, `{question}`, `{for_whom}`, `{deadline}`),
`ask_deadline_h` (24) and `ask_max_open` (5). See [07](07-ergon-run.md).

### `[serve]`

The limits on `ergon serve`'s write tools (`request_review`, `cancel`, `start_work`, `answer`), and in a rendered set, `ergon serve` itself; the [command reference](../reference.md) has the detail.

| Key | Default | What |
|---|---|---|
| `review_repos` | none | Repos (`owner/name`) whose PRs `request_review` may send to the Fates; empty allows none |
| `max_open_reviews` | 2 | Reviews started through `ergon serve` that may be open at once |
| `max_reviews_per_day` | 10 | Reviews started through `ergon serve` per UTC day |
| `work_targets` | none | Who `start_work` may give a task: wright names, or `group:<name>` for a group of wrights; empty allows none. A Fate seat, the primus or Nemesis is refused |
| `max_work_budget` | 200000 | The most tokens one task's budget may be; cabal's meter enforces it, so `start_work` needs `[cabal] meter = true` |
| `max_open_work` | 2 | Tasks started through `ergon serve` that may be open at once; a task waiting on a question counts, and so does a send whose reply was lost until `cancel request:<request_id>` frees it |
| `token_secret` | none | A file in the set's secrets dir holding `ergon serve`'s bearer token. A rendered set, where a `[serve]` table makes `ergon render` run `ergon serve` beside the set (`40-serve.yaml`), needs it or a sign-in |
| `oidc_issuer` | none | A rendered set's sign-in: the OpenID Connect provider as a browser reaches it, e.g. bento's Dex. Needs `oidc_secret`, `public_url` and `oidc_internal_url` |
| `oidc_internal_url` | none | The same provider as a Service in the cluster, `http://<service>.<namespace>.svc...` |
| `oidc_client_id` | `ergon` | ergon's client at the provider |
| `oidc_secret` | none | A file in the set's secrets dir holding that client's secret |
| `oidc_audiences` | the client id | The `aud` values a chat client's token may carry; in bento, `["ergon", "open-webui"]` |
| `public_url` | none | The Work page as a browser reaches it, e.g. `https://<box>:8443/work` |

### `[deploy]` (Kubernetes only)

| Key | Default | Meaning |
|---|---|---|
| `image` | required | The ergon image, with a tag or digest: `ghcr.io/tenishai/ergon:<vX.Y.Z>` for a release, or `:<short sha>` for a build of main. `:main` moves, so pin a version or a sha |
| `namespace` | the set name | The Kubernetes namespace |
| `storage` | `"5Gi"` | The set's one volume |
| `proxy_image` | ergon's pinned Smokescreen | The image every egress proxy runs |
| `proxy_allow` | the three GitHub hosts | Hostnames the GitHub proxies let through (`egress-proxy`; `egress-proxy-github-claude`, for Prudence and the wrights on Claude Code and for cabal when it meters a Claude Code seat; and the `<agent>-egress-proxy` of every agent that takes dispatches); the Claude hosts are fixed ([09](09-egress.md)) |
| `wright_image` | | The `-dev` image a rendered wright seat runs; required when one renders |
| `api_server` | read from the cluster | The API server as pods reach it, `<ipv4>:<port>`, for `[fates] runner = "pod"` and for `[serve]`. Left out, `ergon render` and `ergon apply` read it from the cluster's `kubernetes` EndpointSlice through `ERGON_KUBECTL` |

## Things that catch people

- **A set file can't name a host.** Every child binds to `127.0.0.1` under `ergon up`.
- **Changing `[fates]` means re-rendering.** `ergon up` re-renders each Fate in memory and refuses
  if it doesn't match what's on disk; run `ergon fates <set file>` again.
- **A Fate's bundle must not set `engine.claude_code.config_dir`.** It would bypass the set's login
  and files.
- **`notify` names an agent of the set**, never a `command:`; a set file can't make cabal run a command.
