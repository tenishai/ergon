# 08 ergon on Kubernetes

`ergon render` turns a set file into Kubernetes manifests, and `ergon apply` puts them into a
cluster. The target is **standalone ergon**: cabal and a pod per seat in a k3s cluster, with no
kobo. It runs in k3s, on its own or as a container, and in a bento's own k3s beside bento's suite.

The `ergon render` and `ergon apply` paragraphs of [the reference](../reference.md#commands) are the full specification.

## Render

```sh
ergon render <set file> -o rendered/ [--profile fates|wrights|all]
ergon render <set file> --cluster-scoped [--profile ...]   # only what needs cluster rights
```

`--profile` (or `ERGON_PROFILE`) picks the seats: `fates` (every `[[agent]]` with `fate =`),
`wrights` (every other agent, Nemesis included) or `all`. A set needs at least one Fate to render.

The set file needs a `[deploy]` table:

| Key | Default | What |
|---|---|---|
| `image` | required | The ergon image the cabal, Fate and Job pods run, `ghcr.io/tenishai/ergon:<version>`. An agent that takes dispatches runs it too, but its runner uses the agent's own `image` when it names one |
| `wright_image` | | The `-dev` image (toolchains and pi; Claude Code is in every image), required when a wright seat renders |
| `namespace` | the set name | Where it all goes; the Fates' runner pods go in `<namespace>-runners` |
| `storage` | `5Gi` | The set's one volume |
| `proxy_image`, `proxy_allow` | Smokescreen v1.0.1, the three GitHub hosts | The image every egress proxy runs, and the hosts every proxy but `egress-proxy-claude` allows; see [09 Egress](09-egress.md) |
| `api_server` | read from the cluster | The API server as pods reach it, `<ip>:<port>`, for `[fates] runner = "pod"` and for `[serve]`. Left out, render and apply read it from the cluster's `kubernetes` EndpointSlice |

Each seat runs on one of two model sources:

- **A model gateway.** The seat names `model = "<source>/<id>"`, and the set has a
  `[models.<source>]` table with `api_base` and `key_file`. The Fates run on daedalus's LiteLLM
  engine and wrights on pi, each with the gateway key as a Secret. Spend is per token, on the key. With `[cabal] meter = true`,
  each seat also has its own meter key, and its calls go through cabal. cabal meters only the seats
  of the profile last rendered, so render a set with Fates and wrights with `--profile all`.
- **Claude Code, on the operator's Claude login.** The
  seat says `engine = "claude-code"` and names no `model`. Spend counts against the plan's usage
  limits instead. See [Claude Code seats](#claude-code-seats).

What render writes:

| File | Objects | Purpose |
|---|---|---|
| `00-namespace.yaml` | Namespace, PersistentVolumeClaim | The set's state volume, laid out like `~/.ergon/<set>/` |
| `05-egress.yaml` | NetworkPolicies, the Smokescreen proxies (one per allowlist, plus one per agent that takes dispatches) | Deny-all egress, then each role's paths ([09 Egress](09-egress.md)) |
| `10-cabal.yaml` | ConfigMap, Deployment, Service | The set's broker and review engine; the ConfigMap holds cabal's `identity.toml`, the set file the render Job reads, and with a `[serve]` table `serve.toml`, the set file `ergon serve` reads |
| `15-render-job.yaml` | Job | Runs `ergon fates --bind-all`, writing the Fates' bundles onto the volume |
| `20-seat-<name>.yaml` | Deployment, Service, NetworkPolicy (and ConfigMap for a wright or an agent that takes dispatches) | One pod per seat, reachable only from cabal |
| `25-register-job.yaml` | Job | Registers each seat in cabal (`cbl persona graduate`), skipping one already registered at its address |
| `30-runner.yaml` | Namespace, NetworkPolicy, ServiceAccount, Role, RoleBinding, ConfigMap, ValidatingAdmissionPolicy and its binding | The Fates' runner pods, with `[fates] runner = "pod"`; each Fate has its own ServiceAccount, Role, binding and ConfigMap (its runner client) |
| `40-serve.yaml` | ServiceAccount, Role, RoleBinding, Service, Deployment | `ergon serve` on port 8090 (the Work page or its JSON at `/work`, only the JSON at `/work/api`, and MCP at `/mcp` and `/work/mcp`), when the set file has a `[serve]` table. Its token is the Secret `<set>-serve`, from `[serve] token_secret`, and with a sign-in (`[serve] oidc_issuer`) its client secret and session key are `<set>-serve-oidc` and `<set>-serve-session`; its Role may only get and list pods in the namespace; it reaches cabal, the API server, DNS (open to every pod), GitHub through `egress-proxy`, and with a sign-in, the provider's namespace on its port |

The files name the Secrets they need but never hold a value, so they are safe to print or commit.
`ergon render` lists the Secrets and where each comes from.

## Apply

```sh
ERGON_KUBECTL="docker exec -i <k3s container> kubectl" \
  ergon apply <set file> rendered/ [--profile ...] [--drain | --force] [--timeout S] [--no-wait] [--namespaced-only]
```

- It refuses a directory that isn't exactly what `ergon render` writes for the set now, so render
  again after any set-file change.
- It creates the Secrets from their sources on this host: the GitHub token from the set's secrets
  dir, each model key from its `key_file` and each wright's push key, passed to kubectl on stdin
  and never printed. A Secret whose source isn't on this host but already exists is kept. cabal's
  master key is made once, and so is the Work page's session key with a sign-in, and each seat's meter key with
  `[cabal] meter = true` (`<set>-meter-<seat>`).
- **A new value reaches what reads it.** cabal, ergon serve and the seats read the GitHub token,
  model keys and meter keys only when they start. When a value changes (a replaced token or key
  file, or a meter key apply makes), its counter in ConfigMap `<set>-secret-generations` goes up
  first, and each Deployment that reads it rolls once, which counts as a change below. If the run
  stops or is refused first, the next apply finishes the restart, even when the value then looks
  unchanged. An unchanged value restarts nothing, and neither does a trailing newline. A seat
  that runs without cabal restarts too. Prudence's token is a mounted file the kubelet refreshes
  and she reads on each use, so she needs no restart; a wright's push key is copied at start, so
  the wright restarts for a new one. A token the setup helper stores through sero restarts
  nothing until External Secrets has put it in the Secret. A removed seat's
  meter Secret stays until you delete it, and if its Deployment still runs, its model calls fail
  once cabal restarts without it: delete that Deployment too.
- If the set is running and something would change, it refuses while tasks run (exit 75):
  `--drain` stops cabal taking new work and waits, `--force` goes ahead and the tasks fail.
- Files go in name order, network policies before the workloads they cover. A Job runs again only
  when something else changed, its own spec changed or it hasn't completed. A Job that fails
  fails the apply at once.
- With Claude Code seats, it ends by checking the login (below).

**cabal and the seats restart themselves when their config changes**. Each carries a
hash of what it reads at start: cabal's `identity.toml`; for a Fate seat, the set file and the
image the render Job runs; for an agent that takes dispatches, its folder and its store's config
file; and for `ergon serve`, `serve.toml` and the image. Apply waits for
the render Job before it puts the seats in. Under
`--drain` it drains cabal again after cabal restarts, and ends the drain only once the seats are
back. `--no-wait` still waits for the render Job, but not for the register Job or the restarted pods.

## Claude Code seats

A Fate or a wright with `engine = "claude-code"` runs Claude Code on the operator's Claude
subscription instead of a gateway key. The Fates have been tested this way in a bento's k3s: after
one sign-in per seat, a full round passed, with Prudence's runner pod on gVisor (before Temperance
and Constance had theirs). A wright has too: signed in the same way, it fixed a bug in a small
Python repo and pushed the branch.

- **One login per seat.** Each Claude Code seat has its own config directory, `claude/` in its
  own home, as `CLAUDE_CONFIG_DIR`. Seats don't share one: a seat reads untrusted pull requests and
  can run commands, so a shared, writable directory would let it read the others' credential or
  plant the `CLAUDE.md`, settings and hooks they load. A seat can
  still write its own directory, since Claude Code rewrites its login there, so a review that took
  over a seat could plant those files for its own later reviews. Two scrubs stop that: when the
  seat starts, its init step removes everything in the directory but the login
  (`.credentials.json`, `.claude.json`, its `.claude.json.backup*` copies and the `backups/`
  directory); and before each review, cabal's prepare step removes what Claude Code loads
  (`CLAUDE.md`, `settings.json`, `hooks/`, `plugins/`, `skills/` and the like) and leaves the
  session state. The second scrub needs a `prepare_command` in `[cabal.review]`, as every set
  `ergon init --bento` writes has; without one, a planted file lasts until the seat restarts. A
  seat can still read its own credential.
- **Each seat signs in once, in its pod.** At the end of `ergon apply`, ergon runs
  `claude auth status` in every Claude Code seat, and prints for each one that isn't signed in:
  `kubectl -n <namespace> exec -it deploy/<seat> -- claude auth login`. It prints a URL; open it,
  sign in, and paste the code back. The login lives in the seat's home on the volume, so later
  applies and restarts keep it. `apply --no-wait` returns before this check.
- **Network.** Constance and Temperance on Claude Code go through
  `egress-proxy-claude`, which allows only `api.anthropic.com` and `platform.claude.com`, so they
  can't reach GitHub. Prudence and the wrights on Claude Code go through `egress-proxy-github-claude`,
  which allows both lists, since they also use GitHub ([09 Egress](09-egress.md)). So
  does cabal when it meters a Claude Code seat, since the meter forwards that seat's calls.
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` turns off auto-update, telemetry and error reports.
- **Model.** A Claude Code model id, by default the seat's own (`claude-sonnet-5-6` for Constance
  and Temperance, `claude-opus-5-6` for Prudence). `[fates] models` can change it; a gateway route
  such as `openai/claude-sonnet-5.5` is refused, because Claude Code would reject it on every task.
- **Wrights too.** A wright with `engine = "claude-code"` gets its own config dir in its home, the
  start scrub (not the per-review one, which is for review seats), its own sign-in, its proxy and
  no gateway ([Wright seats](#wright-seats)).
- **Not yet:** a set's `[claude_code] config` files.

### Moving a set between a gateway and Claude Code

1. In the set file, for each Fate or wright: to go to Claude Code, add `engine = "claude-code"` and remove
   `model = "<source>/<id>"`. To go back, do the reverse, and keep a `[models.<source>]` table with
   its `key_file`.
2. Check `[fates] models`: a gateway takes a route (`openai/claude-sonnet-5.5`), Claude Code a
   model id (`claude-sonnet-5-6`). With no entry, Claude Code
   uses the seat's default, and a gateway seat is refused.
3. `ergon render`, then `ergon apply --drain`. The seats restart with the new engine.
4. Going to Claude Code the first time: sign each seat in when apply asks.

Nothing is deleted either way. The gateway key's Secret stays, unused, and each seat's Claude login
stays in its home, so a later return to Claude Code needs no new sign-in. Both directions were tested
on 2026-12-22.

## The security model

| Control | What it does |
|---|---|
| Deny-all egress | Each pod reaches only what its role needs; the internet only through Smokescreen, by hostname ([09 Egress](09-egress.md)) |
| Seat isolation | A Fate seat mounts only its own parts of the volume (the rendered Fates and review workspaces read-only, and its home, which holds its Claude login on Claude Code), never cabal's home or another seat's; a wright only its home. No two seats share a writable mount, unless two agents that take dispatches name the same `store` |
| Ingress | A seat accepts connections only from cabal |
| Pod Security | The set's namespace, and the runners namespace when `[fates] runner = "pod"`, enforce the `restricted` Pod Security Standard: non-root, no privilege escalation, all capabilities dropped, a seccomp profile |
| The Fates' runners | A fresh pod per Fate and review in `<namespace>-runners`, named `runner-<seat>`, so no pull request's code runs in a pod that holds a model key or the GitHub token. A set pinned to agents v0.1.4 or older is the exception: only Prudence uses her pod, and Constance's and Temperance's checks run in their own pods, though they get the same rights. The namespace allows no network at all. The pod runs under gVisor (`runtimeClassName: gvisor`), and the client checks it reports a gVisor kernel before the checkout goes in. An admission policy holds every pod there to the rendered template: its image, one container, no token, no env, read-only root, emptyDir only, and at most 2 hours |

The cluster needs a `gvisor` RuntimeClass for the runner pods. bento has it;
on a cluster without it the runner pod is refused at creation, and the Fates can run no commands.

## Wright seats

A wright seat (an `[[agent]]` with a `bundle`, no `fate` and no `dispatch.yaml`) renders with:

- `engine = "pi"` on a gateway key, or `engine = "claude-code"` on the operator's Claude login. The bundle needs the matching `engine.pi` or `engine.claude_code` table. Under
  Claude Code the render moves its working dir into the seat's home and keeps the bundle's model,
  and the seat signs in once like a Fate ([Claude Code seats](#claude-code-seats));
- `[deploy] wright_image`, the `-dev` image with toolchain packs (node, python, go, git-ssh) and pi;
- the bundle carried as a ConfigMap and copied into the seat's home on each start, so it must be
  flat text files under 900 KiB;
- `ssh_key = "<file>"`, a private key in the set's secrets dir (a deploy key, say): apply makes it
  a Secret, and the seat pushes with git over SSH to `ssh.github.com:443` through its proxy, with
  GitHub's host keys pinned. The seat copies the key at start, so `ergon apply` restarts it
  when the key is replaced.

Tested in a bento's k3s, with a pi wright and with a Claude Code wright: each cloned a small repo
over SSH, made a change with a test and pushed a branch.

## Agents that take dispatches

An agent with a `dispatch.yaml` in its folder, such as [Nemesis](16-nemesis.md), is started with a target and options
([reference](../reference.md#starting-an-agent-ergon-dispatch)). It renders as one pod with two containers:

```mermaid
flowchart LR
  C[cabal] -->|task| R
  subgraph pod
    R[runner: no model, GitHub token] -->|brief, on loopback| M[daedalus: the model part]
    M -->|reply| R
  end
  R --> P1[its own egress proxy] --> G[GitHub and the hosts in dispatch.yaml]
  M -->|on Claude Code| P2[egress-proxy-claude] --> A[Claude]
  M -->|on a gateway| GW[model gateway]
  M -->|with meter = true, instead of either| C
  R <--> S[(store)]
  M <--> S
  L[cabal's login container] -->|renews the runner's token| R
```

- **The two containers are kept apart.** Only the runner has the GitHub token, and only it has the token daedalus
  accepts. Only daedalus has the Claude login or gateway key. Neither can see the other's environment, processes or files,
  except the agent's store, which both write, and the workspaces, which daedalus can only read.
- **What daedalus can write, the runner may read with the token at hand.** Nemesis's tools write nothing but her findings database. If you give
  an agent of yours a shell or a tool that writes files, don't let its scripts run anything from the store, or run git in a
  clone kept there: git obeys the clone's own `.git/config`.
- **They share the pod's network rules.** Kubernetes sets those per pod. The runner is pointed at its own proxy, and daedalus at the Claude proxy, the
  model gateway or, with `[cabal] meter = true`, cabal's meter, but either could use the
  other's: daedalus the runner's, without a login, and the runner the Claude proxy or the model gateway, without a key. An agent whose tools can't
  reach the network, like Nemesis, has no way to.
- **The agent's folder travels in a ConfigMap**: text files, under 900 KiB in all, subfolders included. Names that start with `.` are left out,
  with a warning, and so is `__pycache__`; of a file's mode, only whether it can be run is kept. So does the
  config file its store names, read from `~/.ergon/<set>/` where you render; neither container can change it.
- **`image` on its `[[agent]]` table** gives the runner's container tools of its own. The model part always runs `[deploy] image`.
- **What it keeps is on the set's volume**, so it survives a restart.
- `ergon dispatch <agent> --rendered <set file> --target ...` starts it, through cabal's pod with `ERGON_KUBECTL`.

It runs on Claude Code or a gateway, not on pi. Tested on a throwaway k3s with real scans and a stand-in model: a
dispatch, a cancel, a refused second dispatch and a restart.

## The image

`ghcr.io/tenishai/ergon:<version>` carries ergon, cabal, daedalus, the built-in Fates, Claude Code,
kubectl (for the Fates' runner clients) and `runner-exec` at `/opt/ergon-fates/runner-exec`.
`<version>-dev` adds toolchain packs and pi for wright seats, and `<version>-scan` the four scanners Nemesis runs. The `image.yml` workflow publishes
`:vX.Y.Z` when a `v*` tag is pushed, and `:main` plus the short sha when run by hand on main; a run on
any other branch builds and scans but doesn't publish.
