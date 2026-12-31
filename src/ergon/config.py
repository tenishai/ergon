"""The set file: one runnable set of cabal and daedalus agents.

Everything binds to 127.0.0.1, so a set file has no host keys at all; naming one is an
error. An agent's bind address lives in its bundle, so loading a set also reads each
bundle's agent.yaml and refuses an a2a transport on any other host. Together they keep
every child off the LAN (daedalus issue 204). The one exception is a load with bind_all,
which `ergon fates --bind-all` uses for Fates rendered for their own Kubernetes pods
(`ergon render`); it accepts 0.0.0.0 and nothing else.
"""
from __future__ import annotations

import json
import logging
import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import dispatch
from .fates import (BUILTIN, BUNDLE_ARCHETYPES, DEFAULT_REPO, EFFORTS, RUNNER_POD_CLIENT, SEATS, Fates, archetype_dir,
                    bundle_dir, valid_tag)
from .schedule import DAYS, Schedule
from .state import StateDir

log = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({LOOPBACK, "localhost", "::1"})
# Claude Code's login files. A [claude_code] config dir holding one would replace the set's
# login on every `ergon up` or `ergon run`, so it is refused.
CLAUDE_LOGIN_FILES = (".credentials.json", ".claude.json")
# daedalus's engines (daedalus `--engine` / DAEDALUS_ENGINE). claude-code runs the agent on
# the set's own Claude Code config dir and login (ergon issues 22, 26); its model comes from
# the bundle. pi runs an agent on pi, the coder engine (daedalus engines/pi.py, from 0.17.0);
# a rendered wright runs on pi or claude-code.
ENGINES = ("litellm", "claude-code", "pi")


#: The operator login's default lifetime: 30 days, like the agents' tokens, which outlast any set
#: left running. cabal 0.4.0 ignored the key (and kept its hour); 0.5.0rc1 and later honour it.
OPERATOR_TOKEN_TTL_S = 30 * 24 * 3600
# What `ergon up` gives cabal when a set names no dispatch_timeout_s: cabal's own 30 s fails every
# detached task to an agent and leaves the agent running (orphan: cabal issue 532). 43200 is for
# the run of ergon issue 48 (see the comment there).
DEFAULT_DISPATCH_TIMEOUT_S = 43200.0
SCHEDULE_MIN_TTL_S = 8 * 24 * 3600  # a start can be up to 7 days out; cabal needs the login to outlive it
_SECRET_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")


class ConfigError(Exception):
    """The set file is wrong. ergon exits EX_CONFIG on it."""


@dataclass(frozen=True)
class ModelSource:
    name: str
    key_file: Path | None = None
    api_base: str | None = None
    tunnel: str | None = None  # user@host for /usr/bin/ssh -L (macOS Local Network privacy)


@dataclass(frozen=True)
class Agent:
    name: str
    bundle: Path
    port: int
    group: str | None = None
    model: str | None = None  # "<source>/<model id>", or None for a model-free agent
    engine: str = "litellm"
    tiers: Path | None = None  # DAEDALUS_TIERS: the file mapping fast|balanced|best to models
    fate: str | None = None  # a seat from [fates]'s pinned agents release (ergon issue 37)
    # A wright's git push key: a file in the set's secrets dir holding an SSH private key (a
    # deploy key until wrights have a bot account). Rendered seats only.
    ssh_key: str | None = None
    # The image the runner of an agent that takes dispatches uses in a rendered set, for one whose
    # scripts need tools [deploy] image doesn't have. Its model part always runs [deploy] image.
    image: str | None = None

    @property
    def model_source(self) -> str | None:
        return self.model.split("/", 1)[0] if self.model else None


@dataclass(frozen=True)
class Limits:
    """[limits]: what this set may use on a build host (ergon issue 38). Every agent's
    mash-run takes one of `runs` slots for the set and runs at `cpus` and `memory`, so the
    set's ceiling on a host is runs x cpus and runs x memory. One table applies to every
    host the set builds on."""
    runs: int
    cpus: float
    memory: str

    def env(self, set_name: str) -> dict[str, str]:
        """What mash-run reads (house-tools bin/mash-run): the set's slots and its per-run limit."""
        cpus = f"{self.cpus:g}"
        return {"MASH_RUN_SET": set_name, "MASH_SET_SLOTS": str(self.runs),
                "MASH_RUN_CPUS": cpus, "MASH_RUN_MEMORY": self.memory}


PROXY_IMAGE = "ghcr.io/stripe/smokescreen:v1.0.1"
PROXY_ALLOW = ("github.com", "api.github.com", "codeload.github.com")


@dataclass(frozen=True)
class Deploy:
    """[deploy]: how `ergon render` lays the set out on Kubernetes (ergon render design,
    step 3; wright_image, step 4). `ergon render` and `ergon apply` read it; `ergon up` ignores it."""
    image: str  # with a tag or digest; also the runner pods' image
    namespace: str  # default: the set's name
    storage: str = "5Gi"  # the set's one volume
    # Egress is denied by default; the internet is reached only through the set's Smokescreen
    # proxies. These hostnames are the GitHub proxy's list (k8s.Render.allowed_domains).
    proxy_image: str = PROXY_IMAGE
    proxy_allow: tuple[str, ...] = PROXY_ALLOW
    # The Kubernetes API server as the pod network sees it ("<ip>:<port>"), so a Fate can
    # create its runner pod under deny-by-default egress. Used with [fates] runner = "pod";
    # left out, `ergon render` and `ergon apply` read it from the cluster (issue 186), so a new
    # node address shows up as a rendered directory that apply refuses until you render again.
    # One address fits a single-server k3s; with several API endpoints some calls would be dropped.
    api_server: str | None = None
    # The image wright seats run (the -dev variant: toolchains and pi). Needed when a profile
    # renders a wright.
    wright_image: str | None = None


_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_IPV4 = re.compile(r"^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$")
_K8S_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_QUANTITY = re.compile(r"^[1-9][0-9]*(Mi|Gi|Ti)$")


def _check_image(image: str, where: str) -> None:
    if any(c.isspace() for c in image) or ":" not in image.rsplit("/", 1)[-1] and "@" not in image:
        raise ConfigError(f"{where} image must name a tag or digest, got {image!r}")


def _deploy(raw: dict, set_name: str) -> Deploy | None:
    table = raw.get("deploy")
    if table is None:
        return None
    where = "[deploy]"
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    known = {"image", "namespace", "storage", "proxy_image", "proxy_allow", "api_server", "wright_image"}
    unknown = set(table) - known
    if unknown:
        raise ConfigError(f"{where}: unknown key {min(unknown)!r}; known: {', '.join(sorted(known))}")
    # Required, with no default: the tag pins what runs. image.yml publishes
    # ghcr.io/tenishai/ergon under a vX.Y.Z tag, or under :main and the short sha when
    # run by hand on main; :main moves, so a set names a version or a sha.
    image = _req(table, "image", where)
    _check_image(image, where)
    namespace = _opt(table, "namespace", where) or set_name
    if not _K8S_NAME.match(namespace):
        raise ConfigError(f"{where} namespace must be a Kubernetes name (lowercase letters, digits, '-'), got {namespace!r}")
    storage = _opt(table, "storage", where) or "5Gi"
    if not _QUANTITY.match(storage):
        raise ConfigError(f"{where} storage must be like \"5Gi\", got {storage!r}")
    proxy_image = _opt(table, "proxy_image", where) or PROXY_IMAGE
    if any(c.isspace() for c in proxy_image) or ":" not in proxy_image.rsplit("/", 1)[-1] and "@" not in proxy_image:
        raise ConfigError(f"{where} proxy_image must name a tag or digest, got {proxy_image!r}")
    allow = table.get("proxy_allow", list(PROXY_ALLOW))
    if not isinstance(allow, list) or not all(isinstance(h, str) and _HOSTNAME.match(h) for h in allow):
        raise ConfigError(f"{where} proxy_allow must be a list of lowercase hostnames, got {allow!r}")
    api = _opt(table, "api_server", where)
    if api is not None:
        host, _, port = api.rpartition(":")
        if not _IPV4.match(host) or not port.isdigit() or not 0 < int(port) < 65536:
            raise ConfigError(f"{where} api_server must be \"<ipv4>:<port>\", got {api!r}")
    wright_image = _opt(table, "wright_image", where)
    if wright_image is not None and (any(c.isspace() for c in wright_image)
                                     or ":" not in wright_image.rsplit("/", 1)[-1] and "@" not in wright_image):
        raise ConfigError(f"{where} wright_image must name a tag or digest, got {wright_image!r}")
    return Deploy(image=image, namespace=namespace, storage=storage, proxy_image=proxy_image,
                  proxy_allow=tuple(allow), api_server=api, wright_image=wright_image)


_MEMORY = re.compile(r"^[1-9][0-9]*[bkmg]$")
_SET_SLOT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _limits(raw: dict, set_name: str) -> Limits | None:
    table = raw.get("limits")
    if table is None:
        return None
    unknown = set(table) - {"runs", "cpus", "memory"}
    if unknown:
        raise ConfigError(f"[limits]: unknown key {min(unknown)!r}; known: runs, cpus, memory")
    runs, cpus, memory = table.get("runs", 2), table.get("cpus", 4), table.get("memory", "16g")
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise ConfigError(f"[limits] runs must be a whole number, at least 1, got {runs!r}")
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not math.isfinite(cpus) or cpus <= 0:
        raise ConfigError(f"[limits] cpus must be a positive number, got {cpus!r}")
    if not isinstance(memory, str) or not _MEMORY.match(memory.lower()):
        raise ConfigError(f"[limits] memory must be a docker size like \"16g\", got {memory!r}")
    if not _SET_SLOT_NAME.match(set_name):
        raise ConfigError(f"[limits] needs a set name of lowercase letters, digits and -, got {set_name!r} "
                          "(mash-run names the set's slots after it)")
    return Limits(runs=runs, cpus=float(cpus), memory=memory.lower())


@dataclass(frozen=True)
class RunConfig:
    """[run]: how `ergon run` reaches a person when the primus asks a question (ergon issue 116).
    The commands are argv lists run with no shell; {run} {set} {id} {question} {for_whom} {deadline}
    are filled in each argument."""
    ask_command: tuple[str, ...] | None = None
    ask_fallback_command: tuple[str, ...] | None = None
    ask_deadline_h: float = 24.0
    ask_max_open: int = 5  # questions open at once in one run; past it, ask is refused (issue 126)


_RUN_KEYS = ("ask_command", "ask_fallback_command", "ask_deadline_h", "ask_max_open")


def _run_table(raw: dict) -> RunConfig:
    table = raw.get("run")
    if table is None:
        return RunConfig()
    if not isinstance(table, dict):
        raise ConfigError("[run] must be a table")
    unknown = set(table) - set(_RUN_KEYS)
    if unknown:
        raise ConfigError(f"[run]: unknown key {min(unknown)!r}; known: {', '.join(_RUN_KEYS)}")
    cmds = {}
    for key in ("ask_command", "ask_fallback_command"):
        value = table.get(key)
        if value is None:
            cmds[key] = None
        elif (not isinstance(value, list) or not value
              or not all(isinstance(a, str) and a for a in value)):
            raise ConfigError(f"[run] {key} must be a non-empty list of strings (an argv, run with no shell), got {value!r}")
        else:
            cmds[key] = tuple(value)
    hours = table.get("ask_deadline_h", 24)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise ConfigError(f"[run] ask_deadline_h must be a positive number of hours, got {hours!r}")
    max_open = table.get("ask_max_open", 5)
    if isinstance(max_open, bool) or not isinstance(max_open, int) or max_open < 1:
        raise ConfigError(f"[run] ask_max_open must be a whole number of at least 1, got {max_open!r}")
    return RunConfig(cmds["ask_command"], cmds["ask_fallback_command"], float(hours), max_open)


@dataclass(frozen=True)
class ServeConfig:
    """[serve]: what `ergon serve`'s write tools may do for this set (ergon issue 50). The limits
    are the server's, not the prompt's: a small chat model will sometimes misread a request."""
    # Repos (owner/name) whose PRs `request_review` may send to the Fates. Empty allows none.
    review_repos: tuple[str, ...] = ()
    # Reviews started through `ergon serve` that may be open at once, and per UTC day.
    max_open_reviews: int = 2
    max_reviews_per_day: int = 10
    # True when the set file has a [serve] table: `ergon render` then runs `ergon serve` beside
    # the set (design step 4), with token_secret, a file in the set's secrets dir, as its token.
    declared: bool = False
    token_secret: str | None = None
    # Sign-in through an OpenID Connect provider, for a rendered set (locally, the
    # ERGON_SERVE_OIDC_* variables do it). oidc_issuer is the provider as a browser reaches it,
    # oidc_internal_url the same provider as a Service in the cluster, oidc_secret a file in the
    # set's secrets dir with the client's secret, and public_url the Work page as a browser reaches it.
    oidc_issuer: str | None = None
    oidc_internal_url: str | None = None
    oidc_client_id: str = "ergon"
    oidc_secret: str | None = None
    oidc_audiences: tuple[str, ...] = ()
    public_url: str | None = None
    # Who `start_work` may send a task to (ergon issue 51): wright names, or group:<name> for a
    # group of wrights; a Fate, the primus or nemesis, or a group holding one, is refused. Empty allows none.
    work_targets: tuple[str, ...] = ()
    # The most tokens one task's budget may be (input + output, enforced by cabal's meter), and
    # how many tasks started through `ergon serve` may be open at once.
    max_work_budget: int = 200_000
    max_open_work: int = 2


_SERVE_KEYS = ("review_repos", "max_open_reviews", "max_reviews_per_day", "token_secret", "oidc_issuer",
               "oidc_internal_url", "oidc_client_id", "oidc_secret", "oidc_audiences", "public_url",
               "work_targets", "max_work_budget", "max_open_work")
_WORK_TARGET = re.compile(r"^(group:)?[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: http(s)://host[:port][/path]: no user or password, no query or fragment, a port from 1 to 65535.
_HTTP_URL = re.compile(r"https?://(?P<host>[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:(?P<port>\d{1,5}))?(/[^\s?#@]*)?")
_OWNER_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


def _serve_table(raw: dict) -> ServeConfig:
    table = raw.get("serve")
    if table is None:
        return ServeConfig()
    if not isinstance(table, dict):
        raise ConfigError("[serve] must be a table")
    unknown = set(table) - set(_SERVE_KEYS)
    if unknown:
        raise ConfigError(f"[serve]: unknown key {min(unknown)!r}; known: {', '.join(_SERVE_KEYS)}")
    repos = table.get("review_repos", [])
    if not isinstance(repos, list) or not all(isinstance(r, str) and _OWNER_REPO.match(r) for r in repos):
        raise ConfigError(f"[serve] review_repos must be a list of owner/name, got {repos!r}")
    caps = {}
    for key, default in (("max_open_reviews", 2), ("max_reviews_per_day", 10), ("max_work_budget", 200_000),
                         ("max_open_work", 2)):
        v = table.get(key, default)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ConfigError(f"[serve] {key} must be a whole number, 0 or more, got {v!r}")
        caps[key] = v
    token = table.get("token_secret")
    if token is not None and (not isinstance(token, str) or not _SECRET_NAME.match(token)):
        raise ConfigError(f"[serve] token_secret must name a file in the set's secrets dir, got {token!r}")
    urls = {}
    for key in ("oidc_issuer", "oidc_internal_url", "public_url"):
        v = table.get(key)
        m = _HTTP_URL.fullmatch(v) if isinstance(v, str) else None
        if v is not None and (m is None or (m["port"] is not None and not 1 <= int(m["port"]) <= 65535)):
            # The value isn't echoed: a URL can carry a password.
            raise ConfigError(f"[serve] {key} must be an http or https URL with no user, password, query or "
                              "fragment, and a port from 1 to 65535")
        urls[key] = v.rstrip("/") if v else None
    if urls["public_url"] is not None and not urls["public_url"].endswith("/work"):
        raise ConfigError("[serve] public_url must be the Work page's address, ending in /work "
                          "(the sign-in's callback is /work/auth/callback on it)")
    client_id = table.get("oidc_client_id", "ergon")
    if not isinstance(client_id, str) or not _SECRET_NAME.match(client_id):
        raise ConfigError(f"[serve] oidc_client_id must be a plain name, got {client_id!r}")
    oidc_secret = table.get("oidc_secret")
    if oidc_secret is not None and (not isinstance(oidc_secret, str) or not _SECRET_NAME.match(oidc_secret)):
        raise ConfigError(f"[serve] oidc_secret must name a file in the set's secrets dir, got {oidc_secret!r}")
    audiences = table.get("oidc_audiences", [])
    if not isinstance(audiences, list) or not all(isinstance(a, str) and _SECRET_NAME.match(a) for a in audiences):
        raise ConfigError(f"[serve] oidc_audiences must be a list of names, got {audiences!r}")
    oidc_keys = {"oidc_internal_url", "oidc_client_id", "oidc_secret", "oidc_audiences", "public_url"} & set(table)
    if urls["oidc_issuer"] is None and oidc_keys:
        raise ConfigError(f"[serve] {min(oidc_keys)} needs oidc_issuer")
    if urls["oidc_issuer"] is not None:
        missing = [k for k, v in (("oidc_secret", oidc_secret), ("public_url", urls["public_url"])) if not v]
        if missing:
            raise ConfigError(f"[serve] oidc_issuer also needs {' and '.join(missing)}")
    targets = table.get("work_targets", [])
    if not isinstance(targets, list) or not all(isinstance(x, str) and _WORK_TARGET.match(x) for x in targets):
        raise ConfigError(f"[serve] work_targets must be a list of agent names or group:<name>, got {targets!r}")
    return ServeConfig(tuple(sorted(set(repos))), caps["max_open_reviews"], caps["max_reviews_per_day"],
                       declared=True, token_secret=token, oidc_issuer=urls["oidc_issuer"],
                       oidc_internal_url=urls["oidc_internal_url"], oidc_client_id=client_id, oidc_secret=oidc_secret,
                       oidc_audiences=tuple(dict.fromkeys(audiences)), public_url=urls["public_url"],
                       work_targets=tuple(sorted(set(targets))), max_work_budget=caps["max_work_budget"],
                       max_open_work=caps["max_open_work"])


def is_wright(agent: Agent) -> bool:
    """An agent that takes work: not a Fate seat (its tasks come from cabal's review runs), not
    ergon's primus archetype (its work comes from `ergon run`), and not one that takes
    dispatches or its nemesis archetype, which changes no code. The one test for "a wright"."""
    return not (agent.fate or takes_dispatch(agent) or any(is_archetype(agent, n) for n in ("primus", "nemesis")))


def takes_dispatch(agent: Agent) -> bool:
    """Whether the agent is started with a target and options, through a runner (issue 150)."""
    return dispatch.takes_dispatch(Path(agent.bundle))


def runner_name(agent: str) -> str:
    """The name of an agent's runner among the set's children."""
    return f"{agent}-runner"


def check_dispatched(agents: tuple[Agent, ...], cabal_waits: float) -> None:
    """Each dispatch.yaml reads, and its steps fit in the time cabal waits for an answer."""
    names = {a.name for a in agents}
    for a in agents:
        if not takes_dispatch(a):
            continue
        where = f"[[agent]] {a.name}"
        if runner_name(a.name) in names:
            raise ConfigError(f"{where}: its runner is called {runner_name(a.name)}, so no agent can be")
        try:
            spec = dispatch.load(Path(a.bundle), a.name)
        except dispatch.Refused as e:
            raise ConfigError(f"{where}: {e}") from None
        longest = spec.prepare.timeout + spec.judge_timeout + spec.collect.timeout
        if longest + 60 > cabal_waits:
            raise ConfigError(f"{where}: its steps can take {longest}s, but cabal waits {cabal_waits:.0f}s; "
                              f"set [cabal] dispatch_timeout_s to {longest + 60} or more")


def is_archetype(agent: Agent, name: str) -> bool:
    """Whether the agent runs the bundle ergon ships under that name, however the set file gives it."""
    return Path(agent.bundle).resolve() == archetype_dir(name).resolve()


def check_work_targets(targets: tuple[str, ...], agents: tuple[Agent, ...]) -> None:
    """Each [serve] work_targets entry names a wright, or a group of wrights only (is_wright)."""
    wrights = {a.name for a in agents if is_wright(a)}
    groups: dict[str, set[str]] = {}
    for a in agents:
        if a.group:
            groups.setdefault(a.group, set()).add(a.name)
    for target in targets:
        group = target.removeprefix("group:")
        members = groups.get(group, set()) if target.startswith("group:") else {target}
        if not members or not members <= {a.name for a in agents}:
            raise ConfigError(f"[serve] work_targets: {target!r} isn't one of this set's agents or groups")
        if not members <= wrights:
            # A Fate's tasks come from cabal's review runs; chat asks for a review with request_review.
            raise ConfigError(f"[serve] work_targets: {target!r} is or holds a Fate seat, the primus or nemesis; "
                              "only wrights take work")


@dataclass(frozen=True)
class Set:
    name: str
    path: Path
    cabal_port: int
    agents: tuple[Agent, ...]
    models: dict[str, ModelSource] = field(default_factory=dict)
    # CABAL_DISPATCH_TIMEOUT_S: how long cabal waits on an agent's answer. cabal's own
    # default is 30 s, too short for an agent that works for hours (the setting is from ergon
    # issue 22). None means `ergon up` sends DEFAULT_DISPATCH_TIMEOUT_S (43200, for issue 48's run).
    dispatch_timeout_s: float | None = None
    # cabal's operator_token_ttl_seconds: how long the operator login `ergon up` or `ergon run` makes lasts.
    # cabal's own default is an hour, and its one-shot login code can't be reused, so a set left
    # idle for an hour lost `ergon cbl` until a restart (ergon issue 24).
    operator_token_ttl_s: int = OPERATOR_TOKEN_TTL_S
    # [claude_code] config: a directory of Claude Code files (CLAUDE.md, settings.json, hooks)
    # that `ergon up` and `ergon run` copy into the set's own config dir (ergon issue 26).
    claude_config: Path | None = None
    # [cabal.review]: cabal's review workflow config (cabal issue 399), written into the
    # set's identity.toml as [review] as given, plus a derived cleanup_command when its
    # prepare_command runs fates-dispatch.sh --prepare-only and it gives none (issue 55).
    # ergon checks only github_token_env; cabal accepts unknown keys, so a misspelt one is
    # silently ignored.
    cabal_review: dict | None = None
    # [cabal] github_token_secret: a file in the set's secrets dir whose contents reach
    # cabal's daemon as its review token (CABAL_GITHUB_TOKEN, or [cabal.review]
    # github_token_env when that names another variable).
    github_token_secret: str | None = None
    # [cabal] meter: route each agent's model calls through cabal's token meter
    # (tenishai/cabal issue 394). meter_task_budget and meter_root_budget become
    # cabal's [meter] task_budget and root_budget; unset, the meter only measures.
    meter: bool = False
    meter_task_budget: int | None = None
    meter_root_budget: int | None = None
    limits: Limits | None = None
    fates: Fates | None = None
    deploy: Deploy | None = None
    # [[schedule]]: recurring dispatches, kept booked in cabal while the set is up (issue 27).
    schedules: tuple[Schedule, ...] = ()
    # [run]: where a primus's questions go (issue 116, part 2).
    run: RunConfig = field(default_factory=RunConfig)
    # [serve]: the limits on `ergon serve`'s write tools (issue 50).
    serve: ServeConfig = field(default_factory=ServeConfig)

    def fate_seats(self) -> dict[str, str]:
        """Seat -> engine for each Fate agent."""
        return {a.fate: a.engine for a in self.agents if a.fate}

    @property
    def has_claude_code(self) -> bool:
        return any(a.engine == "claude-code" for a in self.agents)

    def ports(self) -> dict[str, int]:
        out = {"cabal": self.cabal_port}
        out.update({a.name: a.port for a in self.agents})
        return out


_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _records(table: dict, names: list[str], agents: dict[str, Agent], where: str) -> dict[str, dict]:
    """The dispatch record for each agent of a [[schedule]] with a target (issue 150)."""
    options = table.get("options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"{where}: options must be a table")
    out = {}
    for name in names:
        try:
            spec = dispatch.load(Path(agents[name].bundle), name)
            req = dispatch.request(spec, table["target"], options)
            out[name] = dispatch.from_record(spec, req.record()).record()  # as its runner will read it
        except dispatch.Refused as e:
            raise ConfigError(f"{where}: {e}") from None
    return out


def _schedules(raw: dict, base: Path, agents: dict[str, Agent]) -> tuple[Schedule, ...]:
    from datetime import time
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    entries = raw.get("schedule", [])
    if not isinstance(entries, list):
        raise ConfigError("schedule must be an array of tables ([[schedule]])")
    out: list[Schedule] = []
    for i, table in enumerate(entries):
        where = f"[[schedule]] #{i + 1}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        unknown = set(table) - {"name", "at", "days", "tz", "agents", "message", "message_file", "metadata", "notify",
                                "target", "options"}
        if unknown:
            raise ConfigError(f"{where}: unknown key {min(unknown)!r}")
        name = _req(table, "name", where)
        where = f"[[schedule]] {name}"
        if any(x.name == name for x in out):
            raise ConfigError(f"{where}: two schedules have this name")
        m = _HHMM.match(_req(table, "at", where))
        if not m:
            raise ConfigError(f"{where}: at must be HH:MM (24-hour), got {table['at']!r}")
        days = table.get("days", list(DAYS))
        if not isinstance(days, list) or not days or not all(isinstance(d, str) and d.lower() in DAYS for d in days):
            raise ConfigError(f"{where}: days must be a non-empty list of {', '.join(DAYS)}, got {days!r}")
        tz_name = _opt(table, "tz", where)
        try:
            tz = ZoneInfo(tz_name) if tz_name else None
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(f"{where}: tz {tz_name!r} isn't an IANA time zone") from None
        names = table.get("agents")
        if not isinstance(names, list) or not names or not all(isinstance(a, str) for a in names):
            raise ConfigError(f"{where}: agents must be a non-empty list of agent names")
        missing = sorted(set(names) - set(agents))
        if missing:
            raise ConfigError(f"{where}: no [[agent]] named {missing[0]!r}")
        notify = _opt(table, "notify", where)
        if notify is not None and notify.startswith("command:"):
            raise ConfigError(f"{where}: notify {notify!r}: the set file can't name a cabal notify command "
                              "(`ergon run` adds its own); name an agent")
        if notify is not None and notify not in agents:
            raise ConfigError(f"{where}: notify: no [[agent]] named {notify!r}")
        message, message_file = _opt(table, "message", where), _opt(table, "message_file", where)
        records: dict[str, dict] = {}
        if "target" in table:
            if message is not None or message_file is not None:
                raise ConfigError(f"{where}: give a target or a message, not both")
            records = _records(table, names, agents, where)
            message = f"dispatch: {table['target']}"  # for people; the runner reads the record
        elif dispatched := [a for a in names if takes_dispatch(agents[a])]:
            raise ConfigError(f"{where}: {dispatched[0]} takes a target, such as target = \"repo:owner/name\", not a message")
        elif "options" in table:
            raise ConfigError(f"{where}: options go with a target")
        if (message is None) == (message_file is None):
            raise ConfigError(f"{where}: give exactly one of message and message_file")
        if message_file is not None:
            path = (base / Path(message_file).expanduser()).resolve()
            try:
                message = path.read_text()
            except OSError as e:
                raise ConfigError(f"{where}: message_file {path}: {e.strerror}") from None
        if not (message or "").strip():
            raise ConfigError(f"{where}: the message is empty")
        metadata = table.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ConfigError(f"{where}: metadata must be a table")
        if dispatch.METADATA_KEY in metadata:
            raise ConfigError(f"{where}: metadata can't hold {dispatch.METADATA_KEY}; use target and options")
        try:
            json.dumps(metadata)
        except TypeError:
            raise ConfigError(f"{where}: metadata must hold JSON values (strings, numbers, booleans, "
                              "arrays, tables), not TOML dates or times") from None
        out.append(Schedule(name=name, at=time(int(m[1]), int(m[2])),
                            days=frozenset(DAYS.index(d.lower()) for d in days), tz=tz,
                            agents=tuple(names), message=str(message), metadata=tuple(sorted(metadata.items())), notify=notify,
                            records=tuple(records.items())))
    return tuple(out)


def _reject_hosts(table: dict, where: str) -> None:
    for key in table:
        if key in ("host", "bind", "address"):
            raise ConfigError(f"{where}: '{key}' isn't allowed; every child binds to {LOOPBACK}")


def _port(value, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1024 <= value <= 65535:
        raise ConfigError(f"{where}: port must be an integer from 1024 to 65535, got {value!r}")
    return value


def _opt(table: dict, key: str, where: str) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: '{key}' must be a non-empty string")
    return value


def _req(table: dict, key: str, where: str) -> str:
    value = _opt(table, key, where)
    if value is None:
        raise ConfigError(f"{where}: '{key}' is required")
    return value


def bundle_spec(bundle: Path, where: str) -> dict:
    try:
        import yaml  # PyYAML comes with the suite (daedalus depends on it)
    except ImportError:
        raise ConfigError(f"{where}: checking the bundle needs PyYAML, which installs with the suite") from None
    try:
        spec = yaml.safe_load((bundle / "agent.yaml").read_text()) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{where}: {bundle / 'agent.yaml'}: {e}") from None
    return spec if isinstance(spec, dict) else {}


#: The one non-loopback a2a host ergon renders: a seat's pod listening on its pod network,
#: behind a NetworkPolicy that admits only cabal (`ergon fates --bind-all`, `ergon render`).
BIND_ALL = "0.0.0.0"


def check_bundle_binds_loopback(bundle: Path, where: str, spec: dict | None = None, bind_all: bool = False) -> None:
    """daedalus binds an a2a transport to its `host` (default 127.0.0.1); only loopback passes,
    or 0.0.0.0 when `bind_all` (a Kubernetes render, never `ergon up`)."""
    spec = bundle_spec(bundle, where) if spec is None else spec
    for t in spec.get("transports") or []:
        if isinstance(t, dict) and t.get("kind") == "a2a":
            host = str(t.get("host", LOOPBACK))
            if host not in LOOPBACK_HOSTS and not (bind_all and host == BIND_ALL):
                raise ConfigError(f"{where}: its bundle's a2a transport binds {host!r}; "
                                  f"ergon runs every agent on {LOOPBACK} only")


def _bundle_config_dir(spec: dict) -> object:
    engine = spec.get("engine")
    cc = engine.get("claude_code") if isinstance(engine, dict) else None
    return cc.get("config_dir") if isinstance(cc, dict) else None


def _fates(raw: dict) -> Fates | None:
    table = raw.get("fates")
    if table is None:
        return None
    where = "[fates]"
    unknown = set(table) - {"agents", "repo", "python", "post", "models", "efforts", "runner"}
    if unknown:
        raise ConfigError(f"{where}: unknown key {min(unknown)!r}; known: agents, repo, python, post, models, "
                          "efforts, runner")
    tag = table.get("agents", BUILTIN)
    if not valid_tag(tag):
        raise ConfigError(f"{where} agents must be \"{BUILTIN}\" (ergon's own Fates) or a tenishai/agents "
                          f"release tag like \"v0.1.0\", got {tag!r}")
    if tag == BUILTIN and "repo" in table:
        raise ConfigError(f"{where} repo applies only with a release tag in agents; the built-in Fates aren't cloned")
    post = table.get("post", False)
    if not isinstance(post, bool):
        raise ConfigError(f"{where} post must be true or false, got {post!r}")
    models = table.get("models", {})
    if not isinstance(models, dict) or set(models) - set(SEATS) or not all(isinstance(v, str) for v in models.values()):
        raise ConfigError(f"{where} models must map {', '.join(SEATS)} to model ids")
    efforts = table.get("efforts", {})
    if not isinstance(efforts, dict) or set(efforts) - set(SEATS) or not all(v in EFFORTS for v in efforts.values()):
        raise ConfigError(f"{where} efforts must map {', '.join(SEATS)} to one of {', '.join(EFFORTS)}")
    runner = table.get("runner")
    runner_pod = runner == "pod"
    if runner_pod:
        runner = [RUNNER_POD_CLIENT]
    elif runner is not None and (not isinstance(runner, list) or not runner
                                 or not all(isinstance(a, str) and a for a in runner)):
        raise ConfigError(f'{where} runner must be "pod" or a non-empty list of strings (a command prefix)')
    elif runner is not None and any("}" in a for a in runner):
        # The prefix is rendered into each Fate's bundle as ${<SEAT>_RUNNER:-...}, and daedalus
        # ends that default at the first "}" (ergon issue 148).
        raise ConfigError(f'{where} runner: an argument can\'t contain "}}"')
    python = _opt(table, "python", where)
    return Fates(tag=tag, repo=_opt(table, "repo", where) or DEFAULT_REPO,
                 python=str(Path(python).expanduser()) if python else None, post=post,
                 models=tuple(sorted(models.items())), efforts=tuple(sorted(efforts.items())),
                 runner=tuple(runner) if runner else None,
                 runner_pod=runner_pod)


def _check_fate_models(agents: list[Agent], models: dict[str, ModelSource], fates: Fates) -> None:
    """A Fate off Claude Code runs the model [fates] models names, never the id in its `model`. Without an
    entry its bundle keeps a Claude model id, which litellm sends to Anthropic: every review then fails
    unless the seat has an Anthropic key, which only a source with no api_base can be (issue 100)."""
    named = dict(fates.models)
    for a in agents:
        if not a.fate or a.engine == "claude-code" or named.get(a.fate):
            continue
        src = models.get(a.model_source or "")
        if src is not None and not src.api_base:
            continue
        route = a.model.split("/", 1)[1] if a.model else "<model id>"
        raise ConfigError(f"[[agent]] {a.name}: it runs on engine = \"{a.engine}\", so [fates] models must name its model, such as "
                          f"models = {{ {a.fate} = \"openai/{route}\" }}. Without it the seat would call Anthropic with no key. "
                          f"To run it on your Claude login, set engine = \"claude-code\" "
                          "and remove model")


def load(path: str | Path, bind_all: bool = False) -> Set:
    path = Path(path).expanduser().resolve()
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"{path}: no such set file") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    log.debug("loading set file %s", path)
    base = path.parent

    name = _req(raw.get("set", {}), "name", "[set]")
    cabal = raw.get("cabal", {})
    _reject_hosts(cabal, "[cabal]")
    if "liminal" in raw:
        # ergon started a liminal per set until issue 80, and nothing in a set called it. An older
        # set file still loads: the table is read past, with one line saying so.
        log.warning("%s: [liminal] is ignored; ergon no longer starts liminal (issue 80)", path)

    models = {}
    for src, table in raw.get("models", {}).items():
        where = f"[models.{src}]"
        _reject_hosts(table, where)
        key_file = _opt(table, "key_file", where)
        models[src] = ModelSource(
            name=src,
            key_file=Path(key_file).expanduser() if key_file else None,
            api_base=_opt(table, "api_base", where),
            tunnel=_opt(table, "tunnel", where),
        )
        if models[src].tunnel and not models[src].api_base:
            raise ConfigError(f"{where}: 'tunnel' needs 'api_base' (the far end of the tunnel)")

    fates = _fates(raw)
    agents, seen = [], set()
    for i, table in enumerate(raw.get("agent", [])):
        where = f"[[agent]] #{i + 1}"
        _reject_hosts(table, where)
        aname = _req(table, "name", where)
        where = f"[[agent]] {aname}"
        if aname in seen or aname == "cabal":
            raise ConfigError(f"{where}: duplicate or reserved name")
        seen.add(aname)
        fate = _opt(table, "fate", where)
        archetype = _opt(table, "archetype", where)
        if archetype is not None:
            # One of ergon's own agents (src/ergon/archetypes/, issue 178): a Fate seat is the
            # same as `fate =`, and the others are bundles shipped in the package.
            if fate is not None or "bundle" in table:
                raise ConfigError(f"{where}: give one of archetype, fate or bundle")
            if archetype in SEATS:
                fate = archetype
            elif archetype not in BUNDLE_ARCHETYPES:
                raise ConfigError(f"{where}: archetype must be one of "
                                  f"{', '.join((*SEATS, *BUNDLE_ARCHETYPES))}, got {archetype!r}")
        if fate is not None:
            # Rendered by `ergon fates` into the set's state dir; `ergon up` and `ergon run` check it's there.
            if fates is None:
                fates = Fates()  # no [fates] table: ergon's built-in Fates, with every default
            if fate not in SEATS:
                raise ConfigError(f"{where}: fate must be one of {', '.join(SEATS)}, got {fate!r}")
            if "bundle" in table:
                raise ConfigError(f"{where}: give either fate or bundle, not both")
            bundle = bundle_dir(StateDir(name), fate)
        elif archetype is not None:
            bundle = archetype_dir(archetype)
        else:
            bundle = (base / _req(table, "bundle", where)).resolve()
        spec: dict = {}
        if fate is None or (bundle / "agent.yaml").is_file():
            if not (bundle / "agent.yaml").is_file():
                raise ConfigError(f"{where}: bundle {bundle} has no agent.yaml")
            spec = bundle_spec(bundle, where)
            check_bundle_binds_loopback(bundle, where, spec, bind_all=bind_all)
        model = _opt(table, "model", where)
        if model:
            src = model.split("/", 1)[0]
            if "/" not in model or src not in models:
                raise ConfigError(f"{where}: model {model!r} must be '<source>/<id>' with a [models.<source>] table")
        engine = _opt(table, "engine", where) or "litellm"
        if engine not in ENGINES:
            raise ConfigError(f"{where}: engine must be one of {', '.join(ENGINES)}, got {engine!r}")
        if engine == "claude-code" and _bundle_config_dir(spec):
            # daedalus puts it in the SDK env, which overrides ergon's CLAUDE_CONFIG_DIR, so
            # the set's dir, its login check and its files would all be bypassed (ergon issue 29).
            raise ConfigError(f"{where}: its bundle sets engine.claude_code.config_dir; a set's "
                              "claude-code agents share the set's own config dir, so remove it and "
                              "put the set's files under [claude_code] config")
        if engine == "claude-code" and model:
            raise ConfigError(f"{where}: a claude-code agent takes its model from its bundle "
                              "(engine.claude_code.model) or its tiers file, not 'model'")
        tiers = _opt(table, "tiers", where)
        tiers_path = (base / Path(tiers).expanduser()).resolve() if tiers else None
        if tiers_path and not tiers_path.is_file():
            raise ConfigError(f"{where}: tiers file {tiers_path} doesn't exist")
        ssh_key = _opt(table, "ssh_key", where)
        if ssh_key is not None:
            if fate is not None:
                raise ConfigError(f"{where}: ssh_key is for wrights; a Fate doesn't push")
            if not _SECRET_NAME.match(ssh_key):
                raise ConfigError(f"{where}: ssh_key must name a file in the set's secrets dir "
                                  f"(letters, digits, '.', '_', '-', not starting with '.'), got {ssh_key!r}")
        image = _opt(table, "image", where)
        if image is not None:
            if not dispatch.takes_dispatch(Path(bundle)):
                raise ConfigError(f"{where}: image is for an agent that takes dispatches (one with a dispatch.yaml)")
            _check_image(image, f"{where}:")
        agents.append(Agent(aname, bundle, _port(table.get("port"), where), _opt(table, "group", where), model,
                            engine, tiers_path, fate, ssh_key, image))

    if not agents:
        raise ConfigError(f"{path}: a set needs at least one [[agent]]")
    timeout = cabal.get("dispatch_timeout_s")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                or not 0 < timeout < float("inf")):
        raise ConfigError(f"[cabal] dispatch_timeout_s must be a positive number of seconds, got {timeout!r}")
    ttl = cabal.get("operator_token_ttl_s", OPERATOR_TOKEN_TTL_S)
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 60:
        raise ConfigError(f"[cabal] operator_token_ttl_s must be a whole number of seconds, at least 60, got {ttl!r}")
    review = cabal.get("review")
    if review is not None and not isinstance(review, dict):
        raise ConfigError(f"[cabal] review must be a table ([cabal.review]), got {review!r}")
    token_env = (review or {}).get("github_token_env")
    if token_env is not None and (not isinstance(token_env, str) or not token_env.isidentifier()):
        raise ConfigError(f"[cabal.review] github_token_env must name an environment variable, got {token_env!r}")
    secret = cabal.get("github_token_secret")
    if secret is not None and (not isinstance(secret, str) or not _SECRET_NAME.match(secret)):
        raise ConfigError("[cabal] github_token_secret must name a file in the set's secrets dir "
                          f"(letters, digits, '.', '_', '-', not starting with '.'), got {secret!r}")
    meter = cabal.get("meter", False)
    if not isinstance(meter, bool):
        raise ConfigError(f"[cabal] meter must be true or false, got {meter!r}")
    budgets = {}
    for key in ("meter_task_budget", "meter_root_budget"):
        v = cabal.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v <= 0):
            raise ConfigError(f"[cabal] {key} must be a positive whole number of tokens, got {v!r}")
        if v is not None and not meter:
            raise ConfigError(f"[cabal] {key} needs meter = true")
        budgets[key] = v
    if budgets["meter_root_budget"] is not None and budgets["meter_task_budget"] is None:
        raise ConfigError("[cabal] meter_root_budget needs meter_task_budget")
    if meter:
        for a in agents:
            # The meter forwards to a base URL it is told. A litellm or pi agent whose
            # source has no api_base leaves the URL to its engine, so the meter can't know it.
            if a.engine != "claude-code" and a.model and not models[a.model_source or ""].api_base:
                raise ConfigError(f"[cabal] meter = true, but agent {a.name!r} uses [models.{a.model_source}], "
                                  "which has no api_base; the meter can only forward to a known base URL")
    cc = raw.get("claude_code", {})
    unknown = set(cc) - {"config"}
    if unknown:
        raise ConfigError(f"[claude_code]: unknown key {min(unknown)!r}; known: config")
    cc_config = _opt(cc, "config", "[claude_code]")
    cc_path = (base / Path(cc_config).expanduser()).resolve() if cc_config else None
    if cc_path and not cc_path.is_dir():
        raise ConfigError(f"[claude_code] config: {cc_path} isn't a directory")
    for f in CLAUDE_LOGIN_FILES:
        if cc_path and (cc_path / f).exists():
            raise ConfigError(f"[claude_code] config: {cc_path / f} is a login file; `ergon login` makes "
                              "the set's login, so a config dir mustn't carry one")
    if fates:
        _check_fate_models(agents, models, fates)
    kinds = (review or {}).get("seat_kinds") or {}
    if fates and not fates.post and isinstance(kinds, dict) and kinds.get("prudence") == "github_review":
        # cabal would wait for a GitHub review that post = false never writes, fail the round
        # and pay for a second Prudence run first (ergon issue 68).
        raise ConfigError('[fates] post = false, but [cabal.review] seat_kinds gives prudence "github_review", '
                          'which passes only on a posted review; use "reply_review" (her verdict from her reply)')
    s = Set(
        name=name,
        path=path,
        cabal_port=_port(cabal.get("port", 7400), "[cabal]"),
        agents=tuple(agents),
        models=models,
        dispatch_timeout_s=float(timeout) if timeout is not None else None,
        operator_token_ttl_s=ttl,
        claude_config=cc_path,
        cabal_review=review,
        github_token_secret=secret,
        meter=meter,
        meter_task_budget=budgets["meter_task_budget"],
        meter_root_budget=budgets["meter_root_budget"],
        limits=_limits(raw, name),
        fates=fates,
        deploy=_deploy(raw, name),
        schedules=_schedules(raw, base, {a.name: a for a in agents}),
        run=_run_table(raw),
        serve=_serve_table(raw),
    )
    if s.schedules and s.operator_token_ttl_s < SCHEDULE_MIN_TTL_S:
        # cabal refuses a not-before after the caller's token expires, and ergon books
        # with the operator login `ergon up` or `ergon run` made; a start up to a week out needs it to last.
        raise ConfigError(f"[[schedule]] needs [cabal] operator_token_ttl_s of at least {SCHEDULE_MIN_TTL_S} "
                          f"(8 days): a start can be a week away, and cabal refuses one after the login "
                          f"expires; got {s.operator_token_ttl_s}")
    check_dispatched(s.agents, DEFAULT_DISPATCH_TIMEOUT_S if s.dispatch_timeout_s is None else s.dispatch_timeout_s)
    check_work_targets(s.serve.work_targets, s.agents)
    if cc_path and not s.has_claude_code:
        raise ConfigError(f"{path}: [claude_code] config is set but no agent has engine = \"claude-code\"")
    ports = s.ports()
    if len(set(ports.values())) != len(ports):
        raise ConfigError(f"{path}: two children share a port: {ports}")
    return s


# --- the brief of `ergon run` (issue 48) -----------------------------------------------

BRIEF_FENCE = "+++"
_BRIEF_KEYS = frozenset({"agent", "budget", "done"})
_DONE_KEYS = frozenset({"repo", "check", "env"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(frozen=True)
class Brief:
    """A brief: a TOML front-matter block between `+++` lines, then the task text.

        +++
        agent = "wright-secundus"
        budget = 2000000
        [done]
        repo = "~/work/project"
        check = "make test"
        env = ["DATABASE_URL"]           # optional: variables the check needs beyond the base set
        +++
        The task, in plain text...

    `check` is kept exactly as written (no strip, no rewrap): the run record stores that
    text, and "done" may run only it. The check runs with the base environment only (childenv); `env`
    names the operator's variables it may also see (issue 123)."""

    agent: str
    budget: int
    done_repo: Path
    done_check: str
    body: str
    sha256: str  # of the whole file, as read
    text: str = ""  # the whole file, as read: what the primus's `brief` tool shows (ergon issue 96)
    done_env: tuple[str, ...] = ()  # [done] env: variable names passed to the check


def parse_brief(raw: bytes, where: str = "brief") -> Brief:
    import hashlib

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"{where}: not UTF-8 ({e})") from None
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != BRIEF_FENCE:
        raise ConfigError(f"{where}: must start with a `{BRIEF_FENCE}` line opening its TOML header")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == BRIEF_FENCE), None)
    if end is None:
        raise ConfigError(f"{where}: the header has no closing `{BRIEF_FENCE}` line")
    try:
        head = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{where}: header isn't valid TOML: {e}") from None
    body = "\n".join(lines[end + 1:]).strip("\n")
    if unknown := sorted(set(head) - _BRIEF_KEYS):
        raise ConfigError(f"{where}: unknown header key(s) {', '.join(unknown)}")
    agent, budget, done = head.get("agent"), head.get("budget"), head.get("done")
    if not isinstance(agent, str) or not agent:
        raise ConfigError(f"{where}: `agent` must be the name of an agent of the set")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ConfigError(f"{where}: `budget` must be a positive integer (tokens)")
    if not isinstance(done, dict):
        raise ConfigError(f"{where}: needs a [done] table with `repo` and `check`")
    if unknown := sorted(set(done) - _DONE_KEYS):
        raise ConfigError(f"{where}: unknown [done] key(s) {', '.join(unknown)}")
    repo, check = done.get("repo"), done.get("check")
    if not isinstance(repo, str) or not repo:
        raise ConfigError(f"{where}: `done.repo` must be a path")
    if not isinstance(check, str) or not check.strip():
        raise ConfigError(f"{where}: `done.check` must be command text; a run with no check can't be done")
    env = done.get("env", [])
    if not isinstance(env, list) or not all(isinstance(n, str) and _ENV_NAME.match(n) for n in env):
        raise ConfigError(f"{where}: `done.env` must be a list of environment variable names")
    if not body.strip():
        raise ConfigError(f"{where}: the brief has no body after the header")
    return Brief(agent, budget, Path(repo).expanduser(), check, body, hashlib.sha256(raw).hexdigest(), text,
                 tuple(env))


def load_brief(path: Path) -> Brief:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror or e}") from None
    return parse_brief(raw, str(path))
