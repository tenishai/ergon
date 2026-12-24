"""`ergon init <repo>`: write a set file, and a starter brief, for someone else's repository
(ergon issue 77; ergon-for-anyone design, section 7). `ergon init --bento <image>` writes the
other set a newcomer starts with: the three Fates in a bento's k3s, reviewing their repos.

The set is ergon's own agents and nothing of ours: a primus and a wright (the archetypes in
src/ergon/archetypes/), and the three built-in Fates reviewing the repo's pull requests. Every
agent runs on Claude Code, so one `ergon login` serves the set. The runner is `process`, the
default: everything runs on this machine.

The build and test command goes in the brief's [done] check, which is where `ergon run` reads
it; a set file has no build command of its own. Posting reviews and merging are both off
unless asked for; the --bento set posts reviews unless given --no-post. ergon never reads or writes the GitHub token here: it says where the token
goes, and whose it should be.
"""
from __future__ import annotations

import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .fates import BUILTIN, SEATS, checkout_dir
from .state import StateDir

log = logging.getLogger(__name__)

TOKEN_SECRET = "github-token"
LABEL = "ready-for-review"
BUDGET = 2_000_000  # tokens, the starter brief's default
_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
# A GitHub remote, https or ssh, with or without .git.
_REMOTE = re.compile(r"github\.com[:/]+([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$")


class InitError(Exception):
    pass


@dataclass
class Answers:
    name: str
    repo: Path
    check: str
    watch: list[str] = field(default_factory=list)  # owner/name the Fates review; empty: no review
    post: bool = False
    merge: bool = False


def set_name(repo: Path) -> str:
    """A set name from the repo's directory name: lowercase letters, digits and '-'."""
    name = re.sub(r"[^a-z0-9-]+", "-", repo.name.lower()).strip("-")
    if not name:
        raise InitError(f"can't make a set name from {repo.name!r}; give one with --name")
    return name


def github_repo(repo: Path) -> str | None:
    """owner/name from the repo's `origin` remote, if it is on GitHub."""
    r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                       capture_output=True, text=True, check=False)
    m = _REMOTE.search(r.stdout.strip()) if r.returncode == 0 else None
    return m.group(1) if m else None


# First match wins. Each is a file at the repo's root and the command its ecosystem runs tests with.
_CHECKS = (("Makefile", "make test"), ("pyproject.toml", "python -m pytest"), ("package.json", "npm test"),
           ("Cargo.toml", "cargo test"), ("go.mod", "go test ./..."))


def detect_check(repo: Path) -> str | None:
    for marker, command in _CHECKS:
        if (repo / marker).is_file():
            if marker == "Makefile" and not re.search(r"^test\s*:", (repo / marker).read_text(errors="replace"),
                                                      re.MULTILINE):
                continue
            return command
    return None


def _q(value: str) -> str:
    """A TOML basic string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_file(a: Answers, state: StateDir) -> str:
    lines = [
        f"# Written by `ergon init {a.repo}`. This file is yours to edit; `ergon check` validates it.",
        "# The agents are ergon's own (src/ergon/archetypes/): a primus that runs a brief through the",
        "# work ledger, a wright that changes code and pushes a branch, and, when a GitHub repo is",
        "# watched, the three Fates reviewing its pull requests. Every agent runs on Claude Code, so",
        "# one `ergon login` serves the set.",
        "[set]", f"name = {_q(a.name)}", "",
        "[cabal]", "port = 7400",
    ]
    if a.watch:
        dispatch = checkout_dir(state, BUILTIN) / "scripts" / "fates-dispatch.sh"
        prepare = ["env", f"FATES_WORKSPACES={state.root / 'workspaces'}", str(dispatch), "--prepare-only",
                   "--notes", "{notes}", "--prepass", "{prepass}", "--prepass-dir", "{prepass_dir}",
                   "{seat}", "{repo}", "{pr}", "{sha}"]
        lines += [
            "# cabal's review token: a file in the set's secrets dir. Its account is the one that",
            "# reads the watched repos and, with [fates] post = true, posts Prudence's reviews.",
            f"github_token_secret = {_q(TOKEN_SECRET)}", "",
            "# A pull request with this label gets a review round: Constance and Temperance, then",
            "# Prudence. With post = false, cabal takes Prudence's verdict from her reply.",
            "[cabal.review]", "enabled = true", "max_running = 1", f"label = {_q(LABEL)}",
            "watch_poll_seconds = 60", 'github_token_env = "GH_TOKEN"',
            "seats_default = [" + ", ".join(_q(s) for s in SEATS_ORDER) + "]",
            'seat_kinds = { constance = "prepass", temperance = "prepass", prudence = '
            + ('"github_review" }' if a.post else '"reply_review" }'),
            "prepare_command = [" + ", ".join(_q(x) for x in prepare) + "]", "",
        ]
        for repo in a.watch:
            lines += [f"[cabal.review.repos.{_q(repo)}]",
                      f"merge = {'true' if a.merge else 'false'}  # merge when Prudence approves and every check passes", ""]
    else:
        lines.append("")
    lines += ["[[agent]]", 'name = "primus"', 'archetype = "primus"',
              "port = 9201", 'engine = "claude-code"', "", "[[agent]]", 'name = "wright"',
              'archetype = "wright"', "port = 9202", 'engine = "claude-code"', ""]
    if a.watch:
        lines += ["[fates]", f"agents = {_q(BUILTIN)}", f"post = {'true' if a.post else 'false'}", ""]
        for i, seat in enumerate(SEATS_ORDER):
            lines += ["[[agent]]", f"name = {_q(seat)}", f"archetype = {_q(seat)}", f"port = {9203 + i}",
                      'group = "fates"', 'engine = "claude-code"', ""]
    return "\n".join(lines)


# A cabal before 0.9.0 hands Prudence only the last passing pre-pass seat's reply, so Temperance runs second.
SEATS_ORDER = ("constance", "temperance", "prudence")
assert sorted(SEATS_ORDER) == sorted(SEATS)


def brief(a: Answers) -> str:
    return "\n".join([
        "+++",
        'agent = "primus"',
        f"budget = {BUDGET}  # tokens the run may spend",
        "[done]",
        f"repo = {_q(str(a.repo))}",
        f"check = {_q(a.check)}  # the run is done only when this passes in the repo",
        "+++",
        "Replace this with the work you want done: what to change, why, and how you'll know it's",
        "right. The primus splits it into tasks for the wright, and the Fates review each pull",
        "request before it counts as done.",
        "",
    ])


def _ask(prompt: str, default: str) -> str:
    reply = input(f"{prompt} [{default}]: ").strip()
    return reply or default


def _yes(prompt: str, default: bool) -> bool:
    reply = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not reply else reply.startswith("y")


def gather(repo: Path, *, name: str | None, check: str | None, watch: list[str] | None, post: bool | None,
           merge: bool | None, interactive: bool) -> Answers:
    """The answers, from flags first, then (in a terminal) a question each, then defaults."""
    if not (repo / ".git").exists():
        raise InitError(f"{repo} isn't a git repository")
    remote = github_repo(repo)
    if check is None:
        found = detect_check(repo)
        check = _ask("Build and test command", found or "make test") if interactive else found
        if not check:
            raise InitError(f"can't tell how {repo} runs its tests; give the command with --check")
    if watch is None:
        if interactive:
            got = _ask("GitHub repos the Fates review, owner/name, comma-separated (blank: none)", remote or "")
            watch = [r for r in re.split(r"[\s,]+", got) if r]
        else:
            watch = [remote] if remote else []
    bad = [r for r in watch if not _REPO.match(r)]
    if bad:
        raise InitError(f"not owner/name: {', '.join(bad)}")
    if watch:
        if post is None:
            post = interactive and _yes("Post Prudence's reviews on GitHub (from the token's account)?", False)
        if merge is None:
            merge = interactive and _yes("Merge a pull request when Prudence approves and every check passes?", False)
    return Answers(name or set_name(repo), repo, check, sorted(set(watch)), bool(post), bool(merge))


def write(a: Answers, out: Path) -> tuple[Path, Path]:
    """Write ergon.toml and brief.md into out. Refuses, changing nothing, if a set is there."""
    set_path, brief_path = out / "ergon.toml", out / "brief.md"
    if set_path.exists():
        raise InitError(f"{set_path} already exists; ergon init won't change a set")
    out.mkdir(parents=True, exist_ok=True)
    set_path.write_text(set_file(a, StateDir(a.name)))
    if not brief_path.exists():
        brief_path.write_text(brief(a))
    log.debug("wrote %s and %s", set_path, brief_path)
    return set_path, brief_path


def next_steps(a: Answers, set_path: Path, brief_path: Path) -> str:
    state = StateDir(a.name)
    lines = [f"ergon: wrote {set_path} and {brief_path}", "", "Next:"]
    n = 1
    if a.watch:
        who = "the account that should post Prudence's reviews" if a.post else "an account that can read them"
        lines.append(f"  {n}. Put a GitHub token for {who} in {state.secrets / TOKEN_SECRET} (mode 600).")
        n += 1
        lines.append(f"  {n}. ergon fates {set_path}      # unpack the built-in Fates")
        n += 1
    lines += [f"  {n}. ergon login {set_path}      # the set's Claude Code login, once",
              f"  {n + 1}. Edit {brief_path}, then: ergon run {set_path} --brief {brief_path}"]
    if a.watch:
        lines.append(f"  A pull request labelled {LABEL!r} in {', '.join(a.watch)} gets a review round.")
    return "\n".join(lines)


# --- --bento: the three Fates in a bento's k3s (docs/guide/11-first-install.md) -------------

BENTO_TOKEN_SECRET = "gh-token"
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")


@dataclass
class BentoAnswers:
    name: str
    image: str
    watch: list[str]
    post: bool = True
    reviewer: str | None = None  # the GitHub login Prudence posts as; needed when post


def bento_set_file(b: BentoAnswers) -> str:
    """The set guide page 11 has you write by hand: the Fates in a bento, rendered and applied
    with `ergon render` and `ergon apply`. Paths are the seats' view of the set's volume,
    /data/<set>; the namespace is the set's name."""
    root = f"/data/{b.name}"
    script = f"{root}/fates/agents-{BUILTIN}/scripts"
    ws = f"FATES_WORKSPACES={root}/workspaces"
    prepare = ["env", ws, f"{script}/fates-dispatch.sh", "--prepare-only", "--notes", "{notes}",
               "--prepass", "{prepass}", "--prepass-dir", "{prepass_dir}",
               "{seat}", "{repo}", "{pr}", "{sha}"]
    cleanup = ["env", ws, f"{script}/fates-cleanup.sh", "{workspace}"]
    lines = [
        "# Written by `ergon init --bento`: the three Fates in your bento's k3s, on your own Claude",
        "# login, reviewing your repos. Walkthrough: docs/guide/11-first-install.md.",
        "#",
        "# Render and apply from the machine that runs bento:",
        '#   export ERGON_KUBECTL="docker exec -i bento kubectl"',
        "#   ergon render <this file> --profile fates -o rendered",
        "#   ergon apply <this file> rendered --profile fates",
        "[set]", f"name = {_q(b.name)}  # the namespace too", "",
        "[deploy]", f"image = {_q(b.image)}", 'storage = "5Gi"',
        "# No api_server: render and apply read it from the cluster through ERGON_KUBECTL.", "",
        "[cabal]", "port = 7400",
        "# The file in the set's secrets dir holding the reviewer account's GitHub token.",
        f"github_token_secret = {_q(BENTO_TOKEN_SECRET)}", "",
        "[cabal.review]", "enabled = true", "max_running = 1",
        f"label = {_q(LABEL)}  # add this label to a PR to start a review", "watch_poll_seconds = 60",
        'github_token_env = "GH_TOKEN"',
        "seats_default = [" + ", ".join(_q(x) for x in SEATS_ORDER) + "]",
        'seat_kinds = { constance = "prepass", temperance = "prepass", prudence = '
        + ('"github_review" }' if b.post else '"reply_review" }'),
    ]
    if b.post:
        lines += ["# The login Prudence posts as; it must own the token above.",
                  f"review_logins = {{ prudence = {_q(b.reviewer or '')} }}"]
    lines += ["prepare_command = [" + ", ".join(_q(x) for x in prepare) + "]",
              "cleanup_command = [" + ", ".join(_q(x) for x in cleanup) + "]", ""]
    for repo in b.watch:
        lines += [f"[cabal.review.repos.{_q(repo)}]", "merge = false  # they review; a person merges", ""]
    lines += ["[fates]", f"post = {'true' if b.post else 'false'}",
              'runner = "pod"  # each Fate runs a PR\'s code in a fresh gVisor pod of its own', ""]
    for i, seat in enumerate(SEATS_ORDER):
        lines += ["[[agent]]", f"name = {_q(seat)}", f"archetype = {_q(seat)}", 'engine = "claude-code"',
                  f"port = {9201 + i}", 'group = "fates"', ""]
    return "\n".join(lines)


def gather_bento(*, name: str | None, image: str, watch: list[str] | None, post: bool | None,
                 reviewer: str | None, interactive: bool) -> BentoAnswers:
    if ":" not in image.rsplit("/", 1)[-1] and "@" not in image:
        raise InitError(f"--bento {image!r}: name a tag, e.g. ghcr.io/tenishai/ergon:v0.2.0")
    if watch is None:
        got = _ask("GitHub repos the Fates review, owner/name, comma-separated", "") if interactive else ""
        watch = [r for r in re.split(r"[\s,]+", got) if r]
    if not watch:
        raise InitError("--bento needs at least one repo to review: --watch owner/name")
    bad = [r for r in watch if not _REPO.match(r)]
    if bad:
        raise InitError(f"not owner/name: {', '.join(bad)}")
    if post is None:
        post = _yes("Post Prudence's reviews on the PRs?", True) if interactive else True
    if post and reviewer is None and interactive:
        reviewer = _ask("GitHub login of the account that posts them (it owns the token)", "") or None
    if post and not reviewer:
        raise InitError("posting needs the reviewer account's login: --reviewer <login> (or --no-post)")
    if reviewer and not _LOGIN.match(reviewer):
        raise InitError(f"--reviewer {reviewer!r} isn't a GitHub login")
    return BentoAnswers(name or "fates", image, sorted(set(watch)), post, reviewer if post else None)


def bento_next_steps(b: BentoAnswers, set_path: Path) -> str:
    token = StateDir(b.name).secrets / BENTO_TOKEN_SECRET
    who = f"{b.reviewer}'s" if b.post else "a reviewer account's"
    return "\n".join([
        f"ergon: wrote {set_path}", "", "Next (docs/guide/11-first-install.md has the detail):",
        f"  1. Put {who} GitHub token in {token} (mode 600): classic with repo scope,",
        "     or, for an organization's repos the account is a member of, fine-grained with pull requests",
        "     and issues read/write and contents read.",
        '  2. export ERGON_KUBECTL="docker exec -i bento kubectl"',
        f"  3. ergon render {set_path} --profile fates -o rendered",
        f"  4. ergon apply {set_path} rendered --profile fates",
        "  5. Sign each seat in once, as apply prints: kubectl -n "
        f"{b.name} exec -it deploy/<seat> -- claude auth login",
        f"  Then label a PR in {', '.join(b.watch)} {LABEL!r} to start a review.",
    ])


def run(args) -> int:
    interactive = sys.stdin.isatty() and not args.yes
    if args.bento:
        if args.repo or args.check or args.merge:
            raise InitError("--bento writes a review-only set: give --watch, not a repo, --check or --merge")
        b = gather_bento(name=args.name, image=args.bento, watch=args.watch, post=args.post,
                         reviewer=args.reviewer, interactive=interactive)
        out = (Path(args.dir).expanduser() if args.dir else Path("~/.config/ergon").expanduser() / b.name).resolve()
        set_path = out / "ergon.toml"
        if set_path.exists():
            raise InitError(f"{set_path} already exists; ergon init won't change a set")
        out.mkdir(parents=True, exist_ok=True)
        set_path.write_text(bento_set_file(b))
        print(bento_next_steps(b, set_path))
        return 0
    if not args.repo:
        raise InitError("give the repository's checkout, or --bento <image> for the Fates in a bento")
    if args.reviewer:
        raise InitError("--reviewer is for --bento")
    repo = Path(args.repo).expanduser().resolve()
    a = gather(repo, name=args.name, check=args.check, watch=args.watch, post=args.post, merge=args.merge,
               interactive=interactive)
    out = Path(args.dir).expanduser() if args.dir else Path("~/.config/ergon").expanduser() / a.name
    set_path, brief_path = write(a, out.resolve())
    print(next_steps(a, set_path, brief_path))
    return 0
