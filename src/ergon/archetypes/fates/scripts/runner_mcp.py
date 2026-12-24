#!/usr/bin/env python3
"""A Fate's `run` tool: commands against the pull request's code, through runner-exec (issue 266).

Prudence's review.run (prudence/review_mcp.py) and Temperance's and Constance's runner.run
(this file as an MCP server) share this code. Each reads its settings from environment
variables under its own prefix, so one server process serves one seat:

  <P>_RUNNER        JSON list, the command prefix for scripts/runner-exec, e.g.
                    ["sudo", "-n", "-u", "runner", "/opt/ergon-fates/runner-exec"].
                    Commands then run as a user with no credentials (issue 211). Set to anything
                    else, run() refuses every command; the same goes for <P>_COMMANDS.
  <P>_LOCAL_RUNNER  "1": with no <P>_RUNNER, run runner-exec from this repo as the seat's own
                    user, in a scratch workspace. Not a boundary: the command can read
                    whatever the seat can. For a launcher with no separate runner.
  <P>_WORKSPACES    the parent of each task's workspace; run() copies <workspace>/src.
  <P>_COMMANDS      JSON list of program names run() may start; empty allows any.
  <P>_REAP          "0" to skip `init --reap`, for a seat that shares its runner user with
                    another seat; reap kills every process that user has. A shared runner
                    still gives each such seat its own workspace: prefix() adds --ws ws-<seat>.
  <P>_SETUP, <P>_SETUP_PYTHON, <P>_SETUP_EXTRAS, <P>_SETUP_TIMEOUT, <P>_EXEC_TIMEOUT

The runner holds one checkout. run() copies the task's checkout the first time it is called
for a new workspace (issue 208), so a long-lived seat taking one task after another runs
against the right one. The workspace is bound from the task's metadata, never from the model.

  python3 runner_mcp.py                          # stdio, what the bundles launch
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

RUNNER_EXEC = Path(__file__).resolve().parent / "runner-exec"
# The environment the runner command gets: PATH, plus a proxy where the container's only way
# out is one (issue 265), so Prudence's install reaches the package index. runner-exec and
# sudo pass on these and nothing else.
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")


def runner_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    env.update({k: v for k in PROXY_VARS if (v := os.environ.get(k))})
    return env

_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")


class Runner:
    def __init__(self, prefix: str):
        self.p = prefix
        self.ready: str | None = None  # the workspace whose checkout the runner holds
        self.tried = False  # after one copy here, no launcher marker is trusted
        self.local_ws: str | None = None

    def env(self, name: str) -> str:
        return os.environ.get(f"{self.p}_{name}", "").strip()

    def _json_list(self, name: str) -> list[str]:
        """The setting as a list, [] when it is unset or can't be read (unusable() tells them apart)."""
        try:
            value = json.loads(self.env(name) or "[]")
        except ValueError:
            return []
        return value if isinstance(value, list) and all(isinstance(a, str) for a in value) else []

    def unusable(self) -> str | None:
        """The name of a list setting that is set and isn't a JSON list of strings, or None. Left
        alone, a mistyped <P>_RUNNER would run commands as the seat's own user, and a mistyped
        <P>_COMMANDS would allow any program."""
        for name in ("RUNNER", "COMMANDS"):
            if not self._json_list(name) and "".join(self.env(name).split()) not in ("", "[]"):
                return f"{self.p}_{name}"
        return None

    def separate(self) -> list[str]:
        """The prefix for a runner that is another user (<P>_RUNNER), or []."""
        return self._json_list("RUNNER")

    def prefix(self) -> list[str]:
        """The runner-exec command prefix, or [] when this seat may run nothing."""
        given = self.separate()
        if given:
            # init empties its workspace, and Prudence's runner uses ~/ws. A seat sharing the
            # runner user (REAP=0) keeps its own, or a probe wipes her checkout mid-review.
            if self.env("REAP") != "0" or "--ws" in given:
                return given
            return [*given, "--ws", f"ws-{self.p.lower()}"]
        if self.env("LOCAL_RUNNER") != "1":
            return []
        if self.local_ws is None:
            self.local_ws = tempfile.mkdtemp(prefix=f"runner-{self.p.lower()}-")
            atexit.register(shutil.rmtree, self.local_ws, True)
        return [sys.executable, str(RUNNER_EXEC), "--ws", self.local_ws]

    def commands(self) -> list[str]:
        return self._json_list("COMMANDS")

    def prepare(self, workspace: str, prefix: list[str]) -> str | None:
        """Give the runner this task's checkout, once per workspace. Returns why not, or None
        when the runner holds it. With no workspace bound, the runner keeps what it has."""
        if not workspace or workspace == self.ready:
            return None
        parent = self.env("WORKSPACES")
        if not parent or not _WORKSPACE.fullmatch(workspace) or workspace in (".", ".."):
            return f"Not run: the task's workspace {workspace!r} can't be found."
        src = Path(parent) / workspace / "src"
        if not src.is_dir():
            return f"Not run: the task's workspace {workspace!r} has no checkout."
        marker = src.parent / ".runner-ready"
        if not self.tried and marker.is_file() and marker.read_text().strip() == workspace:
            self.ready = workspace  # the launcher copied it before the seat started
            return None
        # runner-exec init wipes the runner's copy before it unpacks, so from here the runner
        # holds no known checkout until this copy succeeds.
        self.ready, self.tried = None, True
        limit = int(self.env("SETUP_TIMEOUT") or 900)
        init = [*prefix, "init", *([] if self.env("REAP") == "0" else ["--reap"]),
                "--setup", self.env("SETUP") or "auto",
                "--python", self.env("SETUP_PYTHON") or "python3",
                "--extras", self.env("SETUP_EXTRAS") or "dev"]
        env = runner_env()
        try:
            tar = subprocess.Popen(["tar", "-C", str(src), "-cf", "-", "."], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env)
            done = subprocess.run(init, stdin=tar.stdout, capture_output=True, text=True,
                                  timeout=limit, env=env)
            tar.stdout.close()
            tar.wait(timeout=30)
        except subprocess.TimeoutExpired:
            return f"Not run: copying the checkout to the runner took over {limit}s."
        if done.returncode != 0 or tar.returncode != 0:
            tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
            return f"Not run: the runner refused the checkout ({' / '.join(tail) or f'exit {done.returncode}'})."
        # No marker here: a marker would outlive the runner's copy, and a restarted server
        # going back to this workspace would skip the copy and run against another checkout.
        self.ready = workspace
        return None

    def run(self, argv: list[str], cwd: str = ".", timeout: int = 300, workspace: str = "") -> str:
        if bad := self.unusable():
            return f"Not run: {bad} must be a JSON list of strings, so no command may run."
        prefix = self.prefix()
        if not prefix:
            return "Not run: this seat has no runner (no separate user, and no local one), so no command may run."
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            return "Not run: argv must be a non-empty list of strings."
        allowed = self.commands()
        if allowed and (argv[0] not in allowed or not _NAME.fullmatch(argv[0])):
            return f"Not run: {argv[0]!r} is not on this seat's list: {', '.join(allowed)}."
        why = self.prepare(str(workspace or ""), prefix)
        if why:
            return why
        limit = max(1, min(int(timeout or 300), int(self.env("EXEC_TIMEOUT") or 300)))
        cmd = [*prefix, "run", "--timeout", str(limit), "--cwd", str(cwd or "."), "--", *argv]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=limit + 30,
                                  stdin=subprocess.DEVNULL, env=runner_env())
        except subprocess.TimeoutExpired:
            return f"exit 124 (the runner did not return within {limit + 30}s)"
        return f"{done.stdout}{done.stderr}\nexit {done.returncode}"


def build(prefix: str):
    try:  # mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as MCPServer

    seat = Runner(prefix)
    server = MCPServer("runner")

    def run(argv: list[str], cwd: str = ".", timeout: int = 60, workspace: str = "") -> str:
        """Run a read-only probe against the pull request's code, for example
        ["git", "log", "-S", "needle", "--oneline"]. argv is a list, never a shell string, and
        its first item must be on this seat's list of programs. It runs in a copy of the
        checkout; cwd is relative to the checkout root. Returns the output and the exit status."""
        return seat.run(argv, cwd, timeout, workspace)

    if seat.prefix():
        server.tool()(run)
    return server


def main(argv: list[str]) -> None:
    if len(argv) != 1 or not re.fullmatch(r"[A-Z][A-Z0-9_]*", argv[0]):
        sys.exit("usage: runner_mcp.py SEAT_PREFIX   (e.g. TEMPERANCE)")
    build(argv[0]).run("stdio")


if __name__ == "__main__":
    main(sys.argv[1:])
