# 09 Egress: what a rendered set can reach

A set that `ergon render` writes for Kubernetes starts with no network access out of any pod. Each
role then gets back only what it needs. The internet is reached only through a proxy,
[Smokescreen](https://github.com/stripe/smokescreen), and only for the hostnames that pod's
proxy allows.
This page covers how that works, who can reach what, how to change it and how to see what it
blocked. The code is `Render.egress`, `Render.proxy`, `Render.proxies`, `Render.proxy_of`,
`Render.allowed_domains` and `Render.proxy_clients` in `src/ergon/k8s.py`; it all lands in `05-egress.yaml`.

`ergon up` has none of this: every agent there is a process on the operator's machine with the
operator's network.

## The two layers

**NetworkPolicy** decides which pods a pod may open connections to, by pod label, namespace or IP
block. ergon writes:

- `deny-egress`: every pod in the namespace, no way out;
- `dns`: every pod may reach kube-dns on port 53;
- then one policy per role, opening only that role's paths (the table below).

Kubernetes NetworkPolicy matches addresses and ports, not hostnames, so it can't say "GitHub
only". That is the proxies' job.

**Smokescreen** is an HTTP CONNECT proxy that checks the hostname of each connection against an
allowlist (its ACL). A pod that may use it gets `HTTPS_PROXY`, `HTTP_PROXY` (both cases) set to
`http://<proxy>.<namespace>.svc.cluster.local:4750` (its proxy, below), and `NO_PROXY` set to in-cluster
names (`.svc`, `.cluster.local`, `localhost`, `127.0.0.1`) plus the set's model gateways'
addresses and hostnames, which are reached directly. A client asks its proxy to `CONNECT api.github.com:443`;
Smokescreen allows it if the host is on the list and otherwise answers `407`. TLS runs end to
end through the tunnel, so a proxy sees the hostname, never the content.

Each proxy's own NetworkPolicy accepts connections only from its own clients, and lets it out
only to public addresses on port 443 (every private range, link-local and loopback are excluded),
so it can't be used to reach internal services in the cluster or on your network.

## Who can reach what

| Pod | cabal | Seats | Model gateway | Proxy (internet) | Other |
|---|---|---|---|---|---|
| cabal | | its seats' ports | with `[cabal] meter = true`, each metered seat's | yes: GitHub for the review engine, and the two Claude hosts when it meters a Claude Code seat | |
| render Job | | | | yes: GitHub, when `[fates] agents` names a release tag to clone (the built-in Fates need none) | |
| register Job | its port | | | | |
| Constance, Temperance (gateway) | its port | | yes, unless metered | no | the API server, with `runner = "pod"` |
| Prudence (gateway) | its port | | yes, unless metered | yes: GitHub, to read the PR and post her review | the API server, with `runner = "pod"` |
| Constance, Temperance (Claude Code) | its port | | none | yes: only `api.anthropic.com`, `platform.claude.com` | the API server, with `runner = "pod"` |
| Prudence (Claude Code) | its port | | none | yes: GitHub, and the two Claude hosts | the API server, with `runner = "pod"` |
| A wright (pi) | its port | | yes, unless metered | yes: GitHub, plus `ssh.github.com` with a push key | |
| A wright (Claude Code) | its port | | none | yes: GitHub, plus `ssh.github.com` with a push key, and the two Claude hosts | |
| An agent that takes dispatches | its port | | its model part, on a gateway: yes, unless metered | yes: its runner is pointed at `[deploy] proxy_allow` and the hosts it names. On Claude Code its model part has a second proxy, with the two Claude hosts. The rules are per pod, so either part could use what the other is pointed at | |
| `ergon serve` | its port | | | yes: GitHub, for PR state | the API server, and the sign-in provider when it has one |
| A Fate's runner pod | nothing | | | nothing | its namespace denies all traffic |

A gateway written by IP or hostname is reached by IP: `ergon render` resolves the gateway's `api_base` host and writes one
`/32` rule per address with its port, and a gateway that moves to a new address needs a render and
apply. A gateway that is a Service in the cluster (`http://<service>.<namespace>.svc[.cluster.local]:<port>/...`)
is reached by a rule on its namespace and port instead, since a rule on a cluster IP never matches;
it must be in another namespace than the set's, with the gateway pod's own port written.

"Unless metered": with `[cabal] meter = true`, a seat on a gateway has no rule of its own to it.
Its calls go to cabal's meter, and cabal reaches the gateway, so a task's token budget can't be
bypassed. A Claude Code seat keeps its proxy to the Claude hosts, which its login needs, so it
could reach the Claude API around the meter.

## The allowlists

Smokescreen picks a rule by the client's TLS certificate, and our clients have none, so one proxy
gives every client the same list. ergon renders one proxy per list instead,
and one for each agent that takes dispatches, and only the ones a set's pods use. Each has its own ConfigMap (`acl.yaml`, one `default` rule in
`enforce` mode), Service, Deployment and NetworkPolicy, all named after it:

| Proxy | Clients | Hosts |
|---|---|---|
| `egress-proxy` | cabal (unless it meters a Claude Code seat), the render Job, `ergon serve`, Prudence on a gateway, the pi wrights | GitHub: `[deploy] proxy_allow`, plus `ssh.github.com` when a pi wright has `ssh_key` |
| `<agent>-egress-proxy` | the pod of an agent that takes dispatches; only its runner is pointed at it | `[deploy] proxy_allow`, plus the `hosts` its `dispatch.yaml` names. For Nemesis: semgrep's rules, the OSV database and `api.deps.dev`, which is sent the names of packages your lockfiles use |
| `egress-proxy-claude` | a Fate on Claude Code other than Prudence, and the pod of an agent that takes dispatches on Claude Code; only its model part is pointed at it | `api.anthropic.com` (the API) and `platform.claude.com` (Claude sign-in and token refresh) |
| `egress-proxy-github-claude` | Prudence on Claude Code, the Claude Code wrights, and cabal when it meters a Claude Code seat | both, plus `ssh.github.com` when a Claude Code wright has `ssh_key` |

`[deploy] proxy_allow` defaults to `github.com`, `api.github.com` and `codeload.github.com`. A
wright with `ssh_key` uses git over SSH on port 443, through its proxy with `nc -X connect`.

To allow another host, add it to `proxy_allow`, render and apply. Smokescreen reads its ACL only
when it starts, so each proxy Deployment carries a hash of the ConfigMap as an annotation, and a
changed list restarts it on apply. A proxy a set stops using is left running; delete it with
`kubectl -n <namespace> delete deploy,svc,cm,networkpolicy <proxy>`.

`proxy_image` pins Smokescreen, default `ghcr.io/stripe/smokescreen:v1.0.1`. That version reads
only v1 ACL files and refuses to start on a bad one, so a broken list stops traffic instead of
letting everything through.

## Seeing what it allowed and refused

Smokescreen logs one JSON line per decision:

```sh
kubectl -n <namespace> logs deploy/egress-proxy | grep CANONICAL-PROXY-DECISION   # or -claude, -github-claude; for a runner, deploy/<agent>-egress-proxy
```

Each line has `requested_host`, `allow` (true or false) and `decision_reason`. `"host matched
allowed domain in rule"` is an allow; `"default rule policy used"` is a host not on the list.

What we've seen refused so far, and why it is fine to leave refused:

- `http-intake.logs.us5.datadoghq.com`: Claude Code's telemetry. ergon sets
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, and Claude Code still tries it. Reviews are
  unaffected.
- `raw.githubusercontent.com`: Prudence's pod tried it once.

## Gotchas

- **Tool servers see only part of the environment.** daedalus starts MCP tool servers over stdio,
  and those get only `HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM` and `USER`, plus the `env` the
  bundle lists for that server. A tool server that needs the internet must list `HTTPS_PROXY` in
  its bundle's server `env`, or it connects directly and is refused. Prudence's bundle does this
  for her GitHub tools; without it she couldn't post reviews.
- **Prudence and the wrights on Claude Code reach both lists.** One `HTTPS_PROXY` serves both
  GitHub and Claude Code, so their proxy allows both. So does cabal's when it meters a Claude Code
  seat: it needs GitHub for reviews and the Claude API for the seat's calls.
- **The hostname is the only check.** A pod allowed `api.github.com` can make any GitHub API call
  its token permits. The token's own scope is what limits it.
- **DNS is open.** Every pod can query kube-dns, which forwards upstream, so a pod can still leak
  data in DNS lookups.
- **The API server needs its endpoint IP.** With `runner = "pod"`, each Fate's rule to the API
  server is an IP block from `[deploy] api_server`. On k3s that must be the endpoint address and
  port (the node's IP and 6443), not the `kubernetes` Service's cluster IP. In bento that is the
  container's Docker IP, which changes if the container is recreated.
- **SSH ignores `$HOME`.** OpenSSH finds its config from the passwd entry, so a wright's SSH
  settings (proxy, pinned GitHub host keys) reach ssh through git's `core.sshCommand` in the
  seat's `.gitconfig`.
