"""Nemesis's tools: a stdio MCP server over her findings (nemesis.py).

Started as `python -m ergon.nemesis_mcp` by the bundle in archetypes/nemesis/. ERGON_STORE, the
folder `ergon nemesis scan` fills, comes from the environment, never from a tool argument.

She reads repositories other people write to, so what she can do is small on purpose: look, and
record a verdict here. No tool runs a command, reaches the network, posts anything, starts a scan
or changes a repository, and everything read is masked (nemesis.Store.mask).

The wire is newline-delimited JSON-RPC written by hand, for the reason ledger_mcp gives.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import nemesis
from .ledger_mcp import PROTOCOL_VERSION, _schema

_S = {"type": "string"}
_I = {"type": "integer"}
_REPO = {**_S, "description": "owner/name"}

TOOLS: list[dict[str, Any]] = [
    {"name": "summary", "description": "How many findings there are by verdict (`new` ones are waiting for you), and for each scanner the oldest of its repositories' last runs.",
     "inputSchema": _schema({}, [])},
    {"name": "pending", "description": "Groups of findings with no verdict yet, worst first. A group is one rule in one file. `left` counts the groups not shown.",
     "inputSchema": _schema({"repo": _REPO, "limit": {**_I, "description": "default 20, at most 50"}}, [])},
    {"name": "group", "description": "The findings in a group: where each is, what the scanner said, and for a secret its length, entropy and tell-tale words. A reason that starts with `Reopened` says what changed and what you decided before. A secret the scanner found is described, not shown. At most 20 come back; `more` counts the rest.",
     "inputSchema": _schema({"group": _S}, ["group"])},
    {"name": "read", "description": "Lines of a file in a scanned repository, with anything shaped like a credential, and the values the secret scanners found, masked. A short value, or one run together with other letters or digits, can get through. Give a finding's commit to see the file as it was then.",
     "inputSchema": _schema({"repo": _REPO, "path": _S, "start": _I, "lines": {**_I, "description": "default 80, at most 400"}, "commit": _S}, ["repo", "path"])},
    {"name": "search", "description": "Search a repository's current code with an extended regular expression, optionally under one path.",
     "inputSchema": _schema({"repo": _REPO, "pattern": _S, "path": _S}, ["repo", "pattern"])},
    {"name": "decide", "description": "Record your verdict on a group. real: a problem to fix. fixture: made up for a test or an example. false_alarm: the scanner is wrong, or the flaw gives nobody anything they couldn't do already. unsure: a person should look. fixed: a problem you reported earlier is gone from the code. To dismiss a finding or call it fixed you must have opened its file, or the files in relied_on. The reason is all the next reader has, so name what you saw and where.",
     "inputSchema": _schema({"group": _S, "verdict": {**_S, "enum": list(nemesis.AGENT_VERDICTS)}, "reason": _S, "severity": {**_S, "enum": list(nemesis.SEVERITIES[:4]), "description": "for a real finding, how bad it is here, when that differs from the scanner's rating"},
                             "relied_on": {**_S, "description": "other files that decided it, one path per line, such as the one holding the check that makes this safe. When one changes, the finding comes back to you"}}, ["group", "verdict", "reason"])},
    {"name": "report", "description": "Record a real problem you found by reading that no scanner named.",
     "inputSchema": _schema({"repo": _REPO, "path": _S, "line": _I, "quote": {**_S, "description": "the code that is wrong, copied from what `read` shows without the line number; it has to start within three lines of `line`"}, "title": _S, "severity": {**_S, "enum": list(nemesis.SEVERITIES[:4])}, "reason": {**_S, "description": "who could do what, and why nothing stops them"}},
                            ["repo", "path", "line", "quote", "title", "severity", "reason"])},
]
_ARGS = {t["name"]: (t["inputSchema"]["properties"], set(t["inputSchema"]["required"])) for t in TOOLS}


class Tools:
    def __init__(self, store: nemesis.Store) -> None:
        self.store = store

    def summary(self) -> Any:
        return self.store.summary()

    def pending(self, repo: str = "", limit: int = 20) -> Any:
        rows = self.store.groups(verdicts=["new"], repo=repo)
        shown = rows[:max(1, min(limit, 50))]
        keep = ("repo", "visibility", "tool", "rule", "severity", "path", "line", "findings")
        known = self.store.known_values()
        return {"groups": [{"group": r["grp"], "title": self.store.mask(r["title"], known), **{k: r[k] for k in keep}} for r in shown], "left": len(rows) - len(shown)}

    def group(self, group: str) -> Any:
        rows = self.store.group(group)
        keep = ("path", "line", "commit_sha", "title", "detail", "present", "unchecked", "verdict", "reason", "decided_by")
        head = {k: rows[0][k] for k in ("repo", "tool", "rule", "severity")}
        known = self.store.known_values()  # a reason may be older than what the scanners have found since
        shown = [{**{k: r[k] for k in keep}, **{k: self.store.mask(r[k], known) for k in ("title", "reason")}} for r in rows[:20]]
        return {**head, "findings": shown, "more": max(0, len(rows) - 20)}

    def read(self, repo: str, path: str, start: int = 1, lines: int = 80, commit: str = "") -> Any:
        return nemesis.read(self.store, repo, path, start, lines, commit)

    def search(self, repo: str, pattern: str, path: str = "") -> Any:
        return nemesis.search(self.store, repo, pattern, path)

    def decide(self, group: str, verdict: str, reason: str, severity: str = "", relied_on: str = "") -> Any:
        files = [p.strip() for p in relied_on.splitlines() if p.strip()]
        return {"decided": nemesis.judge(self.store, group, verdict, reason, severity, files)}

    def report(self, repo: str, path: str, line: int, quote: str, title: str, severity: str, reason: str) -> Any:
        blob = nemesis.head(self.store, repo).get(path)
        if blob is None:
            raise nemesis.NemesisError(f"{repo} has no file {path}")
        line = nemesis.find_quote(self.store, repo, path, line, quote)
        return {"group": self.store.report(repo, path, line, title, severity, reason, blob)}


def call(tools: Tools, name: str, args: Any) -> tuple[str, bool]:
    """(text, is_error) for one tools/call."""
    if name not in _ARGS:
        return f"unknown tool {name}", True
    props, required = _ARGS[name]
    if not isinstance(args, dict) or set(args) - set(props) or required - set(args):
        return f"{name} takes {sorted(props)}, requires {sorted(required)}", True
    for k, v in args.items():
        if not isinstance(v, int if props[k]["type"] == "integer" else str) or isinstance(v, bool):
            return f"{k} must be {'a whole number' if props[k]['type'] == 'integer' else 'text'}", True
    fn: Callable[..., Any] = getattr(tools, name)
    try:
        result = fn(**args)
    except nemesis.NemesisError as exc:
        return str(exc), True
    except Exception as exc:  # noqa: BLE001 -- a tool never takes the server down
        return f"{name} failed: {type(exc).__name__}", True
    return (result if isinstance(result, str) else json.dumps(result)), False


def handle(tools: Tools, msg: Any) -> dict[str, Any] | None:
    """One JSON-RPC message in, the response out (None for a notification)."""
    if not isinstance(msg, dict) or "method" not in msg:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid, params = msg["method"], msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "ergon-nemesis", "version": "0.1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        text, is_error = call(tools, str(params.get("name")), params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    home = os.environ.get("ERGON_STORE", "")
    if not home or not (Path(home) / "findings.db").is_file():
        print("ergon.nemesis_mcp: ERGON_STORE names no folder with findings; run `ergon nemesis scan` first",
              file=sys.stderr)
        return 2
    tools = Tools(nemesis.Store(Path(home)))
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(tools, json.loads(line))
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            print(json.dumps(reply), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
