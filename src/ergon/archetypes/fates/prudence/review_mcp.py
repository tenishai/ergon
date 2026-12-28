#!/usr/bin/env python3
"""Prudence's review tools, as an MCP server (tenishai/agents#51, Fates design step 1).

Two tools. `run(argv)` runs a command against the pull request's code as a separate
user with no credentials, offered when the launcher set PRUDENCE_RUNNER (issue 211).
The runner needs its own copy of the checkout. review-daedalus.sh copies it before she
starts; on the cabal path a long-lived Prudence takes one review after another, so `run`
copies the task's checkout itself the first time it is called for a new workspace (issue
208). The workspace is bound from the task's metadata, like post_review's target.
`post_review(body, repo, pr, sha)` is offered only when the operator turned posting on
(PRUDENCE_POST=1). The model supplies only the review text. Where it goes
(repo, pull request, commit) is bound by the runtime from the task's metadata: the bundle's
`tools.bind` fills those three arguments on every call and hides them from the model
(tenishai/agents#171, daedalus#247), so neither she nor the code under review can steer
the post somewhere else. A launcher that also sets PRUDENCE_REPO/PR/SHA gets a second
check: a target that disagrees with them is refused. With no arguments, the target comes
from those variables alone (review-daedalus.sh's own fallback post). Before posting, the
tool:

- runs scripts/check_review_verdict.sh on the body, and on failure says why, so she
  can fix the verdict and call again;
- refuses if the pull request's head is no longer the reviewed commit;
- posts once per reviewed commit, pinned to it (commit_id), as APPROVE for LGTM
  or REQUEST_CHANGES otherwise; if GitHub refuses that state (an account can't
  approve its own pull request), posts a COMMENT whose first line is the verdict.

The outcome goes to PRUDENCE_POST_STATUS for the launcher. The GitHub token is read
from PRUDENCE_GH_TOKEN_FILE and passed to `gh` alone, never to the agent.

  python3 review_mcp.py                          # stdio, what the bundle launches
  python3 review_mcp.py --http 127.0.0.1:9310    # streamable HTTP, e.g. behind liminal
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKER = HERE.parent / "scripts" / "check_review_verdict.sh"
_CHECKED = re.compile(r"^verdict '(.*)' follows the tiers", re.M)
_EVENTS = {
    "LGTM": "APPROVE",
    "Needs Minor Changes": "REQUEST_CHANGES",
    "Needs Major Changes": "REQUEST_CHANGES",
}

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"[1-9][0-9]*")  # ASCII only: str.isdigit() also takes "٣"
_SHA = re.compile(r"[0-9a-f]{40}")

_posted: dict[tuple[str, str, str], str] = {}  # one post per reviewed commit
sys.path.insert(0, str(HERE.parent / "scripts"))
from runner_mcp import Runner  # noqa: E402 -- the shared run tool, beside check_review_verdict.sh

_RUN = Runner("PRUDENCE")  # PRUDENCE_RUNNER, PRUDENCE_WORKSPACES, PRUDENCE_SETUP... (issue 266)


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _file_sha(name: str) -> str:
    """SHA-256 of a file beside this one, or "" (and why, on stderr) when it can't be read."""
    try:
        return hashlib.sha256((HERE / name).read_bytes()).hexdigest()
    except OSError as error:
        print(f"review_mcp: the persona footer will say unknown: {error}", file=sys.stderr)
        return ""


# Which instructions she runs under (issue 141). review-daedalus.sh passes the sha. A Prudence
# who takes her tasks from cabal has no launcher, so it is computed here (issue 338), each file
# as of when she got it: daedalus reads persona.md once, when she starts, but the mode file
# comes with every task's brief, so that one is read when she posts.
_PERSONA_FILE = "" if _env("PRUDENCE_PERSONA_SHA") else _file_sha("persona.md")


def persona_sha(mode: str) -> str:
    """12 hex, as persona_sha in persona-sha.sh gives: a hash of the two files' hashes."""
    given = _env("PRUDENCE_PERSONA_SHA")
    if given:
        return given
    mode_file = _file_sha(f"{mode}.md")
    if not (_PERSONA_FILE and mode_file):
        return "unknown"
    return hashlib.sha256(f"{_PERSONA_FILE}\n{mode_file}\n".encode()).hexdigest()[:12]


def _status(text: str) -> None:
    path = _env("PRUDENCE_POST_STATUS")
    if path:
        Path(path).write_text(text + "\n")


def _gh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRUDENCE_")}
    token_file = _env("PRUDENCE_GH_TOKEN_FILE")
    if token_file:
        env["GH_TOKEN"] = Path(token_file).read_text().strip()
    return subprocess.run(["gh", *args], input=stdin, env=env, capture_output=True, text=True)


def check_verdict(body: str) -> tuple[str | None, str]:
    """(verdict, message): the verdict the checker read, or None with its reason."""
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
        handle.write(body)
    try:
        result = subprocess.run(
            ["bash", str(CHECKER), handle.name], capture_output=True, text=True
        )
    finally:
        os.unlink(handle.name)
    match = _CHECKED.search(result.stdout)
    if result.returncode == 0 and match and match.group(1) in _EVENTS:
        return match.group(1), result.stdout.strip()
    return None, (result.stderr or result.stdout).strip() or f"checker exit {result.returncode}"


def opens_with(body: str, verdict: str) -> bool:
    """True when the first non-blank line states exactly this verdict (agents#82)."""
    first = next((line for line in body.splitlines() if line.strip()), "")
    pattern = r"^\s*(#+\s*)?(\*\*)?\s*verdict\s*:\s*(\*\*)?\s*" + re.escape(verdict) + r"\s*(\*\*)?\s*$"
    return re.match(pattern, first, re.I) is not None


def _target(repo: str, pr: str | int, sha: str) -> tuple[tuple[str, str, str] | None, str]:
    """(repo, pr, sha) to post to, or None and why not. Arguments (bound by the runtime)
    win over nothing; the launcher's variables, when set, must agree with them."""
    given = (str(repo or "").strip(), str(pr or "").strip(), str(sha or "").strip())
    env = (_env("PRUDENCE_REPO"), _env("PRUDENCE_PR"), _env("PRUDENCE_SHA"))
    if not any(given):
        given = env
    elif any(env) and given != env:
        return None, f"the task's target {given[0]}#{given[1]} at {given[2]} disagrees with the launcher's"
    repo, pr, sha = given
    if not (repo and pr and sha):
        return None, "this run has no pull request to post to"
    if not (_REPO.fullmatch(repo) and _PR.fullmatch(pr) and _SHA.fullmatch(sha)):
        return None, f"the target {repo}#{pr} at {sha} is not a repo, PR number and full commit sha"
    return (repo, pr, sha), ""


def post_review(body: str, repo: str = "", pr: str | int = "", sha: str = "", note: str = "") -> str:
    """Post your finished review on the pull request under review. Pass the whole
    review; its verdict line must follow your tiers. The pull request, repository and
    commit are filled in for you. Posts once per reviewed commit."""
    target, why = _target(repo, pr, sha)
    if target is None:
        _status(f"not posted: {why}")
        return f"Not posted: {why}. Your reply is the review."
    repo, pr, sha = target
    if target in _posted:
        return f"Not posted: you already posted on this commit ({_posted[target]}). Don't post again."

    verdict, message = check_verdict(body)
    if verdict is None:
        _status(f"not posted: verdict check failed: {message.splitlines()[0]}")
        return (
            "Not posted: the verdict doesn't follow your tiers, or can't be read.\n"
            f"{message}\nFix the verdict line (for example **Verdict: Needs Minor Changes**) "
            "and call post_review again."
        )

    head = _gh("pr", "view", pr, "-R", repo, "--json", "headRefOid", "--jq", ".headRefOid")
    if head.stdout.strip() != sha:
        reason = f"the pull request's head is {head.stdout.strip() or 'unknown'}, not the reviewed {sha}"
        _status(f"not posted: {reason}")
        return f"Not posted: {reason}. Your reply is the review."

    engine = _env("PRUDENCE_ENGINE") or "litellm"
    model = _env("PRUDENCE_MODEL_LABEL") or "default"
    footer = (
        f"\n\n---\n_Prudence on daedalus (engine `{engine}`, model `{model}`) at `{sha}`: "
        f"files read, {'commands run only as a separate user with no credentials' if _runner() else 'no commands run'}; "
        f"{note.strip() or _env('PRUDENCE_FOOTER_NOTE') or 'no Temperance pre-pass ran'}._\n"
    )
    # The record of which instructions ran (issue 141), never her prose: any such line she
    # ended with is dropped.
    kept = body.rstrip().split("\n")
    while kept and kept[-1].startswith("persona: sha256:"):
        kept.pop()
        while kept and not kept[-1].strip():
            kept.pop()
    mode = _env("PRUDENCE_PERSONA_MODE") or "review-only"
    persona = f"persona: sha256:{persona_sha(mode)} · mode: {mode}"
    full = "\n".join(kept) + footer + f"\n{persona}\n"

    def send(event: str, text: str) -> subprocess.CompletedProcess:
        return _gh(
            "api", "-X", "POST", f"repos/{repo}/pulls/{pr}/reviews",
            "-f", f"commit_id={sha}", "-f", f"event={event}", "-F", "body=@-",
            stdin=text,
        )

    event = _EVENTS[verdict]
    sent = send(event, full)
    if sent.returncode != 0:
        refused = (sent.stderr or sent.stdout).strip().splitlines()[:1]
        comment = full if opens_with(body, verdict) else f"**Verdict: {verdict}**\n\n{full}"
        sent = send("COMMENT", comment)
        if sent.returncode != 0:
            error = (sent.stderr or sent.stdout).strip().splitlines()[:3]
            _status(f"not posted: gh failed: {' / '.join(error)}")
            return f"Not posted: GitHub refused the review ({' / '.join(error)}). Your reply is the review."
        event = f"COMMENT ({event} refused: {refused[0] if refused else 'no reason given'})"
    _posted[target] = f"{event}, {verdict}"
    _status(f"posted {event} ({verdict}) on {repo}#{pr} at {sha}")
    return f"Posted as {event} ({verdict}) on {repo}#{pr}. Now write the same review as your reply."


def _runner() -> list[str]:
    """The launcher's command prefix for scripts/runner-exec (a JSON list), or []. Prudence
    has no local fallback: her footer says commands ran only as a separate user."""
    return _RUN.separate()


def run(argv: list[str], cwd: str = ".", timeout: int = 300, workspace: str = "") -> str:
    """Run a command against the pull request's code, for example
    ["python", "-m", "pytest", "-q", "tests/test_x.py"]. It runs in a copy of the
    checkout (with the project's venv first on PATH) as a separate user that holds no
    credentials, so it sees nothing secret. cwd is relative to the checkout root.
    Returns the merged output and the exit status."""
    if not _runner():
        return "Not run: this review has no separate runner, so no command may run."
    return _RUN.run(argv, cwd, timeout, workspace)


def build():
    try:  # mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as MCPServer

    server = MCPServer("review")
    if _runner():
        server.tool()(run)
    if _env("PRUDENCE_POST") == "1":
        server.tool()(post_review)
    return server


def main(argv: list[str]) -> None:
    server = build()
    if len(argv) >= 2 and argv[0] == "--http":
        host, _, port = argv[1].rpartition(":")
        server.run("streamable-http", host=host or "127.0.0.1", port=int(port))
    else:
        server.run("stdio")


if __name__ == "__main__":
    main(sys.argv[1:])
