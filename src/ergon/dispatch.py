"""One way to start any agent: an agent, a target and options (ergon issue 150).

An agent that takes dispatches has a `dispatch.yaml` in its folder. This is ergon's file: daedalus
never reads it, and agent.yaml says nothing about dispatch.

    targets: [repo, set]
    options:
      full: {type: boolean, default: false, help: Scan everything again}
    prepare: {run: scripts/prepare, timeout: 5400, env: [GH_TOKEN], hosts: [semgrep.dev]}
    judge: {timeout: 3600}
    collect: {run: scripts/collect, timeout: 60}
    store: {name: scans, config: scans.toml}

`prepare` builds what the job needs and writes the brief; `collect` reads what the agent did and
writes the result. Neither uses a model. Both run with one argument, a JSON file, and with the
workspace as their working directory. ERGON_PYTHON is an interpreter that can import ergon.

- prepare gets `{v, agent, target, options, workspace}` and leaves `brief.md` in the workspace.
  Exit 0 means there is something to judge, 3 that there isn't, anything else that it failed.
- collect gets the same plus `outcome`, `reply` (a file, or "" when no model ran) and `out`, the file
  to write its part of the result to: `{commit, verdict, findings, evidence, not_checked, complete}`.

`store` is a folder in the set's state dir that the agent keeps between dispatches; the scripts and the
model part can both write it, and the model part is told where it is (ERGON_STORE). `config` is a file
in it that a person writes. `hosts` are the sites prepare reaches besides GitHub: in a rendered set the
runner's proxy allows those and `[deploy] proxy_allow` (k8s.py); `ergon up` doesn't restrict it. A
script given GH_TOKEN can also clone with it: git asks gh, which reads it (GIT_ASKS_GH).

Everything that differs between agents belongs in their folders. No agent is named here, and a
test keeps it so.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .childenv import NEVER, child_env
from .state import OWN

log = logging.getLogger(__name__)

VERSION = 1
FILE = "dispatch.yaml"
#: The task metadata key a dispatch travels under. cabal passes on keys that aren't `cabal_*`.
METADATA_KEY = "ergon_dispatch"
#: The key the result comes back under.
RESULT_KEY = "ergon_result"
WORKSPACE_PREFIX = "ergon-work-"
#: Shorter than the supervisor's own grace, so a runner told to stop can stop its script first.
SCRIPT_GRACE_S = 5.0
_POLL_S = 0.2
NOTHING_TO_JUDGE = 3
MAX_TIMEOUT_S = 24 * 3600

_REPO = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/(?!\.\.?(?![A-Za-z0-9_.-]))[A-Za-z0-9_.-]+"
_SHA = r"[0-9a-f]{7,40}"
TARGETS = {
    "pr": re.compile(rf"{_REPO}#[1-9][0-9]*(@{_SHA})?"),
    "commit": re.compile(rf"{_REPO}@{_SHA}"),
    "repo": re.compile(_REPO),
    "set": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*"),
    "path": re.compile(r"/[^\x00-\x1f]*"),
}
OUTCOMES = ("done", "nothing_to_judge", "incomplete", "refused", "prepare_failed", "judge_failed", "collect_failed")
SEVERITIES = ("critical", "high", "medium", "low", "unknown")
_NAME = re.compile(r"[a-z][a-z0-9_-]*")
_HOST = re.compile(r"(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ID = re.compile(r"[A-Za-z0-9_.:/#-]{1,200}")
_WORD = re.compile(r"[A-Za-z0-9_-]{1,40}")


class Refused(Exception):
    """The agent doesn't take this dispatch, or its dispatch.yaml is wrong. Nothing has run."""


class StepFailed(Exception):
    """A script failed, ran out of time or left something unusable."""


class Canceled(Exception):
    """Whoever asked for the dispatch, or a shutdown, stopped it."""


# -- dispatch.yaml ---------------------------------------------------------------------

@dataclass(frozen=True)
class Option:
    type: str
    default: Any
    min: int | None = None
    max: int | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    def check(self, name: str, value: Any) -> Any:
        if self.type == "boolean":
            if not isinstance(value, bool):
                raise Refused(f"option {name} must be true or false, got {value!r}")
        elif self.type == "integer":
            if not _is_int(value):
                raise Refused(f"option {name} must be a whole number, got {value!r}")
            if (self.min is not None and value < self.min) or (self.max is not None and value > self.max):
                raise Refused(f"option {name} is {value}; it must be {_range(self.min, self.max)}")
        elif not isinstance(value, str) or value not in self.choices:
            raise Refused(f"option {name} must be one of {', '.join(self.choices)}, got {value!r}")
        return value

    def parse(self, name: str, text: str) -> Any:
        """The value a person typed after `name=`."""
        value: Any = text
        if self.type == "boolean":
            value = {"true": True, "false": False}.get(text, text)
        elif self.type == "integer" and re.fullmatch(r"-?[0-9]{1,18}", text):
            value = int(text)
        return self.check(name, value)


@dataclass(frozen=True)
class Script:
    path: Path
    timeout: int
    env: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Store:
    """The folder an agent keeps between dispatches, in the set's state dir."""
    name: str
    config: str = ""


@dataclass(frozen=True)
class Spec:
    """What one agent accepts, and how its work is prepared and read."""
    agent: str
    targets: tuple[str, ...]
    options: Mapping[str, Option]
    prepare: Script
    judge_timeout: int
    collect: Script
    store: Store | None = None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _range(low: int | None, high: int | None) -> str:
    if low is not None and high is not None:
        return f"from {low} to {high}"
    return f"at least {low}" if low is not None else f"at most {high}"


def _table(value: Any, where: str, allowed: Iterable[str], required: Iterable[str] = ()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Refused(f"{where} must be a table")
    if unknown := [k for k in value if k not in set(allowed)]:
        raise Refused(f"{where}: unknown key {unknown[0]!r}")
    if missing := [k for k in required if k not in value]:
        raise Refused(f"{where}: {missing[0]} is missing")
    return value


def _timeout(value: Any, where: str) -> int:
    if not _is_int(value) or not 0 < value <= MAX_TIMEOUT_S:
        raise Refused(f"{where}: timeout must be whole seconds, from 1 to {MAX_TIMEOUT_S}")
    return value


def _option(name: Any, raw: Any, where: str) -> Option:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise Refused(f"{where}: {name!r} isn't an option name (lower-case letters, digits, - and _)")
    where = f"{where}: option {name}"
    kind = raw.get("type") if isinstance(raw, dict) else None
    extra = {"boolean": (), "integer": ("min", "max"), "choice": ("choices",)}
    if not isinstance(kind, str) or kind not in extra:
        # No free text: it would reach the brief, where it could give the agent instructions.
        raise Refused(f"{where}: type must be boolean, integer or choice")
    # Every option has a default, so a schedule or a label needn't name any.
    t = _table(raw, where, ("type", "default", "help", *extra[kind]), ("default",))
    if any(k in t and not _is_int(t[k]) for k in ("min", "max")):
        raise Refused(f"{where}: min and max must be whole numbers")
    choices = t.get("choices", [])
    if kind == "choice" and (not isinstance(choices, list) or not choices
                             or not all(isinstance(c, str) and _WORD.fullmatch(c) for c in choices)):
        raise Refused(f"{where}: choices must be a list of single words")
    opt = Option(kind, t["default"], t.get("min"), t.get("max"), tuple(choices), str(t.get("help", "")))
    opt.check(name, opt.default)
    return opt


def _script(folder: Path, raw: Any, where: str, *more: str) -> Script:
    t = _table(raw, where, ("run", "timeout", "env", *more), ("run", "timeout"))
    if not isinstance(t["run"], str) or not t["run"]:
        raise Refused(f"{where}: run must name a script in the agent's folder")
    path = (folder / t["run"]).resolve()
    if not path.is_relative_to(folder):
        raise Refused(f"{where}: {t['run']} is outside the agent's folder")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Refused(f"{where}: {t['run']} isn't an executable file")
    env = t.get("env", [])
    if not isinstance(env, list) or not all(isinstance(e, str) and _ENV_NAME.fullmatch(e) for e in env):
        raise Refused(f"{where}: env must be a list of variable names")
    if model_keys := [e for e in env if e in NEVER]:
        raise Refused(f"{where}: {model_keys[0]} is a model's key, and this script uses no model")
    hosts = t.get("hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) and _HOST.fullmatch(h) for h in hosts):
        raise Refused(f"{where}: hosts must be a list of host names, such as semgrep.dev")
    return Script(path, _timeout(t["timeout"], where), tuple(env), tuple(hosts))


def _store(raw: Any, where: str) -> Store:
    t = _table(raw, where, ("name", "config"), ("name",))
    name, config = t["name"], t.get("config", "")
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in OWN:
        raise Refused(f"{where}: name must be lower-case letters, digits, - and _, and not one of ergon's own "
                      f"folders ({', '.join(OWN)}), got {name!r}")
    if not isinstance(config, str) or (config and not _FILE_NAME.fullmatch(config)):
        raise Refused(f"{where}: config must be a file name, got {config!r}")
    return Store(name, config)


def takes_dispatch(folder: Path) -> bool:
    return (folder / FILE).is_file()


def load(folder: Path, agent: str = "") -> Spec:
    """The dispatch.yaml in an agent's folder. `agent` is its name, by default the folder's."""
    import yaml
    folder = folder.expanduser().resolve()
    agent, file = agent or folder.name, folder / FILE
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Refused(f"{agent} takes no dispatches: there is no {file}") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise Refused(f"{file} can't be read: {e}") from None
    keys = ("targets", "options", "prepare", "judge", "collect", "store")
    t = _table(raw, str(file), keys, ("targets", "prepare", "judge", "collect"))
    targets = t["targets"]
    if not isinstance(targets, list) or not targets or not all(isinstance(k, str) and k in TARGETS for k in targets):
        raise Refused(f"{file}: targets must be a list of {', '.join(TARGETS)}")
    options = _table(t.get("options", {}), f"{file}: options", t.get("options") or ())
    judge = _table(t["judge"], f"{file}: judge", ("timeout",), ("timeout",))
    return Spec(agent, tuple(targets), {k: _option(k, v, str(file)) for k, v in options.items()},
                _script(folder, t["prepare"], f"{file}: prepare", "hosts"), _timeout(judge["timeout"], f"{file}: judge"),
                _script(folder, t["collect"], f"{file}: collect"),
                _store(t["store"], f"{file}: store") if "store" in t else None)


# -- the request -----------------------------------------------------------------------

@dataclass(frozen=True)
class Request:
    """An agent, a target and its options, checked against what the agent accepts."""
    agent: str
    target: str
    options: Mapping[str, Any]

    def record(self) -> dict[str, Any]:
        """The value of METADATA_KEY. Who asked isn't in it: a caller could write anything there."""
        return {"v": VERSION, "agent": self.agent, "target": self.target, "options": dict(self.options)}


def request(spec: Spec, target: str, options: Mapping[str, Any]) -> Request:
    kind, _, rest = target.partition(":") if isinstance(target, str) else ("", "", "")
    if kind not in TARGETS or not TARGETS[kind].fullmatch(rest):
        raise Refused(f"{target!r} isn't a target: use pr:owner/repo#1, commit:owner/repo@sha, repo:owner/repo, "
                      "set:name or path:/dir")
    if kind not in spec.targets:
        raise Refused(f"{spec.agent} doesn't take a {kind} target; it takes {', '.join(spec.targets)}")
    if unknown := [k for k in options if k not in spec.options]:
        raise Refused(f"{spec.agent} has no option {unknown[0]!r}; it has {', '.join(spec.options) or 'none'}")
    return Request(spec.agent, target, {k: o.check(k, options.get(k, o.default)) for k, o in spec.options.items()})


def from_words(spec: Spec, target: str, words: Iterable[str]) -> Request:
    """A request as typed: each option as `name=value`. A relative path target starts here."""
    if target.startswith("path:"):
        target = f"path:{Path(target[5:]).expanduser().resolve()}"
    options: dict[str, Any] = {}
    for word in words:
        name, eq, text = word.partition("=")
        if not eq:
            raise Refused(f"option {word!r} must be name=value")
        if name in options:
            raise Refused(f"option {name} is given twice")
        # request() names an option the agent doesn't have.
        options[name] = spec.options[name].parse(name, text) if name in spec.options else text
    return request(spec, target, options)


def from_record(spec: Spec, raw: Any) -> Request:
    """A request that came with a task. A `path` target is refused: only a person on this machine
    may point an agent at a folder on it."""
    t = _table(raw, METADATA_KEY, ("v", "agent", "target", "options"), ("v", "agent", "target"))
    if not _is_int(t["v"]) or t["v"] != VERSION:
        raise Refused(f"{METADATA_KEY}: v is {t['v']!r}; this ergon reads {VERSION}")
    if t["agent"] != spec.agent:
        raise Refused(f"{METADATA_KEY}: this is for {t['agent']!r}, not {spec.agent}")
    options = t.get("options", {})
    if not isinstance(options, dict):
        raise Refused(f"{METADATA_KEY}: options must be a table")
    req = request(spec, t["target"], options)
    if req.target.startswith("path:"):
        raise Refused("a path target can only be given on the command line")
    return req


# -- the two scripts -------------------------------------------------------------------

#: git doesn't read GH_TOKEN; gh does. The empty helper first drops any the machine has, so git doesn't ask
#: one of those before gh.
GIT_ASKS_GH = {"GIT_CONFIG_COUNT": "2",
               "GIT_CONFIG_KEY_0": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_0": "",
               "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
               "GIT_CONFIG_VALUE_1": "!gh auth git-credential"}


def _run(script: Script, arg: dict[str, Any], workspace: Path, stop: threading.Event | None = None) -> int:
    """Run one script to its end and return its exit code. Its output goes to our stderr. Nothing it
    started outlives it, whether it finished, ran out of time, or `stop` was set (Canceled)."""
    from .supervisor import stop_group  # here, because the supervisor reads the set file and that reads us
    given_env = {k: os.environ[k] for k in script.env if k in os.environ}
    env = child_env((), {**(GIT_ASKS_GH if given_env.get("GH_TOKEN") else {}), **given_env,
                         "ERGON_PYTHON": sys.executable})
    stop = stop or threading.Event()
    with tempfile.TemporaryDirectory(prefix="ergon-dispatch-") as tmp:
        given = Path(tmp) / "request.json"
        given.write_text(json.dumps(arg), encoding="utf-8")
        try:
            proc = subprocess.Popen([str(script.path), str(given)], cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                                    stdout=2, start_new_session=True)
        except OSError as e:
            raise StepFailed(f"{script.path.name} couldn't start: {e}") from None
        deadline = time.monotonic() + script.timeout
        try:
            while (code := proc.poll()) is None:
                if stop.wait(_POLL_S):
                    raise Canceled(script.path.name)
                if time.monotonic() >= deadline:
                    raise StepFailed(f"{script.path.name} ran out of time ({script.timeout}s)")
            return code
        finally:
            if not stop_group(proc.pid, proc.pid, SCRIPT_GRACE_S):
                log.error("%s: something it started is still running (group %d)", script.path.name, proc.pid)


def _given(req: Request, workspace: Path) -> dict[str, Any]:
    return {**req.record(), "workspace": str(workspace)}


def make_workspace(parent: Path | None = None) -> Path:
    """A new empty folder only this user can read. The caller removes it (`remove_workspace`)."""
    return Path(tempfile.mkdtemp(prefix=WORKSPACE_PREFIX, dir=parent)).resolve()


def remove_workspace(workspace: Path) -> None:
    def retry(fn: Any, path: str, _exc: BaseException) -> None:
        # A checkout can hold read-only folders (Go's module cache does); open them up and go on.
        if not os.path.islink(path):
            os.chmod(os.path.dirname(path), 0o700)
            if os.path.isdir(path):
                os.chmod(path, 0o700)
        fn(path)
    try:
        shutil.rmtree(workspace, onexc=retry)
    except OSError as e:
        log.error("couldn't remove the workspace %s: %s", workspace, e)


def prepare(spec: Spec, req: Request, workspace: Path, stop: threading.Event | None = None) -> str | None:
    """Run the agent's prepare script. Returns the brief, or None when there is nothing to judge."""
    code = _run(spec.prepare, _given(req, workspace), workspace, stop)
    if code == NOTHING_TO_JUDGE:
        return None
    if code != 0:
        raise StepFailed(f"{spec.prepare.path.name} failed ({code})")
    brief = workspace / "brief.md"
    try:
        # A link could put any file of ours in front of the agent.
        text = "" if brief.is_symlink() else brief.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise StepFailed(f"{spec.prepare.path.name} left no readable brief.md: {e}") from None
    if not text.strip():
        raise StepFailed(f"{spec.prepare.path.name} left an empty brief.md, or a link")
    return text


# -- the result ------------------------------------------------------------------------

@dataclass(frozen=True)
class Result:
    """What came of a dispatch. cabal stores it, so a finding is an id, a severity and a status,
    never its text: the text of an unfixed problem stays in the agent's own store."""
    agent: str
    target: str
    outcome: str
    not_checked: tuple[str, ...]  # no default: an agent must say, even when it's nothing
    commit: str = ""
    verdict: str = ""
    findings: tuple[Mapping[str, str], ...] = ()
    evidence: tuple[str, ...] = ()
    seconds: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.outcome not in OUTCOMES:
            raise ValueError(f"outcome {self.outcome!r}")

    def to_json(self) -> dict[str, Any]:
        return {"v": VERSION, "agent": self.agent, "target": self.target, "commit": self.commit, "outcome": self.outcome,
                "verdict": self.verdict, "findings": [dict(f) for f in self.findings], "evidence": list(self.evidence),
                "not_checked": list(self.not_checked), "seconds": dict(self.seconds)}

    def summary(self) -> str:
        """The result for a person, in a few lines."""
        counts = Counter(f"{f['severity']} {f['status']}" for f in self.findings)
        head = f"{self.agent}, {self.target or 'no target'}: {self.outcome.replace('_', ' ')}"
        if self.verdict:
            head += f", {self.verdict}"
        if counts:
            head += f". {len(self.findings)} findings: " + ", ".join(f"{n} {what}" for what, n in counts.most_common())
        return "\n".join([head, *(f"Not checked: {x}" for x in self.not_checked), *(f"See: {x}" for x in self.evidence)])


def _lines(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Refused(f"{where} must be a list of strings")
    return tuple(value)


def read_result(req: Request, outcome: str, raw: Any, seconds: Mapping[str, int] | None = None) -> Result:
    """Check what a collect script wrote. The agent, target, outcome and times are ours, not the
    script's, so it can't claim another run's. `complete: false` makes the outcome `incomplete`: work that
    should have been done wasn't, which must not read as a clean run."""
    t = _table(raw, "result", ("commit", "verdict", "findings", "evidence", "not_checked", "complete"), ("not_checked",))
    complete, missed = t.get("complete", True), _lines(t["not_checked"], "result: not_checked")
    if not isinstance(complete, bool):
        raise Refused("result: complete must be true or false")
    if not complete and not missed:
        raise Refused("result: not complete, but not_checked says nothing about what is missing")
    commit, verdict, findings = t.get("commit", ""), t.get("verdict", ""), t.get("findings", [])
    if not isinstance(commit, str) or (commit and not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise Refused("result: commit must be a full commit id")
    if not isinstance(verdict, str) or (verdict and not _WORD.fullmatch(verdict)):
        raise Refused("result: verdict must be one word")
    if not isinstance(findings, list):
        raise Refused("result: findings must be a list")
    for i, f in enumerate(findings):
        _table(f, f"result: finding {i + 1}", ("id", "severity", "status"), ("id", "severity", "status"))
        if not (isinstance(f["id"], str) and _ID.fullmatch(f["id"]) and f["severity"] in SEVERITIES
                and isinstance(f["status"], str) and _WORD.fullmatch(f["status"])):
            raise Refused(f"result: finding {i + 1} needs an id without spaces, a severity ({', '.join(SEVERITIES)}) "
                          "and a one-word status")
    return Result(req.agent, req.target, outcome if complete else "incomplete", missed, commit, verdict,
                  tuple(findings), _lines(t.get("evidence", []), "result: evidence"), dict(seconds or {}))


def collect(spec: Spec, req: Request, workspace: Path, reply: str | None, seconds: Mapping[str, int] | None = None,
            stop: threading.Event | None = None) -> Result:
    """Run the agent's collect script and read what it wrote. `reply` is what the agent said, or None
    when there was nothing to judge; the script still runs then, to say what prepare couldn't check."""
    outcome, started = "nothing_to_judge" if reply is None else "done", time.monotonic()
    # Outside the workspace, which the agent may write to.
    with tempfile.TemporaryDirectory(prefix="ergon-dispatch-") as tmp:
        out, said = Path(tmp) / "result.json", Path(tmp) / "reply.md"
        if reply is not None:
            said.write_text(reply, encoding="utf-8")
        code = _run(spec.collect, {**_given(req, workspace), "outcome": outcome, "reply": str(said) if reply is not None else "",
                                   "out": str(out)}, workspace, stop)
        if code != 0:
            raise StepFailed(f"{spec.collect.path.name} failed ({code})")
        try:
            raw = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise StepFailed(f"{spec.collect.path.name} wrote no readable result: {e}") from None
    try:
        return read_result(req, outcome, raw, {**(seconds or {}), "collect": round(time.monotonic() - started)})
    except Refused as e:
        raise StepFailed(f"{spec.collect.path.name}: {e}") from None
