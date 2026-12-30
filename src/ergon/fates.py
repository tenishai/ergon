"""A set's own Fates: ergon's built-in copy, or a pinned release of tenishai/agents (ergon issue 37).

`[fates] agents = "builtin"`, or no `agents` key, runs the Fates ergon ships in
`ergon/archetypes/fates/` (copied from tenishai/agents, see SOURCE.md there; ergon issue
178). `ergon fates` unpacks that copy into the set's state dir (`fates/agents-builtin`),
so the dispatch scripts and bundles sit where a cloned release would, and `ergon up` and
`ergon run` refuse the set if the unpacked copy differs from the installed ergon's (after
an upgrade, run `ergon fates` again).

Or the set file names a release, `[fates] agents = "v0.1.0"`, and each Fate agent names its
seat, `fate = "prudence"`, not a bundle. `ergon fates <set file>` fetches that release
into the set's state dir (`~/.ergon/<set>/fates/agents-<tag>`) and renders each seat's
daedalus bundle next to it (`fates/<seat>/agent.yaml`), pointing at the pinned checkout
and never at the operator's working one. `ergon up` and `ergon run` refuse a set whose rendered bundles
don't match its pin, and `ergon status` shows the pinned release.

A rendered bundle changes only DEFAULTS (`${VAR:-default}`), so the bundle's comments
stay, and an environment variable still overrides. Personal memory is switched on
(`memory.personal: techne`). Its store is the agent's own `TECHNE_HOME`, which ergon
already gives each agent (`~/.ergon/<set>/homes/<agent>`). The agent can't write its
knowledge there: daedalus commits only through the operator's teach lane. daedalus does
journal each finished task's conversation to `journal.db` in the same home (kept 7
days), which is a log, not memory the agent recalls.

`ergon up` and `ergon run` re-render each seat in memory from the pinned checkout and the set file as it
is now, and refuse unless that matches the bundle on disk. So a set file changed after
`ergon fates` (`post`, `models`, `python`, an engine) or a hand-edited bundle is caught.
A checkout cloned from another `repo` than the set file names is refused too.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state import StateDir

log = logging.getLogger(__name__)

DEFAULT_REPO = "https://github.com/tenishai/agents.git"
#: The model each seat runs when the set file doesn't say (claude-code model ids).
DEFAULT_MODELS = {"prudence": "claude-opus-5-6", "temperance": "claude-sonnet-5-6",
                  "constance": "claude-sonnet-5-6"}
#: Claude Code's effort level for each seat when the set file doesn't say. tenishai/agents' own
#: launchers choose the same ones; ergon doesn't run those, so it sets the variable itself.
DEFAULT_EFFORTS = {"prudence": "high", "temperance": "medium", "constance": "medium"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: What Claude Code reads the level from. A bundle from agents before v0.2.0 doesn't pass it on.
EFFORT_VAR = "CLAUDE_CODE_EFFORT_LEVEL"
SEATS = tuple(DEFAULT_MODELS)
RECORD = "fates.json"
#: `[fates] agents = "builtin"` (or no `agents`): the Fates packaged with ergon.
BUILTIN = "builtin"
#: Where the built-in copy came from; SOURCE.md beside it says the same (a test checks).
BUILTIN_FROM = ("v0.2.0", "92a9ae24c8c745a328bf297c93d71a672c71f1ff")
#: Where `ergon render` mounts a Fate's runner-pod client (ergon/k8s_runner.py) in its pod.
RUNNER_POD_CLIENT = "/etc/ergon/runner/runner-pod"
_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


class FatesError(Exception):
    """The pinned release couldn't be fetched, or a rendered bundle doesn't match it."""


@dataclass(frozen=True)
class Fates:
    """[fates]: which release of tenishai/agents the set's Fate agents run."""
    tag: str = BUILTIN
    repo: str = DEFAULT_REPO
    python: str | None = None  # the interpreter for the Fates' tool servers; None: ergon's own
    post: bool = False  # Prudence posts reviews as the reviewer account
    models: tuple[tuple[str, str], ...] = ()
    efforts: tuple[tuple[str, str], ...] = ()  # Claude Code seats only
    # The command prefix the Fates run PR code through as a user with no credentials
    # (agents issues 208 and 266), e.g. sudo -n -u runner /opt/ergon-fates/runner-exec. None:
    # Prudence runs no commands, and Temperance's and Constance's probes run as the seat's own
    # user, on a scratch copy.
    runner: tuple[str, ...] | None = None
    # `runner = "pod"`: `ergon render` gives each Fate a fresh runner pod per review, and
    # `runner` is the client it mounts at RUNNER_POD_CLIENT (ergon render design, step 3).
    runner_pod: bool = False

    def model(self, seat: str) -> str:
        return dict(self.models).get(seat, DEFAULT_MODELS[seat])

    def effort(self, seat: str) -> str:
        return dict(self.efforts).get(seat, DEFAULT_EFFORTS[seat])


def valid_tag(tag: object) -> bool:
    return isinstance(tag, str) and (tag == BUILTIN or bool(_TAG.match(tag)))


def builtin_root() -> Path:
    """The Fates ergon ships, as installed (package data)."""
    return Path(__file__).with_name("archetypes") / "fates"


#: The archetypes a set file names with `archetype =` that are plain bundles, not Fate seats.
BUNDLE_ARCHETYPES = ("primus", "wright", "nemesis")


def archetype_dir(name: str) -> Path:
    """A bundle archetype's directory, as installed."""
    return Path(__file__).with_name("archetypes") / name


def _tree(root: Path) -> dict[str, bytes]:
    """Every file under `root` by its relative path, skipping Python caches."""
    return {f.relative_to(root).as_posix(): f.read_bytes() for f in sorted(root.rglob("*"))
            if f.is_file() and "__pycache__" not in f.parts}


def _digest(tree: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name, data in sorted(tree.items()):
        h.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()


def fates_dir(state: StateDir) -> Path:
    return state.root / "fates"


def bundle_dir(state: StateDir, seat: str) -> Path:
    return fates_dir(state) / seat


def checkout_dir(state: StateDir, tag: str) -> Path:
    return fates_dir(state) / f"agents-{tag}"


def _git(*args: str, cwd: Path | None = None) -> str:
    log.debug("git %s", " ".join(args))
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise FatesError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def fetch(state: StateDir, fates: Fates) -> tuple[Path, str]:
    """The pinned checkout and its commit, cloned once per tag. A checkout that has
    moved off its tag or has local changes is refused, never repaired. The built-in copy
    is unpacked afresh every time, and its "commit" is a digest of its files."""
    co = checkout_dir(state, fates.tag)
    if fates.tag == BUILTIN:
        src = builtin_root()
        if not (src / "prudence" / "agent.yaml").is_file():
            raise FatesError(f"this ergon has no built-in Fates at {src}; reinstall ergon")
        # Build the copy beside the live one and swap it in with two renames, so a running
        # set's cabal and Prudence lose the scripts only for the instant between them, not
        # for a whole copy. A crash in that instant leaves no live copy; the next
        # `ergon fates` (which `ergon up` asks for) makes one again.
        co.parent.mkdir(parents=True, exist_ok=True)
        new, old = co.with_name(co.name + ".new"), co.with_name(co.name + ".old")
        for leftover in (new, old):
            if leftover.exists():
                shutil.rmtree(leftover)
        shutil.copytree(src, new, ignore=shutil.ignore_patterns("__pycache__"))
        for script in (new / "scripts").glob("*.sh"):
            script.chmod(0o755)
        if co.exists():
            co.rename(old)
        new.rename(co)
        if old.exists():
            shutil.rmtree(old)
        log.info("unpacked ergon's built-in Fates (agents %s) into %s", BUILTIN_FROM[0], co)
        return co, verify_builtin(co)
    if not co.exists():
        co.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", "--depth", "1", "--branch", fates.tag, fates.repo, str(co))
    sha = verify_checkout(co, fates.tag, fates.repo)
    return co, sha


def verify_builtin(co: Path) -> str:
    """The unpacked built-in copy is byte for byte the installed one. Returns its digest."""
    want = _tree(builtin_root())
    have = _tree(co) if co.is_dir() else {}
    if have != want:
        changed = sorted(n for n in want.keys() | have.keys() if want.get(n) != have.get(n))
        raise FatesError(f"{co} isn't this ergon's built-in Fates ({', '.join(changed[:3])}"
                         f"{' ...' if len(changed) > 3 else ''} differ); run `ergon fates <set file>` again")
    # cabal and Prudence run these directly, so one that lost its x bit fails every review.
    stuck = sorted(f.name for f in (co / "scripts").glob("*.sh") if not f.stat().st_mode & 0o100)
    if stuck:
        raise FatesError(f"{co}: {', '.join(stuck)} not executable; run `ergon fates <set file>` again")
    return _digest(want)


def verify_checkout(co: Path, tag: str, repo: str) -> str:
    if tag == BUILTIN:
        return verify_builtin(co)
    # The stored URL, as clone wrote it. `git remote get-url` applies insteadOf rewrites,
    # so it can differ from the set file's repo for a clone made from exactly that repo.
    try:
        origin = _git("config", "--get", "remote.origin.url", cwd=co)
    except FatesError:
        # No origin at all (exit 1, no output): same remedy as a foreign one (ergon issue 42).
        raise FatesError(f"{co} has no origin remote, but the set file names {repo}; "
                         "remove it and run `ergon fates` again") from None
    if origin != repo:
        raise FatesError(f"{co} was cloned from {origin}, but the set file names {repo}; "
                         "remove it and run `ergon fates` again")
    head = _git("rev-parse", "HEAD", cwd=co)
    tagged = _git("rev-parse", f"{tag}^{{commit}}", cwd=co)
    if head != tagged:
        raise FatesError(f"{co} is at {head[:7]}, not {tag} ({tagged[:7]}); remove it and run `ergon fates` again")
    if _git("status", "--porcelain", cwd=co):
        raise FatesError(f"{co} has local changes; remove it and run `ergon fates` again")
    return head


A2A = """  # ergon wires these per agent (ERGON_* variables).
  - kind: a2a
    host: 127.0.0.1
    port: ${ERGON_A2A_PORT}
    auth:
      jwks_url: ${ERGON_JWKS_URL}
      issuer: ${ERGON_ISSUER}
      audience: ${ERGON_AUDIENCE}
"""


def _defaults(seat: str, state: StateDir, co: Path, fates: Fates, engine: str) -> dict[str, str]:
    var = seat.upper()
    model = fates.model(seat)
    out = {
        f"{var}_WORKSPACES": str(state.root / "workspaces"),
        f"{var}_MEMORY": "techne",
        f"{var}_MODEL": model,
        f"{var}_CLAUDE_MODEL": model,
        # Each seat's tool server is a script beside its bundle, started with an interpreter that
        # has the mcp package: ergon's own does, a bare `python3` often doesn't.
        f"{var}_HOME": str(co / seat),
        f"{var}_PYTHON": fates.python or sys.executable,
    }
    if fates.runner:
        out[f"{var}_RUNNER"] = json.dumps(list(fates.runner))
    if seat == "prudence":
        out |= {
            "PRUDENCE_ENGINE": engine,
            "PRUDENCE_MODEL_LABEL": model,
        }
        if fates.post:
            out |= {"PRUDENCE_POST": "1",
                    "PRUDENCE_GH_TOKEN_FILE": str(state.secrets / "prudence-gh-token")}
    return out


def render(seat: str, state: StateDir, co: Path, sha: str, fates: Fates, engine: str,
           bind_all: bool = False) -> str:
    """The seat's agent.yaml for this set, from the pinned checkout's copy. `bind_all` opens
    the a2a listener on 0.0.0.0, for a seat in its own pod (`ergon fates --bind-all`)."""
    try:
        src = (co / seat / "agent.yaml").read_text()
    except FileNotFoundError:
        raise FatesError(f"agents {fates.tag} has no {seat}/agent.yaml; pick a release that has that seat") from None
    home = co / seat

    def path_key(text: str, key: str) -> str:
        new, n = re.subn(rf"^{key}: (\S+)$", lambda m: f"{key}: {home / m.group(1)}", text, flags=re.M)
        if n != 1:
            raise FatesError(f"{seat}/agent.yaml at {fates.tag}: expected one top-level `{key}:` line")
        return new

    out = path_key(path_key(src, "card"), "persona")
    a2a = A2A.replace("    host: 127.0.0.1\n", "    host: 0.0.0.0\n") if bind_all else A2A
    out, n = re.subn(r"^  - kind: cli\n", a2a, out, flags=re.M)
    if n != 1:
        raise FatesError(f"{seat}/agent.yaml at {fates.tag}: expected one `- kind: cli` transport")
    for name, value in _defaults(seat, state, co, fates, engine).items():
        pattern = re.compile(r"\$\{" + re.escape(name) + r":-[^}]*\}")
        if not pattern.search(out):
            if name in (f"{seat.upper()}_MEMORY", f"{seat.upper()}_WORKSPACES", "PRUDENCE_RUNNER"):
                raise FatesError(f"{seat}/agent.yaml at {fates.tag}: no ${{{name}:-...}} to set")
            if name == f"{seat.upper()}_RUNNER":
                log.warning("agents %s's %s can't use [fates] runner: its checks run a pull request's code as the "
                            "seat's own user, beside its model key; v0.1.5 and later can", fates.tag, seat)
            continue
        if "}" in value:
            # daedalus (and the pattern above) ends a ${X:-default} at the first "}", so the
            # bundle would get a cut-off value plus stray text (ergon issue 148).
            raise FatesError(f"{seat}: the value for {name} contains '}}', which can't go in a ${{{name}:-...}} default")
        if '"' in value or "\\" in value:
            # The bundles write these placeholders in double-quoted YAML strings, and a JSON
            # list (<SEAT>_RUNNER) carries quotes; daedalus expands after YAML parses.
            value = value.replace("\\", "\\\\").replace('"', '\\"')
        out = pattern.sub(lambda _m, n=name, v=value: f"${{{n}:-{v}}}", out)  # noqa: ARG005
    origin = (f"ergon's built-in Fates (from tenishai/agents {BUILTIN_FROM[0]}, files {sha[:7]})"
              if fates.tag == BUILTIN else f"tenishai/agents {fates.tag} ({sha[:7]})")
    head = (f"# RENDERED by `ergon fates` from {origin}:{seat}/agent.yaml.\n"
            "# Don't edit; change the release in the set file and run `ergon fates` again.\n")
    return head + out


def sync(state: StateDir, fates: Fates, seats: dict[str, str], bind_all: bool = False) -> dict[str, Any]:
    """Fetch the release and render every seat the set runs (`seats`: seat -> engine).
    Returns the record `ergon up` and `ergon run` check."""
    co, sha = fetch(state, fates)
    for seat, engine in seats.items():
        d = bundle_dir(state, seat)
        d.mkdir(parents=True, exist_ok=True)
        (d / "agent.yaml").write_text(render(seat, state, co, sha, fates, engine, bind_all))
        log.info("rendered %s from agents %s", seat, fates.tag)
    # The bundles name this folder and daedalus won't start a seat without it (ergon issue 143).
    (state.root / "workspaces").mkdir(parents=True, exist_ok=True)
    record = {"tag": fates.tag, "sha": sha, "repo": fates.repo, "seats": sorted(seats)}
    (fates_dir(state) / RECORD).write_text(json.dumps(record, indent=2) + "\n")
    return record


def read_record(state: StateDir) -> dict[str, Any] | None:
    try:
        return json.loads((fates_dir(state) / RECORD).read_text())
    except (OSError, ValueError):
        return None


def check(state: StateDir, fates: Fates, seats: dict[str, str]) -> str:
    """Before `ergon up` or `ergon run`: each seat's bundle on disk is exactly what this pin and this set
    file render now, from an intact checkout. Returns the commit; raises FatesError
    naming the fix."""
    rec = read_record(state)
    if rec is None or rec.get("tag") != fates.tag:
        raise FatesError(f"the set's Fates aren't rendered for agents {fates.tag}; run `ergon fates <set file>`")
    co = checkout_dir(state, fates.tag)
    sha = verify_checkout(co, fates.tag, fates.repo)
    for seat, engine in seats.items():
        path = bundle_dir(state, seat) / "agent.yaml"
        if not path.is_file():
            raise FatesError(f"no rendered bundle for {seat}; run `ergon fates <set file>`")
        if path.read_text() != render(seat, state, co, sha, fates, engine):
            raise FatesError(f"{path} isn't what the set file and agents {fates.tag} render now "
                             "(the set file changed, or the bundle was edited); run `ergon fates <set file>` again")
    return sha
