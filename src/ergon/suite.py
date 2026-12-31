"""Turn a set into running children: tunnels, cabal, login and tokens, agents, registration.

Startup facts (read at each repo's main, 2026-10-30):
- cabal: `cbl daemon up` needs CABAL_MASTER_KEY (a Fernet key) and mints a one-shot login code
  each start; with CABAL_BOOTSTRAP_CODE=file it lands in $CABAL_HOME/bootstrap_code.
- `cbl login --code` saves the operator token to $CABAL_HOME/token; `cbl token mint-service`
  prints a token on stdout only; `cbl persona graduate` registers an agent's endpoint.
- daedalus reads host, port and auth from the bundle's a2a transport, with ${VAR} interpolation,
  so bundles take ergon's values from ERGON_* variables.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import EX_CONFIG, config, dispatch
from . import githooks
from .childenv import child_env
from .config import DEFAULT_DISPATCH_TIMEOUT_S, LOOPBACK, Agent, ConfigError, Set
from .fates import EFFORT_VAR, Fates
from .state import StateDir
from .supervisor import ChildFailed, ChildSpec, Supervisor, http_probe, tcp_probe

log = logging.getLogger(__name__)

ISSUER = "cabal-core"
CABAL_AUD = "cabal-core"  # a colleague pass is aimed at cabal itself, which re-mints per target
# daedalus refuses a bundle with no model id and has no model-free engine yet, so a model-free
# agent gets a model that can't answer: an OpenAI-style base on the discard port, where nothing
# listens. The agent starts and serves; a task that reaches the model fails at once with
# "connection refused". Replace with daedalus's scripted engine when it exists (docs/design.md §6b).
NO_MODEL_ID = "openai/ergon-no-model"
# The set's dispatch_timeout_s, kept in cabal's home so `ergon cbl` can pass it to cbl.
DISPATCH_TIMEOUT_FILE = "ergon-dispatch-timeout-s"
NO_MODEL_BASE = f"http://{LOOPBACK}:9/v1"
SSH = "/usr/bin/ssh"  # Apple's ssh is exempt from macOS Local Network privacy; uv's Python isn't


def tool(name: str) -> str:
    """A suite command from ergon's own environment first (uv tool install puts them together)."""
    sibling = Path(sys.executable).parent / name
    found = str(sibling) if sibling.exists() else shutil.which(name)
    if not found:
        raise ConfigError(f"'{name}' isn't installed next to ergon or on PATH")
    return found


def copy_claude_config(s: Set, state: StateDir) -> Path:
    """Create the set's Claude Code config dir and copy the set's files into it. The set's
    files win over what is there; everything else (the login, session history) is kept."""
    cfg = state.claude_config
    cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
    if s.claude_config:
        shutil.copytree(s.claude_config, cfg, dirs_exist_ok=True)
        log.debug("copied %s into %s", s.claude_config, cfg)
    cfg.chmod(0o700)  # after the copy, which gives cfg the set's directory mode
    return cfg


def claude_logged_in(cfg: Path) -> bool:
    """`claude auth status` exits 0 when the config dir has a login, 1 when it has none."""
    argv = [tool("claude"), "auth", "status"]
    # The agent's own environment, so an API key or token in the operator's shell can't
    # pass the check for a dir the agent couldn't use (PR 28 review).
    env = child_env((), {"CLAUDE_CONFIG_DIR": str(cfg)})
    try:
        r = subprocess.run(argv, check=False, env=env, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise ConfigError(f"`claude auth status` didn't answer in 30 s for {cfg}") from None
    log.debug("claude auth status in %s: %d", cfg, r.returncode)
    return r.returncode == 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        return s.getsockname()[1]


def fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def asks_colleagues(agent: Agent) -> bool:
    """Does the agent's bundle use daedalus's colleagues provider? Read literally: a
    `${VAR}` provider counts as no, so a pass is never minted on a guess."""
    tools = config.bundle_spec(agent.bundle, agent.name).get("tools") or {}
    return isinstance(tools, dict) and tools.get("provider") == "colleagues"


LEDGER_MODULE = "ergon.ledger_mcp"


def uses_ledger(agent: Agent) -> bool:
    """Does the agent's bundle declare the ledger MCP server (`tools.servers[].command`
    naming `ergon.ledger_mcp`, issue 48)? Read literally, like `asks_colleagues`: only a bundle
    that says so is handed the ledger's environment, because that environment holds the
    operator's cabal token."""
    tools = config.bundle_spec(agent.bundle, agent.name).get("tools") or {}
    servers = tools.get("servers") if isinstance(tools, dict) else None
    return any(isinstance(sv, dict) and isinstance(sv.get("command"), list) and LEDGER_MODULE in sv["command"]
               for sv in servers or [])


#: Where a metered claude-code agent's calls go after cabal's meter.
ANTHROPIC_API = "https://api.anthropic.com"


def toml_key(k: str) -> str:
    """A TOML key or table-name part, always quoted, written as `_toml_value` writes a string."""
    return _toml_value(k, "a TOML key")


def _toml_value(v: object, where: str) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (datetime.date, datetime.time)):  # datetime is a date
        return v.isoformat()  # RFC 3339, which is TOML's date and time syntax
    if isinstance(v, str):
        # A JSON string is a TOML basic string. json.dumps escapes quotes, backslashes and
        # the control characters below U+0020; DEL, which TOML also forbids raw, is escaped
        # here. Everything else is written as itself: ensure_ascii would write a character
        # past U+FFFF as a surrogate pair, which TOML refuses.
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x, where) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{toml_key(k)} = {_toml_value(x, where)}" for k, x in v.items()) + "}"
    raise ConfigError(f"{where}: can't write {type(v).__name__} values into cabal's identity.toml")


def toml_tables(name: str, table: dict, where: str = "[cabal.review]") -> str:
    """`table` as TOML under [name]: scalars and lists inline, sub-tables as [name."key"].
    Everything in it came from tomllib, so these are the only types it can hold."""
    head = [f"{toml_key(k)} = {_toml_value(v, where)}" for k, v in table.items() if not isinstance(v, dict)]
    out = f"\n[{name}]\n" + "".join(line + "\n" for line in head)
    for k, v in table.items():
        if isinstance(v, dict):
            out += toml_tables(f"{name}.{toml_key(k)}", v, where)
    return out


def identity_toml(s: Set, host: str, head: str, review: dict | None, groups: dict[str, list[str]],
                  meter: dict | None = None) -> str:
    """cabal's identity.toml for set `s`, listening on `host`. `ergon up` writes it with
    loopback; `ergon render` puts it in a ConfigMap with 0.0.0.0 (ergon render design)."""
    return (head + "[cabal]\n"
            f'host = "{host}"\nport = {s.cabal_port}\n'
            'operator_id = "ergon"\nbootstrap_code = "file"\ndata_dir = "data"\n'
            f"operator_token_ttl_seconds = {s.operator_token_ttl_s}\n"
            + (toml_tables("review", review) if review is not None else "")
            + (toml_tables("groups", groups) if groups else "")
            + (toml_tables("meter", meter, "[cabal] meter") if meter is not None else ""))


DISPATCH_SCRIPT = "fates-dispatch.sh"
CLEANUP_SCRIPT = "fates-cleanup.sh"


def fates_cleanup_command(prepare: object) -> list[str] | None:
    """The cleanup_command that matches a prepare_command running `fates-dispatch.sh
    --prepare-only`: the same argv prefix (an `env FATES_WORKSPACES=...`, so fates-cleanup.sh
    checks the same root), then fates-cleanup.sh from the same directory, then {workspace}
    (tenishai/agents issue 186). None when prepare isn't such a command, or the cleanup
    script isn't there; an argv naming a missing script would fail every cleanup."""
    if not isinstance(prepare, list) or not all(isinstance(a, str) for a in prepare):
        return None
    at = next((i for i, a in enumerate(prepare) if os.path.basename(a) == DISPATCH_SCRIPT), None)
    if at is None or "--prepare-only" not in prepare[at + 1:]:
        return None
    where = os.path.dirname(prepare[at])
    script = os.path.join(where, CLEANUP_SCRIPT) if where else CLEANUP_SCRIPT
    if not (Path(script).is_file() if where else shutil.which(script)):
        return None
    return [*prepare[:at], script, "{workspace}"]


def agent_audience(set_name: str, agent: str) -> str:
    return f"ergon-{set_name}-{agent}"


def judge_audience(set_name: str, agent: str) -> str:
    """What the model part of an agent with a runner accepts. cabal signs its own tasks for
    agent_audience, so only the runner's token gets through."""
    return f"judge:{agent_audience(set_name, agent)}"


class Suite:
    def __init__(self, s: Set, state: StateDir, sup: Supervisor, platform: str = sys.platform):
        self.s, self.state, self.sup, self.platform = s, state, sup, platform
        self.cabal_url = f"http://{LOOPBACK}:{s.cabal_port}"
        self.model_bases: dict[str, str] = {}

    # --- environment -------------------------------------------------------------------
    def cabal_env(self) -> dict[str, str]:
        return child_env((), {"CABAL_HOME": str(self.state.cabal_home), "CABAL_URL": self.cabal_url})

    def cbl(self, *args: str, timeout: float = 30) -> str:
        """Run cabal's CLI against this set. stdout is returned, never logged (it can be a token)."""
        argv = [tool("cbl"), *args]
        log.debug("cbl %s", args[0] if args else "")
        r = subprocess.run(argv, env=self.cabal_env(), capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise ChildFailed("cbl " + " ".join(args[:2]), f"failed with code {r.returncode}",
                              r.stderr.strip().splitlines()[-8:], r.returncode)
        return r.stdout

    # --- steps, in start order ---------------------------------------------------------
    def up(self) -> None:
        self.state.ensure()
        self.prepare_claude_config()
        self.start_tunnels()
        self.start_cabal()
        self.login()
        colleague = self.mint_colleague_tokens()
        for agent in self.s.agents:
            self.start_agent(agent, colleague.get(agent.name, ""))
        for agent in self.s.agents:
            self.cbl("persona", "graduate", agent.name, "--endpoint", f"http://{LOOPBACK}:{agent.port}",
                     "--audience", agent_audience(self.s.name, agent.name))
            log.info("%s registered with cabal", agent.name)

    def prepare_claude_config(self) -> None:
        """Give the set's Claude Code agents their own config dir, and refuse to start
        unless it is logged in: a worker without a login would fail its first task."""
        if not self.s.has_claude_code:
            return
        cfg = copy_claude_config(self.s, self.state)
        if not claude_logged_in(cfg):
            raise ConfigError(f"the Claude Code config dir {cfg} isn't logged in; "
                              f"run `ergon login {self.s.path}` once, then `ergon up` or `ergon run` again")
        log.info("Claude Code agents use %s", cfg)

    def start_tunnels(self) -> None:
        for src in self.s.models.values():
            if not src.api_base:
                continue
            if not src.tunnel or self.platform != "darwin":
                self.model_bases[src.name] = src.api_base
                continue
            far = urlsplit(src.api_base)
            if not far.hostname:
                raise ConfigError(f"[models.{src.name}] api_base {src.api_base!r} has no host")
            port = free_port()
            far_port = far.port or (443 if far.scheme == "https" else 80)
            extra = {k: os.environ[k] for k in ("SSH_AUTH_SOCK",) if k in os.environ}
            self.sup.start_ready(ChildSpec(
                f"tunnel-{src.name}",
                [SSH, "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                 "-o", "ServerAliveInterval=30", "-L", f"{LOOPBACK}:{port}:{far.hostname}:{far_port}", src.tunnel],
                child_env((), extra), port=port, ready=tcp_probe(port), ready_timeout=20))
            self.model_bases[src.name] = f"{far.scheme}://{LOOPBACK}:{port}{far.path}"

    def write_identity(self) -> Path:
        path = self.state.cabal_home / "identity.toml"
        path.write_text(identity_toml(
            self.s, LOOPBACK, "# Written by ergon for this set; rewritten on every `ergon up` and `ergon run`.\n",
            self.review_table() if self.s.cabal_review is not None else None, self.groups(),
            self.meter_table() if self.s.meter else None))
        return path

    def review_table(self) -> dict:
        """[cabal.review] as cabal's [review], plus the cleanup_command that matches a
        fates-dispatch.sh --prepare-only prepare_command when the set gives none (issue 55).
        Without one, cabal keeps every review's workspace, so `ergon up` and `ergon run` say so."""
        table = dict(self.s.cabal_review or {})
        prepare = table.get("prepare_command")
        if not prepare or "cleanup_command" in table:
            if prepare and not table.get("cleanup_command"):
                log.warning("[cabal.review] cleanup_command is empty, so cabal keeps every review's workspace")
            return table
        cleanup = fates_cleanup_command(prepare)
        if cleanup is None:
            log.warning("[cabal.review] sets prepare_command but no cleanup_command, and ergon can't "
                        "derive one (it needs %s --prepare-only with %s beside it), so cabal keeps "
                        "every review's workspace", DISPATCH_SCRIPT, CLEANUP_SCRIPT)
            return table
        table["cleanup_command"] = cleanup
        log.info("cabal's review cleanup_command is %s", cleanup[-2])
        return table

    # --- the token meter (tenishai/cabal issue 394) ------------------------------------
    def metered(self, agent: Agent) -> bool:
        """Whether this agent's model calls go through cabal's meter: a claude-code agent,
        or a litellm or pi agent with a model (config.load refused one with no api_base)."""
        return self.s.meter and (agent.engine == "claude-code" or agent.model is not None)

    def meter_key(self, agent: Agent) -> str:
        """The agent's meter key, kept in the secrets dir so it outlives a restart of cabal
        alone. cabal's identity.toml holds only its SHA-256."""
        name = f"meter-{agent.name}.key"
        key = self.state.read_secret(name)
        if not key:
            key = secrets.token_urlsafe(32)
            self.state.write_secret(name, key)
        return key

    def meter_upstream(self, agent: Agent) -> str:
        if agent.engine == "claude-code":
            return ANTHROPIC_API
        src = self.s.models[agent.model_source or ""]
        return self.model_bases.get(src.name) or src.api_base or ""

    def meter_base(self, agent: Agent) -> str:
        return f"{self.cabal_url}/meter/{self.meter_key(agent)}"

    def meter_table(self) -> dict:
        """cabal's [meter]: one entry per metered agent, with its key's hash and the base URL
        cabal forwards to. Needs model_bases, so it is built after start_tunnels."""
        table: dict = {"enabled": True}
        if self.s.meter_task_budget is not None:
            table["task_budget"] = self.s.meter_task_budget
        if self.s.meter_root_budget is not None:
            table["root_budget"] = self.s.meter_root_budget
        table["agents"] = {
            a.name: {"key_sha256": hashlib.sha256(self.meter_key(a).encode()).hexdigest(),
                     "upstream": self.meter_upstream(a)}
            for a in self.s.agents if self.metered(a)}
        log.info("cabal meters %s", ", ".join(table["agents"]) or "no agents")
        return table

    def groups(self) -> dict[str, list[str]]:
        """Each `group =` in the set file, as cabal's `[groups]` (tenishai/cabal issue 423):
        the group's agents in set-file order, which is the order cabal offers a group task."""
        out: dict[str, list[str]] = {}
        for agent in self.s.agents:
            if agent.group:
                out.setdefault(agent.group, []).append(agent.name)
        return out

    def review_token_env(self) -> dict[str, str]:
        """The review token for cabal's daemon, from the set's secrets dir. A named secret
        that is missing stops `ergon up` and `ergon run`: the watch loop would otherwise run and fail every poll."""
        name = self.s.github_token_secret
        if name is None:
            return {}
        token = self.state.read_secret(name)
        if not token:
            raise ConfigError(f"[cabal] github_token_secret: {self.state.secrets / name} is missing or empty")
        var = (self.s.cabal_review or {}).get("github_token_env", "CABAL_GITHUB_TOKEN")
        log.info("cabal's review token comes from secret %s, as %s", name, var)
        return {var: token}

    def start_cabal(self) -> None:
        key = self.state.read_secret("master.key")
        if key is None:
            key = fernet_key()
            self.state.write_secret("master.key", key)
            log.info("generated cabal's master key in %s", self.state.secrets)
        # A code from the previous run would read as this run's (architect 79311dc8f9708a2c).
        (self.state.cabal_home / "bootstrap_code").unlink(missing_ok=True)
        identity = self.write_identity()
        env = self.cabal_env() | self.review_token_env() | {"CABAL_MASTER_KEY": key, "CABAL_BOOTSTRAP_CODE": "file"}
        # cbl reads the same variable (cabal's dispatch_timeout.cli_dispatch_timeout), so
        # `ergon cbl` has to send it too; it knows only the set's name, so it is kept here.
        # An unset timeout gets 43200, for issue 48's run: cabal's 30 s would fail every detached task
        # (orphan: cabal issue 532).
        timeout = self.s.dispatch_timeout_s if self.s.dispatch_timeout_s is not None else DEFAULT_DISPATCH_TIMEOUT_S
        env["CABAL_DISPATCH_TIMEOUT_S"] = str(timeout)
        (self.state.cabal_home / DISPATCH_TIMEOUT_FILE).write_text(f"{timeout}\n")
        self.sup.start_ready(ChildSpec(
            "cabal", [tool("cbl"), "daemon", "up", "--host", LOOPBACK, "--port", str(self.s.cabal_port),
                      "--config", str(identity)],
            env, port=self.s.cabal_port, ready=http_probe(f"{self.cabal_url}/healthz"), ready_timeout=120))

    def login(self, timeout: float = 30) -> None:
        path = self.state.cabal_home / "bootstrap_code"
        deadline = time.monotonic() + timeout
        while not path.exists():
            if time.monotonic() > deadline:
                raise ChildFailed("cabal", f"wrote no login code to {path} within {timeout:.0f}s", [], EX_CONFIG)
            time.sleep(0.2)
        code = path.read_text().strip()
        self.cbl("login", "--code", code)
        if not (self.state.cabal_home / "token").exists():
            raise ChildFailed("cbl login", "succeeded but saved no token", [], 1)
        log.info("logged in to cabal as the operator")

    def _mint(self, *args: str) -> str:
        # Minted fresh on every `ergon up` or `ergon run`; 30 days (cabal's default) outlasts any set left running.
        out = self.cbl("token", "mint-service", *args, "--ttl-days", "30")
        token = out.strip().splitlines()[-1] if out.strip() else ""
        if token.count(".") != 2:
            raise ChildFailed("cbl token mint-service", "didn't print a JWT", [], 1)
        return token  # handed to the agent's environment only, never written to disk

    def mint_colleague_tokens(self) -> dict[str, str]:
        """A colleague pass for each agent whose bundle asks colleagues (`tools.provider:
        colleagues`): cabal's directory and dispatch to the other agents. Only those, because
        the pass sits in the agent's environment, where its Bash tool can read it and call
        cabal directly. The sub `agent:<name>` is what cabal's dispatch-pairs table matches,
        and an empty table lets every holder ask every other agent."""
        return {
            agent.name: self._mint("--sub", f"agent:{agent.name}", "--scope", "colleague", "--aud", CABAL_AUD)
            for agent in self.s.agents
            if asks_colleagues(agent)
        }

    def agent_env(self, agent: Agent, colleague: str = "") -> dict[str, str]:
        home = self.state.home(agent.name)
        home.mkdir(parents=True, exist_ok=True)
        extra = {
            "TECHNE_HOME": str(home),
            "ERGON_SET": self.s.name,
            "ERGON_AGENT": agent.name,
            "ERGON_GROUP": agent.group or "",
            "ERGON_A2A_PORT": str(agent.port),
            "ERGON_JWKS_URL": f"{self.cabal_url}/.well-known/jwks.json",
            "ERGON_ISSUER": ISSUER,
            "ERGON_AUDIENCE": agent_audience(self.s.name, agent.name),
            "ERGON_CABAL_URL": self.cabal_url,
            "ERGON_MODEL": NO_MODEL_ID,
            "ERGON_MODEL_API_BASE": NO_MODEL_BASE,
        }
        if self.s.limits:
            extra.update(self.s.limits.env(self.s.name))
        if agent.model:
            src = self.s.models[agent.model_source or ""]
            model_id = agent.model.split("/", 1)[1]
            base = self.model_bases.get(src.name)
            # An api_base means an OpenAI-compatible server; otherwise the source names litellm's provider.
            extra["ERGON_MODEL"] = f"openai/{model_id}" if base else agent.model
            extra["ERGON_MODEL_API_BASE"] = base or ""
            if src.key_file:
                try:
                    extra["ERGON_MODEL_KEY"] = src.key_file.read_text().strip()
                except OSError as e:
                    raise ConfigError(f"[models.{src.name}] key_file: {e}") from None
        # Always explicit: a tiers file can name an engine too, and daedalus refuses a tier
        # whose engine differs from the one it is told, so a litellm agent can't end up on
        # the operator's Claude Code login through its tiers file (PR 23 review).
        extra["DAEDALUS_ENGINE"] = agent.engine
        if agent.engine == "claude-code":
            # The set's own config dir and login, never the operator's (ergon issue 26), and
            # no API key (childenv.NEVER).
            extra["CLAUDE_CONFIG_DIR"] = str(self.state.claude_config)
            if agent.fate:
                extra[EFFORT_VAR] = (self.s.fates or Fates()).effort(agent.fate)
        if self.metered(agent):
            # Through cabal's meter, which forwards each call unchanged to the base
            # meter_upstream names. Claude Code keeps its own login; the meter never
            # touches the credential.
            var = "ANTHROPIC_BASE_URL" if agent.engine == "claude-code" else "ERGON_MODEL_API_BASE"
            extra[var] = self.meter_base(agent)
        if colleague:
            extra["ERGON_COLLEAGUE_TOKEN"] = colleague
        if agent.tiers:
            extra["DAEDALUS_TIERS"] = str(agent.tiers)
        if not agent.fate:
            # The repo's own commit checks on its commits, as on ours (ergon issue 61).
            extra.update(githooks.env(githooks.install(self.state.root / "git-hooks")))
        if dispatch.takes_dispatch(agent.bundle):
            # For a tool server of its own: an interpreter that can import ergon, and what it keeps.
            extra["ERGON_PYTHON"] = sys.executable
            if store := dispatch.load(agent.bundle, agent.name).store:
                extra["ERGON_STORE"] = str(self.state.store(store.name))
        extra.update(self.seat_env(agent))
        return child_env((), extra)

    def seat_env(self, agent: Agent) -> dict[str, str]:
        """Extra environment for one agent. `ergon up` gives none: the primus's ledger server
        stays inert there (its variables are unset, so it refuses to start). `ergon run` overrides this."""
        return {}

    def start_agent(self, agent: Agent, colleague: str = "") -> None:
        env, port, dispatched = self.agent_env(agent, colleague), agent.port, dispatch.takes_dispatch(agent.bundle)
        if dispatched:
            # The runner takes the agent's place with cabal; the model part moves behind it.
            port = free_port()
            env |= {"ERGON_A2A_PORT": str(port), "ERGON_AUDIENCE": judge_audience(self.s.name, agent.name)}
        self._start(agent, agent.name, [tool("daedalus"), "run", str(agent.bundle)], env, port)
        if dispatched:
            self._start(agent, config.runner_name(agent.name), [sys.executable, "-m", "ergon.runner", str(agent.bundle)],
                        self.runner_env(agent, port), agent.port)

    def _start(self, agent: Agent, name: str, argv: list[str], env: dict[str, str], port: int) -> None:
        self.sup.start_ready(ChildSpec(
            name, argv, env, port=port,
            ready=http_probe(f"http://{LOOPBACK}:{port}/.well-known/agent-card.json", ok=(200, 401)),
            ready_timeout=90, cwd=self.state.home(agent.name)))

    def runner_env(self, agent: Agent, judge_port: int) -> dict[str, str]:
        """The runner's environment (runner.py): the variables the agent's two scripts name, which
        the model part never gets, and a token only the model part accepts."""
        spec = dispatch.load(agent.bundle, agent.name)
        asked = {k: os.environ[k] for k in (*spec.prepare.env, *spec.collect.env) if k in os.environ}
        return child_env((), {
            **asked,
            "ERGON_SET": self.s.name,
            "ERGON_AGENT": agent.name,
            "ERGON_RUNNER_PORT": str(agent.port),
            "ERGON_JWKS_URL": f"{self.cabal_url}/.well-known/jwks.json",
            "ERGON_ISSUER": ISSUER,
            "ERGON_AUDIENCE": agent_audience(self.s.name, agent.name),
            "ERGON_WORK_DIR": str(self.state.work(agent.name)),
            "ERGON_JUDGE_URL": f"http://{LOOPBACK}:{judge_port}",
            "ERGON_JUDGE_TOKEN": self._mint("--sub", f"runner:{agent.name}", "--scope", "dispatch",
                                            "--aud", judge_audience(self.s.name, agent.name)),
        })
