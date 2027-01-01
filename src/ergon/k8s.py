"""`ergon render`: a set as Kubernetes manifests, for standalone ergon (its own k3s on bento's
recipe), Fate seats, wright seats and agents that take dispatches.

The output names the Secrets it needs but never holds a secret value, so it's safe to print,
commit, or drop into k3s's auto-apply manifests folder. In bento, kobo supplies the seats, so
bento doesn't use this.

Layout, in the set's namespace (Pod Security Standard `restricted`), every pod but the proxies
running as uid 10001 on [deploy] image (a wright seat on [deploy] wright_image, and the runner of an
agent that takes dispatches on the agent's own `image` when it names one):
- one PVC, `<set>-data`, holding the set's state dir as `ergon up` lays it out. cabal and the
  render Job mount all of it at /data (ERGON_HOME); the register Job's container mounts only
  `<set>/cabal` (ergon issue 42); a Fate seat mounts only subPaths: `<set>/fates` read-only, its
  own home, and `<set>/workspaces` read-only (ergon issue 153); a wright seat's container mounts
  only its own home (each seat's init step mounts the volume to make the home,
  and a Claude Code seat's also scrubs its config dir, ergon issue 47);
- a ConfigMap with cabal's identity.toml, the set file without the wrights' [[agent]] tables
  or any [[schedule]] (the render Job loads it; a wright's bundle and a schedule's message file
  are host paths, and a schedule may name a wright), and with a [serve] table, serve.toml, the
  set file `ergon serve` loads (every agent, no schedules; see fates_only);
- per wright seat, a ConfigMap with its bundle as the pod runs it (Render.wright_bundle), which
  the seat copies into its home on each start, and its push key's Secret when it has one
  (mounted by subPath, since the seat copies it at start, so `ergon apply` restarts it for a new key);
- per agent that takes dispatches (one with a dispatch.yaml), a ConfigMap with its folder and its
  store's config file, and one pod with two containers, as `ergon up` runs it as two processes: the
  runner (runner.py), on the agent's port, and daedalus, on the pod's loopback. Only the runner's
  container has the GitHub token and the token daedalus accepts, which cabal's pod renews
  (k8s_login.py). Both mount the agent's store; daedalus reads the workspaces and can't write them.
  The runner uses the agent's own `image` when it names one;
- a render Job that runs `ergon fates --bind-all` onto the PVC;
- a register Job that registers each seat in cabal, skipping one already active at its address
  (k8s_register.py), with egress to cabal alone;
- cabal, and one Deployment and Service per seat in the profile. A seat's pod mounts only its
  own Secrets and accepts connections only from cabal (an ingress NetworkPolicy);
- egress (05-egress.yaml): denied for every pod but DNS, then opened per role. Seats reach
  cabal and their model gateway (with the meter, cabal reaches the gateway instead); Prudence
  also her proxy; a Fate with a runner pod also the API server; a wright and a Claude Code seat
  also their proxy; cabal the seats and its proxy (and, with the meter, the metered seats' gateways); the render Job
  its proxy. A proxy (Smokescreen) is the only way to the internet, one per allowlist and
  one per agent that takes dispatches (ergon issue 46): `egress-proxy` allows only [deploy] proxy_allow, plus ssh.github.com when a pi
  wright has a push key, for cabal (unless it meters a Claude Code seat), the render Job,
  serve, Prudence on a gateway and the pi wrights; `egress-proxy-claude` only CLAUDE_HOSTS, for
  a Claude Code Fate other than Prudence and the model part of a Claude Code agent that takes
  dispatches; `egress-proxy-github-claude` both, plus
  ssh.github.com when a Claude Code wright has a push key, for Prudence and the wrights on
  Claude Code, and for cabal when it meters a Claude Code seat (ergon issue 45). An agent that takes
  dispatches has a proxy of its own for its runner, `<agent>-egress-proxy`: proxy_allow and the
  hosts its dispatch.yaml names. Network rules apply to a whole pod, so either container could use
  the other's proxy (or the model gateway), though without the other's login. Each proxy, each wright, each agent that takes
  dispatches and `ergon serve` carry a hash of what they read at start (from a ConfigMap, and
  for serve the image too), so a change rolls them (Smokescreen reads its ACL only at start). DNS to kube-dns stays open to every pod, and kube-dns forwards upstream,
  so a pod can still leak data in DNS queries;
- with `[cabal] meter = true`: each Claude Code seat and each seat with a model reaches its model
  through cabal's meter, with its own key from `<set>-meter-<seat>` (made once by `ergon apply`);
  cabal's start adds each seat's key hash to its identity.toml, and cabal may reach those seats'
  gateways and, for Claude Code, the Claude API through `egress-proxy-github-claude`;
- with `[fates] runner = "pod"`: a ServiceAccount per Fate, the `<namespace>-runners` namespace
  (deny-all networking), RBAC that lets each Fate create pods there but get, delete and exec only
  its own, `runner-<seat>` (RBAC can't limit create by name), an admission policy holding every pod
  there to one of those three names and to pod.json's image, single container (no init or ephemeral containers) and
  security settings (uid and gid, no token, not privileged and no privilege escalation, seccomp,
  AppArmor, capabilities, read-only root, emptyDir only, no env, no host namespaces or ports,
  its deadline and limits as ceilings), and each Fate's client (k8s_runner.py). `admission_rules` is the
  full list; the command, labels and scheduling fields aren't held.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import posixpath
import re
import shlex
import socket
import tomllib
from urllib.parse import urlsplit
from pathlib import Path

from . import dispatch, githooks
from .childenv import PROXY as PROXY_VARS
from .config import BIND_ALL, DEFAULT_DISPATCH_TIMEOUT_S, LOOPBACK, Agent, ConfigError, Set, bundle_spec, is_archetype, is_wright, takes_dispatch
from .fates import DEFAULT_MODELS, EFFORT_VAR, RUNNER_POD_CLIENT, SEATS, Fates, bundle_dir
from .state import StateDir
from .suite import ANTHROPIC_API, ISSUER, _toml_value, agent_audience, identity_toml, judge_audience, toml_key, toml_tables

log = logging.getLogger(__name__)

PROFILES = ("fates", "wrights", "all")
_SECRET_PART = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
DATA = Path("/data")
UID = 10001
RUNNER_UID = 10002  # the image's runner user
# The cluster's gVisor RuntimeClass (bento has it from tenishai/bento PR 29); k8s_runner.py checks the pod got it.
RUNNER_RUNTIME_CLASS = "gvisor"
RUNNER_DIR = posixpath.dirname(RUNNER_POD_CLIENT)
RUNNER_EXEC = "/opt/ergon-fates/runner-exec"
SET_LABEL = "ergon.tenishai/set"
SEAT_LABEL = "ergon.tenishai/seat"
HEADER = "# Rendered by `ergon render` from {path} (profile {profile}). Don't edit; render again.\n"
#: The model key reaches a seat both ways: ERGON_MODEL_KEY for set-file bundles, and
#: OPENAI_API_KEY for the Fates' bundles, whose litellm routes read OpenAI's variables, and
#: for a pi wright, whose rendered models.json names it (Render.wright_bundle).
MODEL_KEY_VARS = ("ERGON_MODEL_KEY", "OPENAI_API_KEY")
PROXY = "egress-proxy"
#: Smokescreen picks an ACL by the client's TLS certificate, so one proxy can't give pods
#: different allowlists without a certificate per pod. Instead each allowlist gets its own proxy, and so does
#: each runner (ergon issue 46): GitHub for cabal, the render Job, serve, Prudence on a gateway and the pi
#: wrights; Claude for a Claude Code Fate other than Prudence and the model part of a Claude Code
#: agent that takes dispatches; both for Prudence and the wrights
#: on Claude Code, and for cabal when it meters a Claude Code seat (proxy_of).
#: Only a proxy with clients is rendered.
PROXY_CLAUDE = f"{PROXY}-claude"
PROXY_BOTH = f"{PROXY}-github-claude"
PROXY_PORT = 4750
#: `ergon serve` beside a rendered set with a [serve] table (the MCP design's step 4).
SERVE = "ergon-serve"
SERVE_PORT = 8090
PROXY_UID = 65532  # the Smokescreen image's nonroot user
PSA = {"pod-security.kubernetes.io/enforce": "restricted"}
# Where a proxy may never connect, on top of Smokescreen's own refusal of private
# addresses: the LAN, the cluster, link-local and loopback.
NOT_INTERNET = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                "169.254.0.0/16", "127.0.0.0/8")


def runner_pod(seat: str) -> str:
    """A Fate's runner pod. One each: `init` replaces the pod, so a shared one would end another
    seat's checks mid-review."""
    return f"runner-{seat}"


def runner_seats(s: Set, agents: list[Agent]) -> list[str]:
    """The Fates among `agents` that run a pull request's code in a runner pod."""
    if not (s.fates and s.fates.runner_pod):
        return []
    return [seat for seat in SEATS if any(a.fate == seat for a in agents)]


def seats(s: Set, profile: str) -> list[Agent]:
    """The agents a profile runs: a Fate is an agent with `fate =` (or `archetype =` naming a
    Fate); `wrights` is every other agent, those that take dispatches included."""
    if profile not in PROFILES:
        raise ConfigError(f"profile must be one of {', '.join(PROFILES)}, got {profile!r}")
    return [a for a in s.agents if profile == "all" or (profile == "fates") == bool(a.fate)]


def secret_names(s: Set, chosen: list[Agent]) -> dict[str, str]:
    """Secret name -> what it holds, for the seats rendered. `ergon apply` creates them."""
    out = {f"{s.name}-cabal": "master-key: cabal's Fernet master key"}
    if s.github_token_secret or (s.fates and s.fates.post):
        out[f"{s.name}-github"] = ("token: the GitHub token (cabal's review watch, Prudence's posts, the render Job's clone, "
                                  "the runner of an agent whose scripts ask for GH_TOKEN)")
    for a in chosen:
        src = s.models.get(a.model_source or "")
        if src and src.key_file:
            out[f"{s.name}-model-{src.name}"] = f"key: [models.{src.name}]'s key"
        if a.ssh_key and not a.fate:
            out[ssh_secret(s, a)] = f"key: {a.name}'s git push key (secrets/{a.ssh_key})"
    if s.serve.declared and s.serve.token_secret:
        out[serve_secret(s)] = f"token: ergon serve's bearer token (secrets/{s.serve.token_secret})"
    if s.serve.declared and s.serve.oidc_issuer:
        out[serve_oidc_secret(s)] = f"client-secret: ergon serve's sign-in client secret (secrets/{s.serve.oidc_secret})"
        out[serve_session_secret(s)] = "key: signs the Work page's cookies (made once, never replaced)"
    for a in chosen:
        if metered(s, a):
            out[meter_secret(s, a)] = f"key: {a.name}'s key to cabal's token meter (made once, never replaced)"
    return out


def serve_secret(s: Set) -> str:
    return f"{s.name}-serve"


def serve_oidc_secret(s: Set) -> str:
    return f"{s.name}-serve-oidc"


def serve_session_secret(s: Set) -> str:
    return f"{s.name}-serve-session"


#: http://<service>.<namespace>.svc[.cluster.local]:<port>[/path]: the provider as a Service. http
#: only (the image trusts only public CAs, not a box's private certificate), and the port written
#: out: the network rule matches the provider pod's port, so it must be that, not a Service port
#: that maps to another.
_SVC_URL = re.compile(r"http://[a-z0-9]([-a-z0-9]*[a-z0-9])?\.(?P<ns>[a-z0-9]([-a-z0-9]*[a-z0-9])?)\.svc"
                      r"(\.cluster\.local)?:(?P<port>\d{1,5})(/[^\s?#@]*)?")


def provider_service(url: str) -> tuple[str, int] | None:
    """(namespace, port) of a provider URL that names a Service in the cluster, else None."""
    m = _SVC_URL.fullmatch(url)
    if not m or not 1 <= int(m["port"]) <= 65535:
        return None
    return m["ns"], int(m["port"])


def meter_secret(s: Set, a: Agent) -> str:
    return f"{s.name}-meter-{a.name}"


def metered(s: Set, a: Agent) -> bool:
    """Whether a seat's model calls go through cabal's meter, as under `ergon up`
    (Suite.metered): a Claude Code seat, or one with a model."""
    return s.meter and (a.engine == "claude-code" or a.model is not None)


#: <service>.<namespace>.svc[.cluster.local]: a Service in the cluster, by name.
_SVC_HOST = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?\.(?P<ns>[a-z0-9]([-a-z0-9]*[a-z0-9])?)\.svc(\.cluster\.local)?")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _peer(kind: str, peer: str) -> dict:
    """A network rule's peer: an address block, or every pod in a namespace."""
    if kind == "ns":
        return {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": peer}}}
    return {"ipBlock": {"cidr": peer}}


#: A metered seat's key, from its Secret; the seat's base URL names it as $(ERGON_METER_KEY), which
#: Kubernetes fills from this variable, so it must come first in the seat's env.
METER_KEY_VAR = "ERGON_METER_KEY"
#: Where a pi wright's models.json holds the meter key until its seat fills it in at start.
METER_KEY_MARK = "@ERGON_METER_KEY@"


def ssh_secret(s: Set, a: Agent) -> str:
    return f"{s.name}-ssh-{a.name}"


def _check(s: Set, chosen: list[Agent]) -> None:
    if s.deploy is None:
        raise ConfigError(f"{s.path}: `ergon render` needs a [deploy] table (at least image = \"...\")")
    if not chosen:
        raise ConfigError(f"{s.path}: the profile picks no agents")
    if s.fates is None or not s.fate_seats():
        # The render Job runs `ergon fates`, which refuses a set with no Fate, so a wrights-only
        # set would apply a Job that always fails.
        raise ConfigError(f"{s.path}: `ergon render` needs a [fates] table and at least one agent with "
                          "`fate =`; it doesn't render a set of wrights alone yet")
    for a in chosen:
        if a.engine == "claude-code" and s.claude_config:
            raise ConfigError("[claude_code] config: `ergon render` doesn't carry the set's Claude Code "
                              "config files yet")
        if a.tiers:
            raise ConfigError(f"[[agent]] {a.name}: tiers files are host paths; `ergon render` doesn't carry them")
        if takes_dispatch(a):
            if a.engine == "pi":
                raise ConfigError(f"[[agent]] {a.name}: an agent that takes dispatches can't run on pi in a "
                                  "rendered set yet")
            if a.name in POD_NAMES:
                raise ConfigError(f"[[agent]] {a.name}: a container of the agent's own pod has that name; pick another")
            bundle_files(a)
            if hidden := hidden_files(a):
                log.warning("[[agent]] %s: its folder is rendered without its hidden files: %s", a.name, ", ".join(hidden))
            store_config(s, a)
        elif not a.fate:
            if a.engine not in WRIGHT_ENGINES:
                raise ConfigError(f"[[agent]] {a.name}: a rendered wright seat runs on engine = \"pi\" or "
                                  "\"claude-code\"")
            if not s.deploy.wright_image:
                raise ConfigError(f"[[agent]] {a.name}: a wright seat needs [deploy] wright_image (the -dev "
                                  "image, with pi and the toolchains)")
            wright_files(a)  # refuses a bundle that can't travel in a ConfigMap
        if a.engine == "claude-code":
            if a.fate and "/" in s.fates.model(a.fate):
                # A gateway route (openai/claude-...) reaches Claude Code as-is and fails every task.
                raise ConfigError(f"[fates] models: {a.fate} runs on claude-code, so its model is a Claude "
                                  f"Code model id (such as {DEFAULT_MODELS[a.fate]}), not "
                                  f"\"{s.fates.model(a.fate)}\"")
            continue  # the set's Claude login, not a gateway (Render.seat)
        src = s.models.get(a.model_source or "")
        if src is None:
            raise ConfigError(f"[[agent]] {a.name}: a rendered seat needs model = \"<source>/<id>\" naming a "
                              "[models.<source>] with api_base and key_file (the gateway and its key)")
        if not src.api_base or not src.key_file:
            raise ConfigError(f"[models.{src.name}]: a rendered seat needs api_base (the gateway's URL) and "
                              "key_file (its key, which `ergon apply` puts in a Secret)")
        if not _SECRET_PART.match(src.name):
            raise ConfigError(f"[models.{src.name}]: a rendered set's model source names must be lowercase "
                              "letters, digits and '-' (they name a Secret)")
    if s.serve.declared and not s.serve.token_secret and not s.serve.oidc_issuer:
        # Off loopback, `ergon serve` needs a token or a sign-in, or the pod would crash-loop.
        raise ConfigError("[serve]: a rendered set runs ergon serve off loopback, so it needs token_secret "
                          "(a file in the set's secrets dir holding its bearer token) or a sign-in (oidc_issuer)")
    if s.serve.oidc_issuer:
        # The pod's only way out is egress-proxy, which refuses private addresses, and a box's issuer
        # is usually one; so the pod reaches the provider as a Service, through its own egress rule.
        provider = provider_service(s.serve.oidc_internal_url or "")
        if provider is None:
            raise ConfigError("[serve] oidc_issuer: a rendered ergon serve reaches the provider inside the cluster, "
                              "so give oidc_internal_url as http://<service>.<namespace>.svc[.cluster.local]:<port>/..., "
                              "with the provider pod's own port")
        if provider[0] == (s.deploy.namespace if s.deploy else s.name):
            # The rule opens the whole namespace on that port, which here would be every seat.
            raise ConfigError("[serve] oidc_internal_url names the set's own namespace; the provider must run "
                              "in another one")
    if s.schedules:
        log.warning("[[schedule]]: `ergon render` doesn't book schedules; start that work yourself "
                    "(`ergon dispatch --rendered <set file>` for an agent that takes dispatches)")


#: A ConfigMap holds at most 1 MiB; leave room for its keys and metadata.
BUNDLE_MAX_BYTES = 900 * 1024
#: Where a wright's bundle is mounted, read-only, before the seat copies it into its home.
BUNDLE_MOUNT = "/bundle"
#: git over SSH reaches GitHub on port 443 at this host, through the wright's proxy (HTTP CONNECT).
GITHUB_SSH_HOST = "ssh.github.com"
#: What a Claude Code seat signed in with a Claude subscription reaches: the API, and the host
#: that exchanges and refreshes its OAuth token (code.claude.com/docs/en/network-config, read
#: 2026-12-22). The sign-in pages (claude.ai, claude.com) open in the operator's browser, not
#: the pod.
CLAUDE_HOSTS = ("api.anthropic.com", "platform.claude.com")
#: Turns off Claude Code's non-essential traffic: auto-update, error reports and release-note
#: fetches. It doesn't stop every telemetry call: Claude Code still tries a Datadog host, which
#: its proxy denies, so a Claude Code seat's proxy allows CLAUDE_HOSTS and nothing else Claude
#: Code calls (Prudence's also allows the GitHub list).
CLAUDE_QUIET = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"


#: The engines a rendered wright runs on, and the agent.yaml engine table each reads. A Claude
#: Code wright works on the operator's Claude login, as a Claude Code Fate does (ergon issue 45).
WRIGHT_ENGINES = {"pi": "pi", "claude-code": "claude_code"}


def claude_dir(state: StateDir, seat: str) -> Path:
    """A rendered Claude Code seat's own config dir: in its home, never shared (ergon issue 179)."""
    return state.home(seat) / "claude"


# A Fate reads untrusted pull requests, and its checks can write files as the seat itself when no
# runner is set, or when the agents release is too old for one (python3, sed and find). Its config
# dir must stay writable, because Claude Code rewrites its login there. daedalus loads the user settings from that dir
# (setting_sources=["user"]), so a review that took over a seat could plant instructions,
# settings or hooks for its later reviews. A rendered seat carries none of its own (a set's
# [claude_code] config isn't rendered), so anything Claude Code would load there was put there
# by something else, and is removed (ergon issue 47):
#
# - when the seat starts, everything but the login and Claude Code's account record goes;
# - before each review, in a set whose [cabal.review] has a prepare_command, cabal's prepare step
#   removes the files Claude Code loads, leaving the session state alone, since the seat may
#   still be working on another review. A set with none gets only the start scrub.
CLAUDE_KEEP = (".credentials.json", ".claude.json", ".claude.json.backup*", "backups")
CLAUDE_LOADED = ("CLAUDE.md", "CLAUDE.local.md", "settings.json", "settings.local.json", "hooks",
                 "commands", "agents", "skills", "output-styles", "plugins", "rules")
_SCRUB_START = ('d=$1; shift; mkdir -p "$@" && if [ -d "$d" ] && [ ! -L "$d" ]; then '
                'find "$d" -mindepth 1 -maxdepth 1 '
                + " ".join(f"! -name '{n}'" for n in CLAUDE_KEEP)
                + ' -exec rm -rf -- {} +; fi')
_SCRUB_REVIEW = ('d=$1; shift; if [ -d "$d" ] && [ ! -L "$d" ]; then (cd "$d" && rm -rf -- '
                 + " ".join(CLAUDE_LOADED) + '); fi; exec "$@"')
#: GitHub's SSH host keys, from `gh api meta` (.ssh_keys) on 2026-12-22, pinned so a wright
#: never trusts a key on first use. A rotation makes pushes fail with a host key mismatch.
GITHUB_HOST_KEYS = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=",
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=",
)


#: The files `ergon render` adds to a wright's bundle; a bundle of its own can't use the names.
RENDERED = ("models.json", "ssh_config", "known_hosts", "gitconfig", "git-hook")


def wright_files(a: Agent) -> dict[str, str]:
    """A wright's bundle as ConfigMap data: every file in its directory, flat, as text.

    A Fate's bundle comes from the pinned agents release and the render Job; a wright's lives
    on the host that renders, so it travels in the render. The seat copies it into its home
    and rewrites what only the pod knows (see Render.wright_bundle)."""
    where = f"[[agent]] {a.name}: bundle {a.bundle}"
    if not (a.bundle / "agent.yaml").is_file():
        raise ConfigError(f"{where} has no agent.yaml")
    out, size = {}, 0
    for f in sorted(a.bundle.iterdir()):
        if f.name.startswith("."):
            continue
        if not f.is_file():
            raise ConfigError(f"{where}: {f.name} is a directory; a rendered wright's bundle is flat files")
        if not re.fullmatch(r"[-._a-zA-Z0-9]+", f.name) or f.name in RENDERED:
            raise ConfigError(f"{where}: {f.name}: a rendered wright's file names are letters, digits, '-', "
                              "'_' and '.', and " + ", ".join(RENDERED) + " are the render's own")
        try:
            out[f.name] = f.read_text()
        except UnicodeDecodeError:
            raise ConfigError(f"{where}: {f.name} isn't text; a rendered wright's bundle is text files") from None
        size += len(out[f.name].encode())
    if size > BUNDLE_MAX_BYTES:
        raise ConfigError(f"{where} is {size} bytes; a ConfigMap carries at most {BUNDLE_MAX_BYTES}")
    table = WRIGHT_ENGINES.get(a.engine)
    if table and not isinstance((bundle_spec(a.bundle, where).get("engine") or {}).get(table), dict):
        raise ConfigError(f"{where}: engine = \"{a.engine}\" needs an engine.{table} table in agent.yaml")
    return out


#: The other containers in the pod of an agent that takes dispatches; its own is named after it.
POD_NAMES = ("runner", "dirs")
#: The key of an agent's store config in the ConfigMap that carries its folder.
STORE_CONFIG = "store-config"


def bundle_files(a: Agent) -> tuple[dict[str, str], list[dict]]:
    """The folder of an agent that takes dispatches, as ConfigMap data, and the items that put each
    file back at its path, runnable if it was. Nothing in a file is rewritten. Hidden files and
    __pycache__ are left out; hidden_files names the first, for a warning."""
    where = f"[[agent]] {a.name}: bundle {a.bundle}"
    data: dict[str, str] = {}
    items: list[dict] = []
    for f in sorted(Path(a.bundle).rglob("*")):
        path = f.relative_to(a.bundle)
        if f.is_dir() or any(p.startswith(".") or p == "__pycache__" for p in path.parts):
            continue
        key = "__".join(path.parts)
        if not re.fullmatch(r"[-._a-zA-Z0-9]+", key) or key in data or key == STORE_CONFIG:
            raise ConfigError(f"{where}: {path}: a rendered agent's file names are letters, digits, '-', '_' and '.', "
                              "and no two may read the same with '/' as '__'")
        try:
            data[key] = f.read_text()
        except UnicodeDecodeError:
            raise ConfigError(f"{where}: {path} isn't text; a rendered agent's folder is text files") from None
        items.append({"key": key, "path": path.as_posix(), "mode": 0o555 if f.stat().st_mode & 0o100 else 0o444})
    if (size := sum(len(v.encode()) for v in data.values())) > BUNDLE_MAX_BYTES:
        raise ConfigError(f"{where} is {size} bytes; a ConfigMap carries at most {BUNDLE_MAX_BYTES}")
    return data, items


def hidden_files(a: Agent) -> list[str]:
    """What bundle_files leaves out of an agent's folder that a script may have wanted: a file or folder
    whose name starts with '.', without what is under it."""
    paths = (f.relative_to(a.bundle) for f in sorted(Path(a.bundle).rglob(".*")))
    return [p.as_posix() for p in paths if not any(x.startswith(".") for x in p.parts[:-1])]


def store_config(s: Set, a: Agent) -> str | None:
    """The config file in an agent's store, read where `ergon up` on this host would read it."""
    store = dispatch.load(Path(a.bundle), a.name).store
    if store is None or not store.config:
        return None
    path = StateDir(s.name).store(store.name) / store.config
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"[[agent]] {a.name}: its config {path} can't be read ({type(e).__name__}); "
                          "write it there, and `ergon render` carries it into the set") from None
    if len(text.encode()) > BUNDLE_MAX_BYTES:
        raise ConfigError(f"[[agent]] {a.name}: {path} is too big for a ConfigMap ({BUNDLE_MAX_BYTES} bytes)")
    return text


#: Where daedalus listens in the pod of an agent that takes dispatches; only the runner calls it.
JUDGE_PORTS = (9099, 9098)  # the second for an agent whose own port is the first
#: What the runner can be given of the variables an agent's scripts name, besides ERGON_SET and ERGON_HOME.
GITHUB_VAR = "GH_TOKEN"
IMAGE_PYTHON = "/opt/ergon/bin/python"


def runner_proxy(agent: str) -> str:
    return f"{agent}-{PROXY}"


#: A pod template annotation holding a hash of the ConfigMap the pod reads at start, so a
#: changed ConfigMap rolls the pod (a running Smokescreen never rereads its ACL).
CONFIG_HASH = "ergon.tenishai/config-hash"


def config_hash(data: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def fates_only(text: str, serve: bool = False, archetypes: dict[str, str] | None = None) -> str:
    """The set file as the render Job reads it: without the wrights' [[agent]] tables, without
    [[schedule]] tables, and without [serve] work_targets (it names wrights this copy drops).
    With `serve`, as `ergon serve` reads it: every agent kept,
    since its work_targets, list_workers and task checks name the wrights, and a wright given
    by a host `bundle` path written as `archetype = "wright"`, or as the one `archetypes` gives
    for its name (`primus` for the primus or an agent that takes dispatches, `nemesis` for
    Nemesis), its bundle not being in the pod. serve reads an agent's name, group, engine and model, and whether it is a wright
    (`is_wright`), so that answer stays what it is on the host. Push-key file names (`ssh_key`),
    `tiers`, `image` and model key paths (`key_file`) are left out: serve reads none of them.

    The Job runs `ergon fates`, which loads the whole set, and a wright's bundle is a path on
    the host that renders, not in the pod. A schedule may name a wright (and its message_file
    is a host path too), and `ergon render` books no schedules. The file is parsed and written
    out again, so every way TOML allows of writing a table is handled the same; apart from what
    is named here, the copy keeps every value and drops only the comments and layout."""
    raw = tomllib.loads(text)
    raw.pop("schedule", None)
    if "agent" in raw and serve:
        raw["agent"] = [{**{k: v for k, v in a.items() if k not in ("bundle", "ssh_key", "tiers", "image")},
                         **({"archetype": (archetypes or {}).get(a.get("name"), "wright")}
                            if "bundle" in a else {})} for a in raw["agent"]]
        for src in (raw.get("models") or {}).values():
            if isinstance(src, dict):
                src.pop("key_file", None)
    elif "agent" in raw:
        raw["agent"] = [a for a in raw["agent"] if "fate" in a or a.get("archetype") in SEATS]
    if not serve and isinstance(raw.get("serve"), dict):
        raw["serve"].pop("work_targets", None)  # it names wrights, which this copy drops
    where = "ergon serve's set file" if serve else "the render Job's set file"
    out = "".join(f"{toml_key(k)} = {_toml_value(v, where)}\n" for k, v in raw.items()
                  if not isinstance(v, dict) and k != "agent")
    for k, v in raw.items():
        if isinstance(v, dict):
            out += toml_tables(toml_key(k), v, where)
    for a in raw.get("agent", []):
        out += "\n[[agent]]\n" + "".join(f"{toml_key(k)} = {_toml_value(v, where)}\n"
                                          for k, v in a.items() if not isinstance(v, dict))
        for k, v in a.items():
            if isinstance(v, dict):
                out += toml_tables(f"agent.{toml_key(k)}", v, where)
    return out


def _meta(name: str, ns: str | None = None, **labels: str) -> dict:
    meta: dict = {"name": name}
    if ns:
        meta["namespace"] = ns
    if labels:
        meta["labels"] = dict(labels)
    return meta


def _secret_env(var: str, secret: str, key: str) -> dict:
    return {"name": var, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def _pod_security() -> dict:
    return {"runAsUser": UID, "runAsGroup": UID, "fsGroup": UID, "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"}}


def _container_security() -> dict:
    return {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}


class Render:
    def __init__(self, s: Set, profile: str):
        self.s, self.profile = s, profile
        self.chosen = seats(s, profile)
        _check(s, self.chosen)
        assert s.deploy is not None  # _check refused a set without one
        self.deploy = s.deploy
        self.ns = s.deploy.namespace
        self.image = s.deploy.image
        self.state = StateDir(s.name, DATA)
        self.pvc = f"{s.name}-data"
        self.config = f"{s.name}-config"
        self.cabal_url = f"http://cabal.{self.ns}.svc.cluster.local:{s.cabal_port}"
        self.runner_seats = runner_seats(s, self.chosen)
        self.dispatched = [a for a in self.chosen if takes_dispatch(a)]
        self.github = f"{s.name}-github" if s.github_token_secret or (s.fates and s.fates.post) else None
        self.job = f"{s.name}-render"
        self.register = f"{s.name}-register"
        self.gateways = self._gateways()
        self.serve = s.serve.declared
        if self.serve and not self.deploy.api_server:
            raise ConfigError("[serve]: ergon serve reads the set's pods through the API server, so a rendered "
                              "set with [serve] needs [deploy] api_server; `ergon render` and `ergon apply` read "
                              "it from the cluster when it's unset")
        if self.runner_seats and not self.deploy.api_server:
            raise ConfigError('[fates] runner = "pod" needs [deploy] api_server ("<ip>:<port>", the API '
                              "server as pods reach it), or the Fates can't make their runner pods under "
                              "deny-by-default egress; `ergon render` and `ergon apply` read it from the "
                              "cluster when it's unset, and `kubectl get endpointslices -l "
                              "kubernetes.io/service-name=kubernetes` shows it")

    # --- the files ---------------------------------------------------------------------
    def files(self) -> dict[str, list[dict]]:
        out = {"00-namespace.yaml": self.namespace(), "05-egress.yaml": self.egress(),
               "10-cabal.yaml": self.cabal(),
               "15-render-job.yaml": [self.render_job()]}
        for a in self.chosen:
            out[f"20-seat-{a.name}.yaml"] = (self.seat(a) if a.fate else self.dispatched_seat(a) if takes_dispatch(a)
                                             else self.wright_seat(a))
        out["25-register-job.yaml"] = [self.register_job()]
        if self.runner_seats:
            out["30-runner.yaml"] = self.runner()
        if self.serve:
            out["40-serve.yaml"] = self.serve_docs()
        return out

    def namespace(self) -> list[dict]:
        return [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": _meta(self.ns, **{SET_LABEL: self.s.name}, **PSA)},
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": _meta(self.pvc, self.ns),
             "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "local-path",
                      "resources": {"requests": {"storage": self.deploy.storage}}}},
        ]

    def identity(self) -> str:
        review = self.s.cabal_review
        if review and review.get("prepare_command") and "cleanup_command" not in review:
            log.warning("[cabal.review] has prepare_command but no cleanup_command; in a rendered set "
                        "ergon can't derive one, so cabal keeps every review's workspace")
        groups: dict[str, list[str]] = {}
        for a in self.chosen:
            if a.group:
                groups.setdefault(a.group, []).append(a.name)
        review = dict(review) if review is not None else None
        if review and review.get("prepare_command") and any(a.engine == "claude-code" for a in self.chosen):
            # cabal fills {seat} inside an argument, and its pod mounts the whole volume.
            seat_dir = str(claude_dir(self.state, "{seat}"))
            review["prepare_command"] = ["sh", "-c", _SCRUB_REVIEW, "scrub", seat_dir,
                                         *review["prepare_command"]]
        return identity_toml(self.s, BIND_ALL, f"# Rendered by `ergon render` for set {self.s.name}.\n",
                             review, groups, self.meter_table() if self.s.meter else None)

    # --- the token meter (tenishai/cabal issue 394) ------------------------------------------
    def metered_seats(self) -> list[Agent]:
        return [a for a in self.chosen if metered(self.s, a)]

    def meter_table(self) -> dict:
        """cabal's [meter] without its agents: their keys exist only in the cluster (`ergon apply`
        makes them), so cabal's start appends each agent's table with its key's SHA-256."""
        table: dict = {"enabled": True}
        if self.s.meter_task_budget is not None:
            table["task_budget"] = self.s.meter_task_budget
        if self.s.meter_root_budget is not None:
            table["root_budget"] = self.s.meter_root_budget
        return table

    def meter_upstream(self, a: Agent) -> str:
        return ANTHROPIC_API if a.engine == "claude-code" else self.s.models[a.model_source or ""].api_base or ""

    def meter_base(self) -> str:
        return f"{self.cabal_url}/meter/$({METER_KEY_VAR})"

    def meter_steps(self, identity: str) -> list[str]:
        """Shell steps for cabal's start: one [meter.agents] table per metered seat, from its key
        (CABAL_METER_KEY_<n>), which is hashed here and never written down."""
        steps = []
        for n, a in enumerate(self.metered_seats()):
            head = f"[meter.agents.{toml_key(a.name)}]"
            up = f"upstream = {_toml_value(self.meter_upstream(a), 'a meter upstream')}"
            steps.append(f"printf '%s\\n%s\\nkey_sha256 = \"%s\"\\n' {shlex.quote(head)} {shlex.quote(up)} "
                         f"\"$(printf %s \"$CABAL_METER_KEY_{n}\" | sha256sum | cut -c1-64)\" >> {identity}")
        return steps

    def cabal(self) -> list[dict]:
        s, home = self.s, str(self.state.cabal_home)
        env = [{"name": "CABAL_HOME", "value": home},
               {"name": "CABAL_BOOTSTRAP_CODE", "value": "file"},
               {"name": "CABAL_DISPATCH_TIMEOUT_S", "value": f"{s.dispatch_timeout_s or DEFAULT_DISPATCH_TIMEOUT_S:g}"},
               _secret_env("CABAL_MASTER_KEY", f"{s.name}-cabal", "master-key")]
        if s.github_token_secret and self.github:
            var = (s.cabal_review or {}).get("github_token_env", "CABAL_GITHUB_TOKEN")
            env.append(_secret_env(var, self.github, "token"))
        env += self.proxy_env("cabal")
        for n, a in enumerate(self.metered_seats()):
            env.append(_secret_env(f"CABAL_METER_KEY_{n}", meter_secret(s, a), "key"))
        steps = [f"mkdir -p {home}", f"cp /config/identity.toml {home}/identity.toml", f"rm -f {home}/bootstrap_code",
                 *self.meter_steps(f"{home}/identity.toml"),
                 f"exec cbl daemon up --host {BIND_ALL} --port {s.cabal_port} --config {home}/identity.toml"]
        cmd = " && ".join(steps)
        labels = {"app": "cabal", SET_LABEL: s.name}
        return [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _meta(self.config, self.ns),
             "data": self.config_data()},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta("cabal", self.ns),
             "spec": {"selector": {"app": "cabal"}, "ports": [{"name": "http", "port": s.cabal_port}]}},
            self.deployment("cabal", labels, {
                "name": "cabal", "image": self.image, "command": ["/bin/sh", "-c", cmd], "env": env,
                "ports": [{"containerPort": s.cabal_port}],
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": s.cabal_port}, "periodSeconds": 5},
                "volumeMounts": [{"name": "data", "mountPath": str(DATA)},
                                 {"name": "config", "mountPath": "/config", "readOnly": True}],
            }, [{"name": "config", "configMap": {"name": self.config}}],
               # cabal copies identity.toml at start, so a changed one must roll it (ergon issue 177).
               # Only that file: set.toml is the render Job's, and a restart ends any drain.
               # Its login container is named second, so `kubectl exec deploy/cabal` says which it takes.
               annotations={CONFIG_HASH: config_hash({"identity.toml": self.identity()}),
                            "kubectl.kubernetes.io/default-container": "cabal"},
               beside=[self.login_container()]),
        ]

    def login_container(self) -> dict:
        """Keeps the operator login alive (k8s_login.py, ergon issue 112). It runs in cabal's pod:
        that pod already holds the login, and nothing new has to reach cabal. It gets none of
        cabal's Secrets. It also makes the token each runner holds for its daedalus."""
        judges = [{"agent": a.name, "audience": judge_audience(self.s.name, a.name),
                   "file": str(self.state.judge(a.name) / "token")} for a in self.dispatched]
        return {"name": "login", "image": self.image, "command": ["python", "-m", "ergon.k8s_login"],
                "env": [{"name": "CABAL_HOME", "value": str(self.state.cabal_home)},
                        {"name": "CABAL_URL", "value": f"http://127.0.0.1:{self.s.cabal_port}"},
                        *([{"name": "ERGON_JUDGES", "value": json.dumps(judges)}] if judges else [])],
                "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}

    def config_data(self) -> dict[str, str]:
        """The set's ConfigMap: cabal's identity.toml, the set file the render Job reads, and with
        a [serve] table, serve.toml, the set file `ergon serve` reads."""
        data = {"identity.toml": self.identity(), "set.toml": fates_only(self.s.path.read_text())}
        if self.s.serve.declared:
            # serve only asks whether an agent is a wright. One that takes dispatches isn't, and its
            # folder isn't in serve's pod, so the copy calls it a primus, which isn't one either.
            archetypes = {a.name: "primus" for a in self.s.agents if takes_dispatch(a)}
            archetypes |= {a.name: n for a in self.s.agents for n in ("primus", "nemesis") if is_archetype(a, n)}
            data["serve.toml"] = fates_only(self.s.path.read_text(), serve=True, archetypes=archetypes)
        return data

    def fates_hash(self) -> str:
        """What the render Job's output for the Fate seats depends on: the set file it reads and
        the image whose `ergon fates` (and built-in Fates) it runs. A Fate seat reads that output
        only at start, so a change must roll it (ergon issue 177)."""
        return config_hash({"set.toml": self.config_data()["set.toml"], "image": self.image})

    def render_job(self) -> dict:
        env = [{"name": "ERGON_HOME", "value": str(DATA)}, *self.proxy_env(self.job)]
        if self.github:
            # The agents repo is private: git asks gh for credentials, gh reads GH_TOKEN.
            env += [_secret_env("GH_TOKEN", self.github, "token"),
                    *({"name": k, "value": v} for k, v in dispatch.GIT_ASKS_GH.items())]
        cmd = (f"mkdir -p {self.state.root / 'workspaces'} && "
               "exec ergon fates /config/set.toml --bind-all")
        return {
            "apiVersion": "batch/v1", "kind": "Job", "metadata": _meta(self.job, self.ns),
            "spec": {"backoffLimit": 0, "template": {"metadata": {"labels": {"app": self.job, SET_LABEL: self.s.name}},
                                                      "spec": {
                "restartPolicy": "Never", "automountServiceAccountToken": False,
                "securityContext": _pod_security(),
                "containers": [{"name": "render", "image": self.image, "command": ["/bin/sh", "-ec", cmd],
                                "env": env, "securityContext": _container_security(),
                                "volumeMounts": [{"name": "data", "mountPath": str(DATA)},
                                                 {"name": "config", "mountPath": "/config", "readOnly": True}]}],
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": self.pvc}},
                            {"name": "config", "configMap": {"name": self.config}}],
            }}},
        }

    def register_job(self) -> dict:
        """Registers each seat in cabal (`cbl persona graduate`), skipping one already active
        at its endpoint (k8s_register.py). Its container mounts only cabal's home, where the
        operator login lives (ergon issue 42), and reaches only cabal."""
        seats = [{"name": a.name, "endpoint": f"http://{a.name}.{self.ns}.svc.cluster.local:{a.port}",
                  "audience": agent_audience(self.s.name, a.name)} for a in self.chosen]
        home = self.state.cabal_home
        env = [{"name": "CABAL_HOME", "value": str(home)},
               {"name": "CABAL_URL", "value": self.cabal_url}]
        # This Job is applied right after cabal and may start before cabal makes its home, and
        # kubelet makes a missing subPath directory as root (knowledge 6843), so an init step
        # makes it first as our uid, as a seat's does.
        init = {"name": "dirs", "image": self.image, "securityContext": _container_security(),
                "command": ["mkdir", "-p", str(home)], "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}
        return {
            "apiVersion": "batch/v1", "kind": "Job", "metadata": _meta(self.register, self.ns),
            "spec": {"backoffLimit": 2, "template": {"metadata": {"labels": {"app": self.register, SET_LABEL: self.s.name}},
                                                      "spec": {
                "restartPolicy": "Never", "automountServiceAccountToken": False,
                "securityContext": _pod_security(),
                "initContainers": [init],
                "containers": [{"name": "register", "image": self.image,
                                "command": ["python", "-m", "ergon.k8s_register", json.dumps(seats)],
                                "env": env, "securityContext": _container_security(),
                                "volumeMounts": [{"name": "data", "mountPath": str(home),
                                                  "subPath": str(home.relative_to(DATA))}]}],
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": self.pvc}}],
            }}},
        }

    def seat_env(self, a: Agent) -> list[dict]:
        s = self.s
        meter = metered(s, a)
        env = [_secret_env(METER_KEY_VAR, meter_secret(s, a), "key")] if meter else []
        env += [{"name": "TECHNE_HOME", "value": str(self.state.home(a.name))},
               {"name": "ERGON_SET", "value": s.name},
               {"name": "ERGON_AGENT", "value": a.name},
               {"name": "ERGON_GROUP", "value": a.group or ""},
               {"name": "ERGON_A2A_PORT", "value": str(a.port)},
               {"name": "ERGON_JWKS_URL", "value": f"{self.cabal_url}/.well-known/jwks.json"},
               {"name": "ERGON_ISSUER", "value": ISSUER},
               {"name": "ERGON_AUDIENCE", "value": agent_audience(s.name, a.name)},
               {"name": "ERGON_CABAL_URL", "value": self.cabal_url},
               {"name": "DAEDALUS_ENGINE", "value": a.engine}]
        if a.engine == "claude-code":
            # The seat's own Claude login, in its own home (claude_dir); never an API key
            # (childenv.NEVER).
            env += [{"name": "CLAUDE_CONFIG_DIR", "value": str(claude_dir(self.state, a.name))},
                    {"name": CLAUDE_QUIET, "value": "1"}]
            if a.fate:
                env.append({"name": EFFORT_VAR, "value": (s.fates or Fates()).effort(a.fate)})
            if meter:
                # Through cabal's meter, which forwards each call unchanged, login included.
                env.append({"name": "ANTHROPIC_BASE_URL", "value": self.meter_base()})
        src = s.models.get(a.model_source or "")
        if a.model and src:
            model_id = a.model.split("/", 1)[1]
            base = self.meter_base() if meter else src.api_base
            env += [{"name": "ERGON_MODEL", "value": f"openai/{model_id}"},
                    {"name": "ERGON_MODEL_API_BASE", "value": base},
                    {"name": "OPENAI_API_BASE", "value": base}]
            if src.key_file:
                env += [_secret_env(v, f"{s.name}-model-{src.name}", "key") for v in MODEL_KEY_VARS]
        if a.name in self.proxy_clients():
            env += self.proxy_env(a.name)
        return env

    # --- egress: denied by default (ergon render design, "Seats and isolation") ----------
    def _gateways(self) -> dict[str, list[tuple[str, str, int]]]:
        """Each chosen seat's model gateway as (kind, peer, port): ("ip", "<ip>/32", port), or
        ("ns", "<namespace>", port) for a Service in the cluster. A Service is matched by its
        namespace, not its cluster IP: a network rule sees the address after it is rewritten to
        the pod's, so a rule on the cluster IP never matches (k3s). Any other hostname is resolved
        now, at render time, and the addresses are written into the policy."""
        out: dict[str, list[tuple[str, str, int]]] = {}
        for a in self.chosen:
            src = self.s.models.get(a.model_source or "")
            if not (a.model and src):
                continue
            u = urlsplit(src.api_base)
            port = u.port or (443 if u.scheme == "https" else 80)
            host = u.hostname or ""
            svc = _SVC_HOST.fullmatch(host)
            if svc:
                if u.port is None:
                    raise ConfigError(f"[models.{src.name}] api_base names a Service; write its port, and make it "
                                      "the gateway pod's own port, since the network rule matches the pod's")
                if svc["ns"] == self.ns:
                    raise ConfigError(f"[models.{src.name}] api_base names a Service in the set's own namespace; "
                                      "the gateway must run in another one")
                out[a.name] = [("ns", svc["ns"], port)]
                continue
            try:
                addrs = [str(ipaddress.IPv4Address(host))]
            except ValueError:
                try:
                    addrs = sorted({i[4][0] for i in socket.getaddrinfo(host, port, socket.AF_INET)})
                except OSError as e:
                    raise ConfigError(f"[models.{src.name}] api_base host {host!r} doesn't resolve ({e}); "
                                      "the egress policy needs its address") from e
                log.warning("[models.%s] api_base %s resolved to %s at render time; render again if it moves",
                            src.name, host, ", ".join(addrs))
            out[a.name] = [("ip", f"{ip}/32", port) for ip in addrs]
        return out

    def gateway_hosts(self) -> list[str]:
        """The gateways' hostnames as written, for NO_PROXY: a client that matches NO_PROXY by
        name would otherwise send a call to a named gateway through the egress proxy, which
        refuses private addresses. An IP is left out: proxy_env lists it already."""
        hosts = {urlsplit(self.s.models[a.model_source].api_base).hostname or ""
                 for a in self.chosen if a.name in self.gateways} - {""}
        return sorted(h for h in hosts if not _is_ip(h))

    def direct_gateways(self, a: Agent) -> list[tuple[str, str, int]]:
        """The gateway a seat may reach itself: none for a metered seat, whose calls must go
        through cabal's meter, so its budget can't be bypassed by calling the gateway directly."""
        return [] if metered(self.s, a) else self.gateways.get(a.name, [])

    def proxy_clients(self) -> list[str]:
        """The pods (by app label) that reach the internet, all through a proxy: cabal (GitHub,
        and CLAUDE_HOSTS as well when it meters a Claude Code seat), the render Job (GitHub),
        `ergon serve` (GitHub, for PR state and heads), Prudence
        (GitHub, to post and read), every wright (GitHub, to clone and push), and every Claude
        Code seat (CLAUDE_HOSTS; Prudence and the wrights GitHub as well), each listed once.
        For an agent that takes dispatches this is its daedalus; its runner has a proxy of its own
        (runner_proxy). proxy_of says which proxy each uses."""
        return ["cabal", self.job, *([SERVE] if self.serve else []), *(a.name for a in self.chosen if a.fate == "prudence"),
                *(a.name for a in self.chosen if not a.fate and a not in self.dispatched),
                *(a.name for a in self.chosen if (a.fate and a.fate != "prudence" or a in self.dispatched)
                  and a.engine == "claude-code")]

    def proxy_of(self, client: str) -> str:
        """The proxy whose allowlist is exactly what this client needs (PROXY_CLAUDE)."""
        a = next((a for a in self.chosen if a.name == client), None)
        # cabal, the render Job, serve; Prudence; the wrights
        github = a is None or a.fate == "prudence" or not a.fate and a not in self.dispatched
        claude = a is not None and a.engine == "claude-code"
        if client == "cabal":
            # The meter forwards a Claude Code seat's calls to the Claude API.
            claude = any(m.engine == "claude-code" for m in self.metered_seats())
        return PROXY_BOTH if github and claude else PROXY_CLAUDE if claude else PROXY

    def proxies(self) -> dict[str, list[str]]:
        """Each rendered proxy and its clients, in a fixed order."""
        out: dict[str, list[str]] = {p: [] for p in (PROXY, PROXY_CLAUDE, PROXY_BOTH)}
        for c in self.proxy_clients():
            out[self.proxy_of(c)].append(c)
        return {p: cs for p, cs in out.items() if cs} | {runner_proxy(a.name): [a.name] for a in self.dispatched}

    def proxy_env(self, client: str) -> list[dict]:
        return self.proxy_vars(self.proxy_of(client))

    def proxy_vars(self, proxy: str) -> list[dict]:
        url = f"http://{proxy}.{self.ns}.svc.cluster.local:{PROXY_PORT}"
        no_proxy = ",".join([".svc", ".cluster.local", "localhost", "127.0.0.1",
                             *sorted({peer.split("/")[0] for g in self.gateways.values()
                                      for kind, peer, _ in g if kind == "ip"}),
                             *(h for h in self.gateway_hosts() if not h.endswith((".svc", ".cluster.local")))])
        return [{"name": n, "value": url} for n in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")] + \
               [{"name": n, "value": no_proxy} for n in ("NO_PROXY", "no_proxy")]

    def egress(self) -> list[dict]:
        ns, s = self.ns, self.s
        app = lambda name: {"podSelector": {"matchLabels": {"app": name}}}  # noqa: E731
        def policy(name: str, selector: dict, egress=None, ingress=None) -> dict:
            types = (["Egress"] if egress is not None else []) + (["Ingress"] if ingress is not None else [])
            spec: dict = {"podSelector": selector, "policyTypes": types}
            # An empty rule list is left out: it means the same (deny), and the API server stores
            # it that way, so writing [] made every `kubectl apply` a change (generation bump).
            if egress:
                spec["egress"] = egress
            if ingress:
                spec["ingress"] = ingress
            return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": _meta(name, ns), "spec": spec}
        to_proxy = lambda client: {"to": [app(self.proxy_of(client))], "ports": [{"port": PROXY_PORT}]}  # noqa: E731
        seat_ports = [{"port": a.port} for a in self.chosen]
        docs = [
            # Narrowest first: everything in the namespace starts with no way out.
            policy("deny-egress", {}, egress=[]),
            policy("dns", {}, egress=[{"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                                               "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                                       "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]}]),
            policy("cabal-egress", {"matchLabels": {"app": "cabal"}},
                   egress=[{"to": [{"podSelector": {"matchExpressions": [{"key": SEAT_LABEL, "operator": "Exists"}]}}],
                            "ports": seat_ports}, to_proxy("cabal"),
                           # The meter forwards a metered seat's calls to its model gateway.
                           *({"to": [_peer(kind, peer)], "ports": [{"port": port}]}
                             for kind, peer, port in sorted({g for m in self.metered_seats()
                                                             for g in self.gateways.get(m.name, [])}))]),
            policy(f"{self.job}-egress", {"matchLabels": {"app": self.job}}, egress=[to_proxy(self.job)]),
            policy(f"{self.register}-egress", {"matchLabels": {"app": self.register}},
                   egress=[{"to": [app("cabal")], "ports": [{"port": s.cabal_port}]}]),
        ]
        for a in self.chosen:
            rules: list[dict] = [{"to": [app("cabal")], "ports": [{"port": s.cabal_port}]}]
            for kind, peer, port in self.direct_gateways(a):
                rules.append({"to": [_peer(kind, peer)], "ports": [{"port": port}]})
            if a.name in self.proxy_clients():
                rules.append(to_proxy(a.name))
            if a in self.dispatched:
                rules.append({"to": [app(runner_proxy(a.name))], "ports": [{"port": PROXY_PORT}]})
            if a.fate in self.runner_seats and self.deploy.api_server:
                host, _, port = self.deploy.api_server.rpartition(":")
                rules.append({"to": [{"ipBlock": {"cidr": f"{host}/32"}}], "ports": [{"port": int(port)}]})
            docs.append(policy(f"{a.name}-egress", {"matchLabels": {"app": a.name}}, egress=rules))
        if self.serve and self.deploy.api_server:
            # cabal (tasks and reviews), the API server (the set's pods), and GitHub through egress-proxy.
            host, _, port = self.deploy.api_server.rpartition(":")
            rules = [{"to": [app("cabal")], "ports": [{"port": s.cabal_port}]},
                     {"to": [{"ipBlock": {"cidr": f"{host}/32"}}], "ports": [{"port": int(port)}]},
                     to_proxy(SERVE)]
            provider = provider_service(s.serve.oidc_internal_url or "") if s.serve.oidc_issuer else None
            if provider:
                # The sign-in provider's namespace, on its port only (its pods' labels aren't ours to know).
                rules.append({"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": provider[0]}}}],
                              "ports": [{"port": provider[1]}]})
            docs.append(policy(f"{SERVE}-egress", {"matchLabels": {"app": SERVE}}, egress=rules))
        # Each proxy: only its clients may connect, and it may reach only public addresses.
        for name, clients in self.proxies().items():
            docs.append(policy(name, {"matchLabels": {"app": name}},
                               ingress=[{"from": [app(c) for c in clients], "ports": [{"port": PROXY_PORT}]}],
                               egress=[{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": list(NOT_INTERNET)}}],
                                        "ports": [{"port": 443}]}]))
        return docs + [d for name in self.proxies() for d in self.proxy(name)]

    def allowed_domains(self, proxy: str = PROXY) -> list[str]:
        """What this proxy allows: for GitHub, [deploy] proxy_allow, and GitHub's SSH host when a
        wright that uses it pushes over SSH; for Claude, CLAUDE_HOSTS; PROXY_BOTH proxy_allow and
        CLAUDE_HOSTS; for a runner's own proxy, proxy_allow and the hosts its dispatch.yaml names."""
        for a in self.dispatched:
            if proxy == runner_proxy(a.name):
                hosts = dispatch.load(Path(a.bundle), a.name).prepare.hosts
                return list(dict.fromkeys([*self.deploy.proxy_allow, *hosts]))
        out: list[str] = []
        if proxy != PROXY_CLAUDE:
            out += self.deploy.proxy_allow
            # Only a wright pushes over SSH: a pi wright through PROXY, a Claude Code one through
            # PROXY_BOTH (ergon issue 45).
            if any(a.ssh_key and not a.fate and self.proxy_of(a.name) == proxy for a in self.chosen) \
                    and GITHUB_SSH_HOST not in out:
                out.append(GITHUB_SSH_HOST)
        if proxy != PROXY:
            out += [h for h in CLAUDE_HOSTS if h not in out]
        return out

    def proxy(self, name: str = PROXY) -> list[dict]:
        import yaml  # as in dump()

        acl = {"version": "v1", "services": [],
               "default": {"project": self.s.name, "action": "enforce", "allowed_domains": self.allowed_domains(name)}}
        config = {"ip": "0.0.0.0", "port": PROXY_PORT, "acl_file": "/config/acl.yaml", "allow_missing_role": True}
        labels = {"app": name, SET_LABEL: self.s.name}
        data = {"acl.yaml": yaml.safe_dump(acl, sort_keys=False), "config.yaml": yaml.safe_dump(config, sort_keys=False)}
        spec = {"automountServiceAccountToken": False,
                "securityContext": {"runAsUser": PROXY_UID, "runAsGroup": PROXY_UID, "runAsNonRoot": True,
                                    "seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [{"name": "smokescreen", "image": self.deploy.proxy_image,
                                "args": ["--config-file", "/config/config.yaml"],
                                "ports": [{"containerPort": PROXY_PORT}],
                                "readinessProbe": {"tcpSocket": {"port": PROXY_PORT}, "periodSeconds": 5},
                                "securityContext": {**_container_security(), "readOnlyRootFilesystem": True},
                                "resources": {"limits": {"cpu": "500m", "memory": "256Mi"}},
                                "volumeMounts": [{"name": "config", "mountPath": "/config", "readOnly": True}]}],
                "volumes": [{"name": "config", "configMap": {"name": name}}]}
        return [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _meta(name, self.ns),
             # A bad ACL stops Smokescreen at startup (checked on v1.0.1), so egress fails closed.
             "data": data},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta(name, self.ns),
             "spec": {"selector": {"app": name}, "ports": [{"name": "proxy", "port": PROXY_PORT}]}},
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": _meta(name, self.ns),
             "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                      "template": {"metadata": {"labels": labels, "annotations": {CONFIG_HASH: config_hash(data)}},
                                   "spec": spec}}},
        ]

    def seat(self, a: Agent) -> list[dict]:
        s = self.s
        home = self.state.home(a.name)
        bundle = bundle_dir(self.state, a.fate) if a.fate else a.bundle
        # Wait for the render Job's bundle, then run. No workingDir: the runtime would make a
        # missing one as root, and the seat couldn't write its own home (knowledge 6843).
        cmd = (f"until [ -f {bundle}/agent.yaml ]; do sleep 2; done; "
               f"mkdir -p {home} && cd {home} && exec daedalus run {bundle}")
        # A seat sees only its own parts of the set's volume, never cabal's home (its operator
        # token and bootstrap code) or another seat's home: every pod runs as the same uid, so
        # file modes can't keep them apart, and the mounts must (ergon issue 153).
        # workspaces/ is read-only too: cabal prepares each review there. It writes diff.patch
        # and reads it back into the brief, so a seat that could write it could swap it for a
        # symlink to cabal's token between the write and the read; it also writes the GitHub files
        # (github/pr-<N>.md, issue-<N>.md), brief.md and metadata.json there, where a planted
        # symlink would send the write elsewhere. The seats only read their checkout (ergon
        # issue 153).
        fates_dir, workspaces = self.state.root / "fates", self.state.root / "workspaces"
        # A Claude Code seat's config dir (its login, and the CLAUDE.md, settings and hooks Claude
        # Code loads) is inside its own home, so no seat can read another's credential or plant
        # files another seat loads. Unlike `ergon up`, there is no set-wide login to share.
        own = [(fates_dir, True), (home, False), (workspaces, True)]
        runner = a.fate in self.runner_seats
        mounts: list[dict] = [{"name": "data", "mountPath": str(d), "subPath": str(d.relative_to(DATA)),
                               **({"readOnly": True} if ro else {})} for d, ro in own]
        # kubelet makes a missing subPath directory as root, which the seat couldn't write
        # (knowledge 6843), so a fixed init step makes them first as the seat's own uid. A Claude
        # Code seat's init step first scrubs its config dir down to the login (_SCRUB_START).
        dirs = [str(d) for d, _ in own]
        command = (["sh", "-c", _SCRUB_START, "scrub", str(claude_dir(self.state, a.name)), *dirs]
                   if a.engine == "claude-code" else ["mkdir", "-p", *dirs])
        init = {"name": "dirs", "image": self.image, "securityContext": _container_security(),
                "command": command, "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}
        volumes: list[dict] = []
        if a.fate == "prudence" and s.fates and s.fates.post and self.github:
            # Her token is a file the bundle names (PRUDENCE_GH_TOKEN_FILE, in the state dir's
            # secrets/). Only her pod mounts it; it's never written to the shared volume.
            mounts.append({"name": "github", "mountPath": str(self.state.secrets), "readOnly": True})
            volumes.append({"name": "github", "secret": {
                "secretName": self.github, "defaultMode": 0o440,
                "items": [{"key": "token", "path": "prudence-gh-token"}]}})
        if runner:
            mounts.append({"name": "runner-client", "mountPath": RUNNER_DIR, "readOnly": True})
            volumes.append({"name": "runner-client", "configMap": {"name": self.runner_client(a.fate),
                                                                     "defaultMode": 0o555}})
        labels = {"app": a.name, SET_LABEL: s.name, SEAT_LABEL: a.name}
        dep = self.deployment(a.name, labels, {
            "name": a.name, "image": self.image, "command": ["/bin/sh", "-c", cmd],
            "env": self.seat_env(a), "ports": [{"containerPort": a.port}],
            "readinessProbe": {"tcpSocket": {"port": a.port}, "periodSeconds": 5},
            "volumeMounts": mounts,
        }, volumes, service_account=a.fate if runner else None, init=[init],
            annotations={CONFIG_HASH: self.fates_hash()})
        # The policy comes first: kubectl applies a file in order, and the namespace has no
        # default ingress deny, so a pod started before it would take any caller.
        return [
            # Only cabal may call a seat: its a2a listener binds 0.0.0.0 inside the pod.
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": _meta(f"{a.name}-from-cabal", self.ns),
             "spec": {"podSelector": {"matchLabels": {"app": a.name}}, "policyTypes": ["Ingress"],
                      "ingress": [{"from": [{"podSelector": {"matchLabels": {"app": "cabal"}}}],
                                   "ports": [{"port": a.port}]}]}},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta(a.name, self.ns),
             "spec": {"selector": {"app": a.name}, "ports": [{"name": "a2a", "port": a.port}]}},
            dep,
        ]

    # --- a wright's seat ------------------------------------------------------------------
    def wright_bundle(self, a: Agent) -> dict[str, str]:
        """A wright's bundle as its seat runs it: the host's files, with what only the pod
        knows rewritten. The a2a transport binds every interface (the seat's ingress policy
        admits only cabal). Under pi, the agent dir and working dir move into the seat's home,
        pi talks to the set's gateway through a generated models.json (to cabal's meter instead,
        with the seat's meter key filled in at start, when the set has the meter), and the gateway
        key is passed to pi by name. Under Claude Code, the working dir moves into the home, and
        the model is the bundle's own (the seat's Claude login, never a gateway). With a push key, an ssh config and GitHub's pinned host keys
        send git over SSH through the seat's proxy (proxy_of)."""
        import yaml  # as in dump()

        home = self.state.home(a.name)
        files = wright_files(a)
        spec = yaml.safe_load(files["agent.yaml"]) or {}
        for t in spec.get("transports") or []:
            if isinstance(t, dict) and t.get("kind") == "a2a":
                t["host"] = BIND_ALL
        if a.engine == "pi":
            src = self.s.models[a.model_source or ""]
            model_id = (a.model or "").split("/", 1)[1]
            spec.setdefault("model", {})["id"] = model_id
            pi = spec["engine"]["pi"]
            pi.update(provider="gateway", agent_dir=f"{home}/pi-agent", cwd=f"{home}/work")
            pi["env"] = list(dict.fromkeys([*(pi.get("env") or []), "OPENAI_API_KEY"]))
            # pi reads apiKey "$NAME" from its environment; the seat holds the key as OPENAI_API_KEY.
            # Metered, the seat writes its own key over METER_KEY_MARK at start (wright_seat).
            base = f"{self.cabal_url}/meter/{METER_KEY_MARK}" if metered(self.s, a) else src.api_base
            files["models.json"] = json.dumps({"providers": {"gateway": {
                "api": "openai-completions", "baseUrl": base, "apiKey": "$OPENAI_API_KEY",
                "models": [{"id": model_id, "name": model_id}]}}}, indent=2) + "\n"
        elif a.engine == "claude-code":
            spec["engine"]["claude_code"]["cwd"] = f"{home}/work"
        files["agent.yaml"] = yaml.safe_dump(spec, sort_keys=False)
        if a.ssh_key:
            proxy = f"{self.proxy_of(a.name)}.{self.ns}.svc.cluster.local:{PROXY_PORT}"
            files["ssh_config"] = (
                f"Host github.com {GITHUB_SSH_HOST}\n"
                f"  HostName {GITHUB_SSH_HOST}\n  Port 443\n  User git\n"
                f"  IdentityFile {home}/.ssh/id\n  IdentitiesOnly yes\n"
                f"  UserKnownHostsFile {home}/.ssh/known_hosts\n  StrictHostKeyChecking yes\n"
                f"  ProxyCommand nc -X connect -x {proxy} %h %p\n")
            files["known_hosts"] = "".join(f"[{GITHUB_SSH_HOST}]:443 {k}\n" for k in GITHUB_HOST_KEYS)
        # git reads $HOME/.gitconfig; ssh finds ~ from the passwd entry, not $HOME, so git
        # hands ssh its config by path.
        # core.hooksPath: the repo's own commit checks run on the wright's commits (ergon issue 61).
        files["git-hook"] = githooks.LOADER
        files["gitconfig"] = (f"[user]\n  name = {a.name}\n  email = {a.name}@{self.s.name}.ergon.invalid\n"
                              f"[core]\n  hooksPath = {home}/git-hooks\n"
                              + (f"  sshCommand = ssh -F {home}/.ssh/config\n" if a.ssh_key else ""))
        return files

    def wright_seat(self, a: Agent) -> list[dict]:
        s = self.s
        home = self.state.home(a.name)
        files = self.wright_bundle(a)
        cm = f"{s.name}-bundle-{a.name}"
        # The bundle is copied fresh into the home on every start: pi writes into its agent
        # dir, and a ConfigMap mount is read-only. Only the seat's own home is mounted.
        steps = [f"rm -rf {home}/bundle",
                 f"mkdir -p {home}/bundle {home}/work" + (f" {home}/pi-agent" if a.engine == "pi" else ""),
                 f"for f in {BUNDLE_MOUNT}/*; do case \"${{f##*/}}\" in {'|'.join(RENDERED)}) ;; "
                 f"*) cp \"$f\" {home}/bundle/ ;; esac; done"]
        if "models.json" in files and metered(s, a):
            # The key is letters, digits, '-' and '_' (token_urlsafe), so it is safe in a sed
            # script. The script goes in on stdin from the shell's printf builtin, so the key
            # is never in a process's arguments.
            steps.append(f"(umask 077 && printf 's|%s|%s|\\n' '{METER_KEY_MARK}' \"${METER_KEY_VAR}\" | "
                         f"sed -f - {BUNDLE_MOUNT}/models.json > {home}/pi-agent/models.json)")
        elif "models.json" in files:
            steps.append(f"cp {BUNDLE_MOUNT}/models.json {home}/pi-agent/models.json")
        steps.append(f"cp {BUNDLE_MOUNT}/gitconfig {home}/.gitconfig")
        steps.append(f"mkdir -p {home}/git-hooks && for n in {' '.join(githooks.NAMES)}; do "
                     f"install -m 755 {BUNDLE_MOUNT}/git-hook {home}/git-hooks/$n; done")
        mounts = [{"name": "data", "mountPath": str(home), "subPath": str(home.relative_to(DATA))},
                  {"name": "bundle", "mountPath": BUNDLE_MOUNT, "readOnly": True}]
        volumes: list[dict] = [{"name": "bundle", "configMap": {"name": cm}}]
        if a.ssh_key:
            # ssh refuses a key others can read, and a Secret volume's files keep the mode they
            # were mounted with, so the key is copied into the home at 0600.
            steps += [f"mkdir -p {home}/.ssh", f"chmod 700 {home}/.ssh",
                      f"cp {BUNDLE_MOUNT}/ssh_config {home}/.ssh/config",
                      f"cp {BUNDLE_MOUNT}/known_hosts {home}/.ssh/known_hosts",
                      f"install -m 600 /ssh/key {home}/.ssh/id"]
            # subPath: copied at start, so a replaced key restarts the wright (ergon apply
            # counts a subPath mount as read at start).
            mounts.append({"name": "ssh", "mountPath": "/ssh/key", "subPath": "key", "readOnly": True})
            volumes.append({"name": "ssh", "secret": {"secretName": ssh_secret(s, a), "defaultMode": 0o400,
                                                      "items": [{"key": "key", "path": "key"}]}})
        cmd = " && ".join([*steps, f"cd {home}", f"exec daedalus run {home}/bundle"])
        # A Claude Code wright's config dir is scrubbed down to its login on each start, as a
        # Fate's is: the wright runs commands in repositories it doesn't control, so anything
        # Claude Code would load from that dir was put there by something else (ergon issue 47).
        init = {"name": "dirs", "image": self.image, "securityContext": _container_security(),
                "command": (["sh", "-c", _SCRUB_START, "scrub", str(claude_dir(self.state, a.name)), str(home)]
                            if a.engine == "claude-code" else ["mkdir", "-p", str(home)]),
                "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}
        labels = {"app": a.name, SET_LABEL: s.name, SEAT_LABEL: a.name}
        dep = self.deployment(a.name, labels, {
            "name": a.name, "image": self.deploy.wright_image, "command": ["/bin/sh", "-c", cmd],
            "env": [*self.seat_env(a), {"name": "HOME", "value": str(home)}],
            "ports": [{"containerPort": a.port}],
            "readinessProbe": {"tcpSocket": {"port": a.port}, "periodSeconds": 5},
            "volumeMounts": mounts,
        }, volumes, init=[init], annotations={CONFIG_HASH: config_hash(files)})
        return [
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": _meta(f"{a.name}-from-cabal", self.ns),
             "spec": {"podSelector": {"matchLabels": {"app": a.name}}, "policyTypes": ["Ingress"],
                      "ingress": [{"from": [{"podSelector": {"matchLabels": {"app": "cabal"}}}],
                                   "ports": [{"port": a.port}]}]}},
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _meta(cm, self.ns), "data": files},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta(a.name, self.ns),
             "spec": {"selector": {"app": a.name}, "ports": [{"name": "a2a", "port": a.port}]}},
            dep,
        ]

    # --- an agent that takes dispatches ---------------------------------------------------------
    def dispatched_seat(self, a: Agent) -> list[dict]:
        """The runner and daedalus as two containers of one pod. They share the pod's loopback, where
        daedalus listens, and nothing else but the mounts below: neither sees the other's
        environment, processes or files. The runner comes second, so `kubectl exec` and the sign-in
        in k8s_apply.py reach daedalus, as on every other seat."""
        s, state = self.s, self.state
        spec = dispatch.load(Path(a.bundle), a.name)
        home, work, judge = state.home(a.name), state.work(a.name), state.judge(a.name)
        store = state.store(spec.store.name) if spec.store else None
        port = next(p for p in JUDGE_PORTS if p != a.port)
        data, items = bundle_files(a)
        config = store_config(s, a)
        if config is not None:
            data[STORE_CONFIG] = config
        cm = f"{s.name}-bundle-{a.name}"

        def mount(d: Path, ro: bool = False) -> dict:
            return {"name": "data", "mountPath": str(d), "subPath": str(d.relative_to(DATA)), **({"readOnly": True} if ro else {})}
        shared: list[dict] = [{"name": "bundle", "mountPath": BUNDLE_MOUNT, "readOnly": True}]
        if store and spec.store:
            shared.append(mount(store))
            if config is not None:
                # From the ConfigMap, read-only: neither container can change what a person wrote.
                shared.append({"name": "store-config", "mountPath": str(store / spec.store.config),
                               "subPath": STORE_CONFIG, "readOnly": True})
        env = {e["name"]: e for e in self.seat_env(a)}
        for name, value in {"ERGON_A2A_PORT": str(port), "ERGON_AUDIENCE": judge_audience(s.name, a.name),
                            "ERGON_PYTHON": IMAGE_PYTHON, **({"ERGON_STORE": str(store)} if store else {})}.items():
            env[name] = {"name": name, "value": value}
        model = {"name": a.name, "image": self.image,
                 "command": ["/bin/sh", "-c", f"cd {home} && exec daedalus run {BUNDLE_MOUNT}"], "env": list(env.values()),
                 # On loopback, which a kubelet probe can't reach from outside the pod.
                 "readinessProbe": {"exec": {"command": [IMAGE_PYTHON, "-c", "import socket; socket.create_connection("
                                                         f"('{LOOPBACK}', {port}), 3)"]},
                                    "periodSeconds": 10, "timeoutSeconds": 5},
                 # The runner writes the workspaces and its scripts read them back with the GitHub
                 # token at hand, so daedalus only reads them. Its answer is its reply and its store.
                 "volumeMounts": [mount(home), mount(work, ro=True), *shared]}
        # tini: the runner starts scripts, and what they leave behind needs a first process that reaps.
        runner = {"name": "runner", "image": a.image or self.image,
                  "command": ["/usr/bin/tini", "--", IMAGE_PYTHON, "-m", "ergon.runner", BUNDLE_MOUNT],
                  "env": self.runner_env(a, spec, port), "ports": [{"containerPort": a.port}],
                  # Through the runner to daedalus: it answers with the agent's card once both are up.
                  "readinessProbe": {"httpGet": {"path": "/.well-known/agent-card.json", "port": a.port},
                                     "periodSeconds": 5, "timeoutSeconds": 5},  # a scan keeps the CPU busy
                  "volumeMounts": [mount(work), mount(judge, ro=True), *shared]}
        dirs = [str(d) for d in (home, work, judge, store) if d]
        scrub = ["sh", "-c", _SCRUB_START, "scrub", str(claude_dir(state, a.name)), *dirs]
        init = {"name": "dirs", "image": self.image, "securityContext": _container_security(),
                "command": scrub if a.engine == "claude-code" else ["mkdir", "-p", *dirs],
                "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}
        volumes: list[dict] = [{"name": "bundle", "configMap": {"name": cm, "items": items}}]
        if config is not None:
            volumes.append({"name": "store-config", "configMap": {"name": cm, "items": [{"key": STORE_CONFIG, "path": STORE_CONFIG}]}})
        labels = {"app": a.name, SET_LABEL: s.name, SEAT_LABEL: a.name}
        modes = json.dumps(items, sort_keys=True)  # hashed as "/modes", which no file can be called
        return [
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": _meta(f"{a.name}-from-cabal", self.ns),
             "spec": {"podSelector": {"matchLabels": {"app": a.name}}, "policyTypes": ["Ingress"],
                      "ingress": [{"from": [{"podSelector": {"matchLabels": {"app": "cabal"}}}],
                                   "ports": [{"port": a.port}]}]}},
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _meta(cm, self.ns), "data": data},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta(a.name, self.ns),
             "spec": {"selector": {"app": a.name}, "ports": [{"name": "a2a", "port": a.port}]}},
            self.deployment(a.name, labels, model, volumes, init=[init], beside=[runner],
                            annotations={CONFIG_HASH: config_hash({**data, "/modes": modes}),
                                         "kubectl.kubernetes.io/default-container": a.name}),
        ]

    def runner_env(self, a: Agent, spec: dispatch.Spec, judge_port: int) -> list[dict]:
        """The runner's environment, as Suite.runner_env gives it under `ergon up`. Of the variables the
        agent's scripts name, a rendered set has the GitHub token, what is set here, PATH and HOME, which
        every container has, and ERGON_PYTHON, which dispatch.py sets."""
        s = self.s
        env = [{"name": n, "value": v} for n, v in {
            "ERGON_SET": s.name, "ERGON_HOME": str(DATA), "ERGON_AGENT": a.name,
            "ERGON_RUNNER_HOST": BIND_ALL, "ERGON_RUNNER_PORT": str(a.port),
            "ERGON_JWKS_URL": f"{self.cabal_url}/.well-known/jwks.json", "ERGON_ISSUER": ISSUER,
            "ERGON_AUDIENCE": agent_audience(s.name, a.name), "ERGON_WORK_DIR": str(self.state.work(a.name)),
            "ERGON_JUDGE_URL": f"http://{LOOPBACK}:{judge_port}",
            "ERGON_JUDGE_TOKEN_FILE": str(self.state.judge(a.name) / "token")}.items()]
        asked = set(spec.prepare.env) | set(spec.collect.env)
        if GITHUB_VAR in asked and self.github:
            # dispatch.py gives a script the same; here it is for a command run by hand in the pod.
            env += [_secret_env(GITHUB_VAR, self.github, "token"),
                    *({"name": k, "value": v} for k, v in dispatch.GIT_ASKS_GH.items())]
        elif GITHUB_VAR in asked:
            log.warning("[[agent]] %s asks for %s, and this set has no GitHub token ([cabal] github_token_secret)",
                        a.name, GITHUB_VAR)
        if rest := sorted(asked - {e["name"] for e in env} - {GITHUB_VAR, "DOCKER_HOST", "PATH", "HOME", "ERGON_PYTHON", *PROXY_VARS}):  # a pod has no Docker
            log.warning("[[agent]] %s: a rendered set doesn't give its scripts %s", a.name, ", ".join(rest))
        return env + self.proxy_vars(runner_proxy(a.name))

    def deployment(self, name: str, labels: dict, container: dict, volumes: list[dict],
                   service_account: str | None = None, init: list[dict] | None = None,
                   annotations: dict | None = None, beside: list[dict] | None = None) -> dict:
        containers = [{**c, "securityContext": _container_security()} for c in (container, *(beside or []))]
        spec: dict = {"securityContext": _pod_security(), "containers": containers,
                      **({"initContainers": init} if init else {}),
                      "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": self.pvc}}, *volumes]}
        if service_account:
            spec["serviceAccountName"] = service_account
        else:
            spec["automountServiceAccountToken"] = False
        return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": _meta(name, self.ns),
                "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                         "selector": {"matchLabels": {"app": labels["app"]}},
                         "template": {"metadata": {"labels": labels, **({"annotations": annotations} if annotations else {})},
                                      "spec": spec}}}

    # --- ergon serve ---------------------------------------------------------------------
    def serve_docs(self) -> list[dict]:
        """`ergon serve` for this set: GET /work and /mcp on SERVE_PORT, behind its bearer token, its
        sign-in, or both.
        It reads its own set file, serve.toml, from the ConfigMap, cabal's operator login from the volume, and the
        set's pods through a ServiceAccount that may only list and read pods in the namespace."""
        s = self.s
        env = [{"name": "ERGON_HOME", "value": str(DATA)}]
        if s.serve.token_secret:
            env.append(_secret_env("ERGON_SERVE_TOKEN", serve_secret(s), "token"))
        if s.serve.oidc_issuer:
            sv = s.serve
            env += [{"name": "ERGON_SERVE_OIDC_ISSUER", "value": sv.oidc_issuer},
                    {"name": "ERGON_SERVE_OIDC_INTERNAL_URL", "value": sv.oidc_internal_url},
                    {"name": "ERGON_SERVE_OIDC_CLIENT_ID", "value": sv.oidc_client_id},
                    {"name": "ERGON_SERVE_OIDC_AUDIENCES", "value": ",".join(sv.oidc_audiences or (sv.oidc_client_id,))},
                    {"name": "ERGON_SERVE_PUBLIC_URL", "value": sv.public_url},
                    _secret_env("ERGON_SERVE_OIDC_CLIENT_SECRET", serve_oidc_secret(s), "client-secret"),
                    _secret_env("ERGON_SERVE_SESSION_KEY", serve_session_secret(s), "key")]
        if self.github:
            env.append(_secret_env("GH_TOKEN", self.github, "token"))
        env += self.proxy_env(SERVE)
        labels = {"app": SERVE, SET_LABEL: s.name}
        # It reads the volume, and writes only serve/, where request_review, start_work and answer
        # record what they did; the [serve] review and work caps count from the first two (answer
        # has no cap). kubelet would make a missing subPath directory as root, so the init step
        # makes it first as the pod's own uid.
        log_dir = self.state.root / "serve"
        init = {"name": "dirs", "image": self.image, "securityContext": _container_security(),
                "command": ["mkdir", "-p", str(log_dir)],
                "volumeMounts": [{"name": "data", "mountPath": str(DATA)}]}
        return [
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": _meta(SERVE, self.ns)},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": _meta(SERVE, self.ns),
             "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]}]},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": _meta(SERVE, self.ns),
             "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": SERVE},
             "subjects": [{"kind": "ServiceAccount", "name": SERVE, "namespace": self.ns}]},
            {"apiVersion": "v1", "kind": "Service", "metadata": _meta(SERVE, self.ns),
             "spec": {"selector": {"app": SERVE}, "ports": [{"name": "http", "port": SERVE_PORT}]}},
            self.deployment(SERVE, labels, {
                "name": SERVE, "image": self.image,
                # --bind-all: a rendered seat's bundle binds 0.0.0.0, which load() refuses otherwise.
                "command": ["ergon", "serve", "/config/serve.toml", "--bind-all", "--listen", f"0.0.0.0:{SERVE_PORT}"],
                "env": env, "ports": [{"containerPort": SERVE_PORT}],
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": SERVE_PORT}, "periodSeconds": 10},
                "volumeMounts": [{"name": "data", "mountPath": str(DATA), "readOnly": True},
                                 {"name": "data", "mountPath": str(log_dir), "subPath": str(log_dir.relative_to(DATA))},
                                 {"name": "config", "mountPath": "/config", "readOnly": True}],
            }, [{"name": "config", "configMap": {"name": self.config}}], service_account=SERVE, init=[init],
               # It reads serve.toml once, at start: a changed one, or a new image, rolls it.
               annotations={CONFIG_HASH: config_hash({"serve.toml": self.config_data()["serve.toml"], "image": self.image})}),
        ]

    # --- the Fates' runner pods --------------------------------------------------------
    def runner_namespace(self) -> str:
        return f"{self.ns}-runners"

    def runner_client(self, seat: str) -> str:
        return f"{self.s.name}-runner-client-{seat}"

    def pod_template(self, seat: str) -> dict:
        return {
            "apiVersion": "v1", "kind": "Pod",
            "metadata": _meta(runner_pod(seat), **{"app": "runner", SET_LABEL: self.s.name}),
            "spec": {
                # gVisor's own kernel between the PR's code and the host's (ergon issue 172):
                # bento runs privileged, so an escape from runc would land in a privileged container.
                "runtimeClassName": RUNNER_RUNTIME_CLASS,
                "automountServiceAccountToken": False, "enableServiceLinks": False,
                "restartPolicy": "Never", "activeDeadlineSeconds": 7200, "terminationGracePeriodSeconds": 1,
                "securityContext": {"runAsUser": RUNNER_UID, "runAsGroup": RUNNER_UID, "fsGroup": RUNNER_UID,
                                    "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [{
                    "name": "runner", "image": self.image, "command": ["sleep", "infinity"],
                    "securityContext": {**_container_security(), "readOnlyRootFilesystem": True},
                    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                                  "limits": {"cpu": "2", "memory": "2Gi"}},
                    "volumeMounts": [{"name": "home", "mountPath": "/home/runner"},
                                     {"name": "tmp", "mountPath": "/tmp"}]}],
                "volumes": [{"name": "home", "emptyDir": {"sizeLimit": "4Gi"}},
                            {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}],
            },
        }

    def admission_rules(self) -> list[dict]:
        image = json.dumps(self.image).replace('"', "'")  # a CEL string literal; image has no quotes
        c = "object.spec.containers"
        return [
            # Every Fate, not only this set's: adding one needs no new policy, which only an administrator can apply.
            {"expression": "object.metadata.name in [" + ", ".join(f"'{runner_pod(x)}'" for x in SEATS) + "]",
             "message": "runner pods are named " + ", ".join(runner_pod(x) for x in SEATS)},
            {"expression": f"{c}.size() == 1 && !has(object.spec.initContainers) && !has(object.spec.ephemeralContainers)",
             "message": "one container, no init or ephemeral containers"},
            {"expression": f"{c}[0].image == {image}", "message": "the runner image is fixed"},
            {"expression": f"has(object.spec.runtimeClassName) && object.spec.runtimeClassName == '{RUNNER_RUNTIME_CLASS}'",
             "message": f"runs on RuntimeClass {RUNNER_RUNTIME_CLASS}"},
            {"expression": "has(object.spec.automountServiceAccountToken) && object.spec.automountServiceAccountToken == false",
             "message": "no service-account token"},
            {"expression": "!(has(object.spec.hostNetwork) && object.spec.hostNetwork) && "
                           "!(has(object.spec.hostPID) && object.spec.hostPID) && !(has(object.spec.hostIPC) && object.spec.hostIPC)",
             "message": "no host namespaces"},
            {"expression": f"has(object.spec.securityContext.runAsUser) && object.spec.securityContext.runAsUser == {RUNNER_UID} "
                           "&& has(object.spec.securityContext.runAsNonRoot) && object.spec.securityContext.runAsNonRoot",
             "message": f"runs as uid {RUNNER_UID}, non-root"},
            {"expression": "!has(object.spec.volumes) || object.spec.volumes.all(v, has(v.emptyDir))",
             "message": "emptyDir volumes only"},
            {"expression": f"{c}.all(x, !has(x.env) && !has(x.envFrom) && has(x.securityContext) "
                           "&& has(x.securityContext.allowPrivilegeEscalation) && x.securityContext.allowPrivilegeEscalation == false "
                           "&& !has(x.securityContext.runAsUser) && !(has(x.securityContext.privileged) && x.securityContext.privileged))",
             "message": "no env, no privilege escalation, no per-container uid"},
            # The rest of pod.json's guarantees (Prudence, PR 150 round 3): a pod the policy admits
            # can't leave seccomp, capabilities, the read-only root, its group or its limits behind.
            {"expression": f"has(object.spec.securityContext.runAsGroup) && object.spec.securityContext.runAsGroup == {RUNNER_UID} "
                           f"&& has(object.spec.securityContext.fsGroup) && object.spec.securityContext.fsGroup == {RUNNER_UID} "
                           "&& !has(object.spec.securityContext.supplementalGroups) "
                           f"&& {c}.all(x, !has(x.securityContext.runAsGroup))",
             "message": f"runs as gid {RUNNER_UID}, with no supplemental groups"},
            {"expression": "has(object.spec.securityContext.seccompProfile) "
                           "&& object.spec.securityContext.seccompProfile.type == 'RuntimeDefault' "
                           f"&& {c}.all(x, !has(x.securityContext.seccompProfile) || x.securityContext.seccompProfile.type == 'RuntimeDefault')",
             "message": "seccomp RuntimeDefault, with no container override"},
            {"expression": "(!has(object.spec.securityContext.appArmorProfile) "
                           "|| object.spec.securityContext.appArmorProfile.type != 'Unconfined') "
                           f"&& {c}.all(x, !has(x.securityContext.appArmorProfile) || x.securityContext.appArmorProfile.type != 'Unconfined') "
                           "&& (!has(object.metadata.annotations) || object.metadata.annotations.all(k, "
                           "!k.startsWith('container.apparmor.security.beta.kubernetes.io/')))",
             "message": "AppArmor is never Unconfined"},
            {"expression": f"{c}.all(x, has(x.securityContext.capabilities) && has(x.securityContext.capabilities.drop) "
                           "&& 'ALL' in x.securityContext.capabilities.drop && !has(x.securityContext.capabilities.add))",
             "message": "all capabilities dropped, none added"},
            {"expression": f"{c}.all(x, has(x.securityContext.readOnlyRootFilesystem) && x.securityContext.readOnlyRootFilesystem)",
             "message": "read-only root filesystem"},
            {"expression": f"{c}.all(x, !has(x.ports) || x.ports.all(q, !has(q.hostPort) || q.hostPort == 0))",
             "message": "no host ports"},
            {"expression": "has(object.spec.activeDeadlineSeconds) && object.spec.activeDeadlineSeconds <= 7200",
             "message": "ends within 2 hours (activeDeadlineSeconds <= 7200)"},
            {"expression": f"{c}.all(x, has(x.resources.limits) && 'cpu' in x.resources.limits && 'memory' in x.resources.limits "
                           "&& quantity(x.resources.limits.cpu).compareTo(quantity('2')) <= 0 "
                           "&& quantity(x.resources.limits.memory).compareTo(quantity('2Gi')) <= 0)",
             "message": "cpu and memory limits at most 2 and 2Gi"},
        ]

    def runner(self) -> list[dict]:
        rns, policy = self.runner_namespace(), f"{self.ns}-runner-template"
        client = Path(__file__).with_name("k8s_runner.py").read_text()
        return [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": _meta(rns, **{SET_LABEL: self.s.name}, **PSA)},
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": _meta("deny-all", rns),
             "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}},
            *[d for seat in self.runner_seats for d in self.runner_access(seat)],
            {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy",
             "metadata": _meta(policy),
             "spec": {"failurePolicy": "Fail",
                      "matchConstraints": {"resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"],
                                                              "operations": ["CREATE", "UPDATE"], "resources": ["pods"]}]},
                      "validations": self.admission_rules()}},
            {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicyBinding",
             "metadata": _meta(policy),
             "spec": {"policyName": policy, "validationActions": ["Deny"],
                      "matchResources": {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": rns}}}}},
            *[{"apiVersion": "v1", "kind": "ConfigMap", "metadata": _meta(self.runner_client(seat), self.ns),
               "data": {posixpath.basename(RUNNER_POD_CLIENT): client,
                        "pod.json": json.dumps(self.pod_template(seat), indent=2) + "\n",
                        "client.json": json.dumps({"namespace": rns, "kubectl": "kubectl"}) + "\n"}}
              for seat in self.runner_seats],
        ]

    def runner_access(self, seat: str) -> list[dict]:
        """A Fate's own service account, which may read, enter and delete only its own runner pod."""
        rns, pod, rbac = self.runner_namespace(), runner_pod(seat), "rbac.authorization.k8s.io"
        return [
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": _meta(seat, self.ns)},
            {"apiVersion": f"{rbac}/v1", "kind": "Role", "metadata": _meta(pod, rns),
             "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "list", "watch"]},
                       {"apiGroups": [""], "resources": ["pods"], "resourceNames": [pod], "verbs": ["get", "delete"]},
                       {"apiGroups": [""], "resources": ["pods/exec"], "resourceNames": [pod], "verbs": ["create", "get"]}]},
            {"apiVersion": f"{rbac}/v1", "kind": "RoleBinding", "metadata": _meta(pod, rns),
             "roleRef": {"apiGroup": rbac, "kind": "Role", "name": pod},
             "subjects": [{"kind": "ServiceAccount", "name": seat, "namespace": self.ns}]},
        ]


#: The kinds a render holds that belong to no namespace. Whoever installs a set with rights in its
#: namespaces only (bento's setup helper) has them made once by an administrator, from
#: `ergon render --cluster-scoped`, and applies the rest with `ergon apply --namespaced-only`.
CLUSTER_SCOPED = frozenset({"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"})


def cluster_scoped(doc: dict) -> bool:
    return doc["kind"] in CLUSTER_SCOPED


def split(files: dict[str, list[dict]], namespaced: bool) -> dict[str, list[dict]]:
    """The render's files with only the namespaced documents (or only the cluster-scoped ones),
    dropping a file left empty."""
    out = {n: [d for d in docs if cluster_scoped(d) != namespaced] for n, docs in files.items()}
    return {n: docs for n, docs in out.items() if docs}


def dump(path: Path, docs: list[dict], profile: str) -> str:
    import yaml  # PyYAML comes with the suite (daedalus depends on it)

    class _Dumper(yaml.SafeDumper):
        pass

    def _str(dumper, value: str):
        style = "|" if "\n" in value else None
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

    _Dumper.add_representer(str, _str)
    return HEADER.format(path=path, profile=profile) + yaml.dump_all(
        docs, Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=120,
        explicit_start=True)  # every document opens with ---, so concatenated files stay apart


def write(s: Set, profile: str, out: Path) -> dict[str, str]:
    """Render into `out`, replacing earlier renders' files (and only those). Returns the
    Secrets the manifests name."""
    r = Render(s, profile)
    files = r.files()
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.yaml"):
        if old.name not in files and old.read_text().startswith("# Rendered by `ergon render`"):
            old.unlink()
    for name, docs in files.items():
        (out / name).write_text(dump(s.path, docs, profile))
    return secret_names(s, r.chosen)
