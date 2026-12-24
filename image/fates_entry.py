"""The entrypoint of the Fates image (image/Dockerfile; image/README.md is the how-to).

    up       write the set file and secrets from the environment, render the Fates, ergon up
    login    log the set's Claude Code config dir in (once, interactive: docker run -it)
    status | logs <child> | cbl <args>   the same ergon commands, for the fates set
    setfile  print the set file this environment makes, and exit

The set is one cabal (its review engine on) and the three Fates on Claude Code,
merge off. Settings come from the environment, so nobody edits a set file:

    FATES_REPOS    owner/name, space- or comma-separated: the repos whose PRs it reviews
    FATES_LABEL    the label that starts a round (default ready-for-review)
    FATES_POST     1 (default): Prudence posts her review; 0: nothing is posted
    FATES_POLL     seconds between the engine's checks for the label (default 60, at least 30)
    FATES_AGENTS   "builtin" (the image's default): the Fates ergon ships; or a
                   tenishai/agents release tag, which is cloned
    GH_TOKEN       a token on the reviewer account (prudence-tenishai); written to the set's
                   secrets at mode 600, used to clone an agents release if FATES_AGENTS names
                   one, and removed from the environment before ergon up starts

State lives in ERGON_HOME (/data in the image): mount a volume there.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SET = "fates"
# The review order: Constance, then Temperance. A cabal before 0.9.0 hands Prudence only the last
# pre-pass seat's reply, and that should be Temperance's.
SEATS = ("constance", "temperance", "prudence")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TAG = re.compile(r"^(builtin|v\d+\.\d+\.\d+)$")
LABEL = re.compile(r"^[^\x00-\x1f\"\\]{1,50}$")
# The Fates run PR code as `runner`, a user with no credentials, through one sudo rule the
# image installs (agents issues 208 and 266).
RUNNER = ("sudo", "-n", "-u", "runner", "/opt/ergon-fates/runner-exec")
# The image installs runner-exec and its sudo rule in one step, so runner-exec marks the
# runner. Not the rule itself: /etc/sudoers.d is root-only, and `agent` can't stat it.
RUNNER_EXEC = Path(RUNNER[-1])


class Refused(Exception):
    """A setting is missing or malformed; the message says which."""


def home() -> Path:
    return Path(os.environ.get("ERGON_HOME", "/data"))


def state() -> Path:
    return home() / SET


def settings(env: dict[str, str]) -> dict:
    repos = [r for r in re.split(r"[\s,]+", env.get("FATES_REPOS", "").strip()) if r]
    if not repos:
        raise Refused("set FATES_REPOS to the repos to review, e.g. FATES_REPOS=tenishai/kobo")
    bad = [r for r in repos if not REPO.match(r)]
    if bad:
        raise Refused(f"FATES_REPOS: not owner/name: {', '.join(bad)}")
    label = env.get("FATES_LABEL", "ready-for-review")
    if not LABEL.match(label):
        raise Refused(f"FATES_LABEL: {label!r} is not a usable label")
    post = env.get("FATES_POST", "1")
    if post not in ("0", "1"):
        raise Refused(f"FATES_POST must be 0 or 1, not {post!r}")
    poll = env.get("FATES_POLL", "60")
    if not poll.isdigit() or int(poll) < 30:
        raise Refused(f"FATES_POLL must be a whole number of seconds, at least 30, not {poll!r}")
    agents = env.get("FATES_AGENTS") or env.get("FATES_AGENTS_DEFAULT", "")
    if not TAG.match(agents):
        raise Refused(f"FATES_AGENTS must be builtin or a tenishai/agents release tag like v0.1.4, not {agents!r}")
    return {"repos": sorted(set(repos)), "label": label, "post": post == "1", "poll": int(poll),
            "agents": agents}


def takes_prepass_dir(agents: str) -> bool:
    return agents == "builtin" or tuple(int(n) for n in agents[1:].split(".")) >= (0, 1, 5)


def q(value: str) -> str:
    """A TOML basic string; JSON's escaping is a subset TOML reads the same."""
    return json.dumps(value)


def set_file(s: dict, root: Path, runner: tuple[str, ...] | None = None) -> str:
    dispatch = root / "fates" / f"agents-{s['agents']}" / "scripts" / "fates-dispatch.sh"
    prepare = ["env", f"FATES_WORKSPACES={root / 'workspaces'}", str(dispatch), "--prepare-only",
               "--notes", "{notes}", "--prepass", "{prepass}",
               # Every pre-pass report, for Prudence; agents releases before v0.1.5 refuse the flag.
               *(["--prepass-dir", "{prepass_dir}"] if takes_prepass_dir(s["agents"]) else []),
               "{seat}", "{repo}", "{pr}", "{sha}"]
    lines = [
        "# Written by the Fates image's entrypoint (image/fates_entry.py) from the environment;",
        "# it is rewritten at every start, so edit the environment, not this file.",
        "[set]", f'name = "{SET}"', "",
        "[cabal]", "port = 7400", "dispatch_timeout_s = 43200",
        'github_token_secret = "github-token"', "",
        "[cabal.review]", "enabled = true", "max_running = 1", f"label = {q(s['label'])}",
        f"watch_poll_seconds = {s['poll']}",
        'github_token_env = "GH_TOKEN"',
        "seats_default = [" + ", ".join(f'"{s}"' for s in SEATS) + "]",
        # Posting off, cabal can't find her review on GitHub, so it reads her verdict from
        # her reply instead (cabal's reply_review, cabal issue 514; ergon issue 68).
        'seat_kinds = { constance = "prepass", temperance = "prepass", prudence = '
        + ('"github_review" }' if s["post"] else '"reply_review" }'),
        "prepare_command = [" + ", ".join(q(a) for a in prepare) + "]", "",
    ]
    for repo in s["repos"]:
        lines += [f"[cabal.review.repos.{q(repo)}]", "merge = false", ""]
    lines += ["[fates]", f"agents = {q(s['agents'])}", f"post = {'true' if s['post'] else 'false'}"]
    if runner:
        lines.append("runner = [" + ", ".join(q(a) for a in runner) + "]")
    lines.append("")
    for i, seat in enumerate(SEATS):
        lines += ["[[agent]]", f'name = "{seat}"', f'fate = "{seat}"', f"port = {9201 + i}",
                  'group = "fates"', 'engine = "claude-code"', ""]
    return "\n".join(lines)


def image_runner() -> tuple[str, ...] | None:
    return RUNNER if RUNNER_EXEC.exists() else None


def write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value.strip() + "\n")
    os.replace(tmp, path)


def prepare(env: dict[str, str], *, need_token: bool) -> Path:
    """Write the set file (and, for `up`, the secrets); return the set file's path."""
    s = settings(env)
    root = state()
    (root / "workspaces").mkdir(parents=True, exist_ok=True)
    if need_token:
        token = env.get("GH_TOKEN", "").strip()
        if not token:
            raise Refused("set GH_TOKEN to a token on the reviewer account (image/README.md, 'The token')")
        for name in ("github-token", "prudence-gh-token"):
            write_secret(root / "secrets" / name, token)
    path = home() / f"{SET}.toml"
    path.write_text(set_file(s, root, image_runner()))
    return path


def run(argv: list[str], env: dict[str, str]) -> None:
    """Replace this process with argv, without GH_TOKEN: ergon reads the secrets files."""
    env = {k: v for k, v in env.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    print("fates: " + " ".join(argv), file=sys.stderr, flush=True)
    os.execvpe(argv[0], argv, env)


def render(path: Path, env: dict[str, str]) -> int:
    """`ergon fates`: unpack the built-in Fates, or clone the pinned agents release once,
    then render the bundles. tenishai/agents is private, so a clone authenticates with GH_TOKEN through gh's git
    credential helper, set in the environment (no gitconfig is written)."""
    run_env = {k: v for k, v in env.items() if k != "GITHUB_TOKEN"}
    if run_env.get("GH_TOKEN"):
        run_env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
                    "GIT_CONFIG_VALUE_0": "!gh auth git-credential"}
    rc = subprocess.run(["ergon", "fates", str(path)], env=run_env, check=False).returncode
    if rc != 0:
        print(f"fates: rendering the Fates failed (exit {rc})", file=sys.stderr)
    return rc


def main(argv: list[str], env: dict[str, str] | None = None) -> int:
    env = dict(os.environ if env is None else env)
    cmd, rest = (argv[0], argv[1:]) if argv else ("up", [])
    try:
        if cmd == "setfile":
            sys.stdout.write(set_file(settings(env), state(), image_runner()))
            return 0
        if cmd == "up":
            path = prepare(env, need_token=True)
            rc = render(path, env)
            if rc != 0:
                return rc
            run(["ergon", "up", str(path)], env)
        if cmd == "login":
            # ergon login needs the set file, not rendered Fates, so no clone and no token.
            run(["ergon", "login", str(prepare(env, need_token=False))], env)
        if cmd in ("status", "logs", "cbl"):
            run(["ergon", cmd, "--set", SET, *rest] if cmd != "cbl" else ["ergon", "cbl", "--set", SET, *rest], env)
    except Refused as e:
        print(f"fates: {e}", file=sys.stderr)
        return 2
    print("usage: up | login | status | logs <child> | cbl <args> | setfile", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
