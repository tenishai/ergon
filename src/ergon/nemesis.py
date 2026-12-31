"""Nemesis, the security Fury: scan whole repositories, and remember what was decided.

The Fates judge one pull request before it merges. Nemesis looks at what is already there:
keys left in history, packages that became vulnerable after they merged, risky code. This
module is the part with no model in it:

- `scan` clones or refreshes the configured repositories and runs four scanners over them:
  gitleaks and trufflehog (secrets, all history and pull request heads), semgrep (current
  code) and osv-scanner (locked packages);
- `Store` keeps every finding in one SQLite file with the verdict on it, so nothing is
  judged twice.

`nemesis_mcp` serves the store to the agent (archetypes/nemesis/), which reads only findings
with no verdict. Telling people, and turning findings into issues, are not here: a consumer reads
`ergon nemesis list --json`, where `route` says what may be said in public.

**A secret a scanner finds is stored only as a keyed hash** (to recognise it again), 12 bits of a
checksum of its first characters, and a few features (length, entropy). Its raw match stays in this process's memory. Text read from a
repository's files passes through `Store.mask`, which hides the values the secret scanners found and
whatever `mask` knows by its shape. What has no known shape gets through when no scanner found it, when
it is under MIN_KNOWN characters, or when it is run together with other letters or digits, so
don't treat what the agent sees, or writes in a reason, as free of them. No key is ever tried
against the service that issued it.
"""

from __future__ import annotations

import bisect
import fcntl
import fnmatch
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tomllib
import zlib
from collections import Counter
from collections.abc import Container, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("ergon.nemesis")

SECRET_TOOLS = ("gitleaks", "trufflehog")
CODE_TOOLS = ("semgrep", "osv-scanner")
TOOLS = (*SECRET_TOOLS, *CODE_TOOLS)
#: What the agent may decide. `accepted` (a real problem we live with) is a person's call.
AGENT_VERDICTS = ("real", "fixture", "false_alarm", "unsure", "fixed")
DISMISSALS = ("fixture", "false_alarm")
VERDICTS = (*AGENT_VERDICTS, "accepted")
#: How the reason starts when a finding called fixed is found again.
CAME_BACK = "Came back after being called fixed: "
#: The path given to a secret in a commit message.
NO_FILE = "(commit message)"
SEVERITIES = ("critical", "high", "medium", "low", "unknown")
#: SQL for the place in SEVERITIES of the worst one among findings `f`: the judge's where one was given, else the scanner's.
_WORST = ("MIN(CASE COALESCE(NULLIF(f.judged, ''), f.severity) "
          + " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(SEVERITIES)) + " END)")
#: Pinned, so a scan changes when we change it. `[images]` in the config file overrides one.
IMAGES = {
    "gitleaks": "zricethezav/gitleaks:v8.30.1",
    "trufflehog": "trufflesecurity/trufflehog:3.101.0",
    "semgrep": "semgrep/semgrep:1.189.0",
    "osv-scanner": "ghcr.io/google/osv-scanner:v2.8.1",
}
#: How far from the line she names a quote may be.
QUOTE_NEAR = 3
_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+")


class NemesisError(Exception):
    """A refusal or failure to show as it is."""


# -- config ------------------------------------------------------------------------

@dataclass(frozen=True)
class Known:
    """Findings a person has already explained, e.g. a folder of made-up test keys."""
    repo: str
    path: str
    reason: str
    tool: str = "*"

    def covers(self, repo: str, tool: str, path: str) -> bool:
        return (fnmatch.fnmatchcase(repo, self.repo) and fnmatch.fnmatchcase(path, self.path)
                and fnmatch.fnmatchcase(tool, self.tool))


@dataclass(frozen=True)
class Config:
    owner: str = ""
    repos: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    runner: str = "native"
    images: dict[str, str] = field(default_factory=lambda: dict(IMAGES))
    known: tuple[Known, ...] = ()


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise NemesisError(f"no {path}: write one with `owner = \"<github owner>\"` or `repos = [...]`") from None
    except tomllib.TOMLDecodeError as exc:
        raise NemesisError(f"{path}: {exc}") from None
    extra = set(raw) - {"owner", "repos", "exclude", "runner", "images", "known"}
    if extra:
        raise NemesisError(f"{path}: unknown keys {sorted(extra)}")
    repos, exclude = tuple(raw.get("repos", ())), tuple(raw.get("exclude", ()))
    owner, runner = raw.get("owner", ""), raw.get("runner", "native")
    if bool(owner) == bool(repos):
        raise NemesisError(f"{path}: give one of owner or repos")
    for name in repos:
        _check_repo(name)
    if runner not in ("native", "docker"):
        raise NemesisError(f"{path}: runner must be native or docker, got {runner!r}")
    images = raw.get("images", {})
    if set(images) - set(TOOLS):
        raise NemesisError(f"{path}: [images] takes {', '.join(TOOLS)}")
    known = []
    for k in raw.get("known", ()):
        if set(k) - {"repo", "path", "reason", "tool"} or not all(k.get(f) for f in ("repo", "path", "reason")):
            raise NemesisError(f"{path}: each [[known]] needs repo, path and reason, and may name a tool")
        known.append(Known(**k))
    return Config(owner, repos, exclude, runner, {**IMAGES, **images}, tuple(known))


def _check_repo(name: str) -> str:
    if not isinstance(name, str) or not _REPO.fullmatch(name) or name.endswith(("/.", "/..")):
        raise NemesisError(f"not an owner/name repository: {name!r}")
    return name


# -- masking secrets ---------------------------------------------------------

_URL_PASSWORD = re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@\"']*:)([^@\s\"']+)(@)", re.I)
_PEM = re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)(.*?)(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_ASSIGNED = re.compile(r"((?:api[_-]?key|passw(?:or)?d|secret|token|credential)\w*[\"']?\s*[:=]\s*[\"'])([^\"'\n]+)([\"'])", re.I)
_ENV_LINE = re.compile(r"^([^\w\n]*(?:\d+:)?[^\S\n]*(?:export )?[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSW|PWD|CREDENTIAL)[A-Z0-9_]*\s*=\s*)([^\s\"'$]{4,})", re.M)
_YAML_LINE = re.compile(r"((?:passw(?:or)?d|secret|token|api[_-]?key)\w*:\s+)(?=[^\s\"']*[\d!@#%^&*])([^\s\"'(){}\[\],]{5,})", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)(\s+)(?=[^\s\"']*\d)([A-Za-z0-9+/_.=~-]{8,})")
_LONG = re.compile(r"[A-Za-z0-9+/_=-]{16,}")


def entropy(value: str) -> float:
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in Counter(value).values()) if n else 0.0


def _looks_random(token: str) -> bool:
    """Digits and letters mixed inside one run, which names and file paths rarely have."""
    return any(len(p) >= 8 and any(c.isdigit() for c in p) and any(c.isalpha() for c in p) and entropy(p) >= 2.7
               for p in re.split(r"[_/=+-]+", token))


#: Each shape but `_LONG`, and the group that holds the secret itself.
_SHAPES = ((_PEM, 2), (_URL_PASSWORD, 2), (_ASSIGNED, 2), (_BEARER, 3), (_ENV_LINE, 2), (_YAML_LINE, 2))


def mask(text: str, known: Iterable[tuple[int, int]] = ()) -> str:
    """`text` with anything shaped like a credential replaced, and the `known` stretches of it. It errs
    towards hiding: a commit hash goes too. Every line keeps its number.

    What to hide is settled on the text as it was. Hiding a known value first would leave the rest of a
    longer credential too short to recognise."""
    shaped = [m.span(group) for shape, group in _SHAPES for m in shape.finditer(text)]
    starts = [start for start, _ in sorted(shaped)]
    # A run that holds one of those is mostly the name in front of it, as in API_KEY=...
    runs = [m.span() for m in _LONG.finditer(text) if _looks_random(m[0])
            and bisect.bisect_left(starts, m.start()) == bisect.bisect_left(starts, m.end())]
    out, done = [], 0
    for start, end in _joined([*shaped, *runs, *known]):
        out += [text[done:start], f"<masked:{end - start}>", "\n" * text.count("\n", start, end)]
        done = end
    out.append(text[done:])
    return _LONG.sub(lambda m: f"<masked:{len(m[0])}>" if _looks_random(m[0]) else m[0], "".join(out))


def _joined(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """The spans in order, those that overlap made one."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        elif end > start:
            out.append((start, end))
    return out


def features(value: str) -> dict[str, Any]:
    """What a judge may know about a secret without seeing it."""
    low = value.lower()
    return {
        "length": len(value),
        "entropy": round(entropy(value), 1),
        "placeholder_words": sorted(w for w in ("example", "test", "fake", "dummy", "placeholder", "changeme",
                                                "xxxx", "1234", "abcd", "hunter2", "redacted") if w in low),
        "only_words": bool(re.fullmatch(r"[A-Za-z]+(?:[ ._-]+[A-Za-z]+)*", value)),
        "is_a_variable": bool(re.search(r"\$\{?\w|\{\w*\}|<\w+>|%s", value)),
    }


# -- the store ----------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (name TEXT PRIMARY KEY, visibility TEXT NOT NULL, archived INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scans (
  repo TEXT NOT NULL, tool TEXT NOT NULL, digest TEXT NOT NULL, at TEXT NOT NULL, note TEXT NOT NULL,
  PRIMARY KEY (repo, tool));
CREATE TABLE IF NOT EXISTS findings (
  id TEXT PRIMARY KEY, grp TEXT NOT NULL, repo TEXT NOT NULL, tool TEXT NOT NULL, rule TEXT NOT NULL,
  severity TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL, commit_sha TEXT NOT NULL,
  title TEXT NOT NULL, detail TEXT NOT NULL, present INTEGER NOT NULL,
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT 'new', reason TEXT NOT NULL DEFAULT '',
  decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '',
  judged TEXT NOT NULL DEFAULT '', blob TEXT NOT NULL DEFAULT '', unchecked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS opened (
  repo TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (repo, path, blob));
CREATE TABLE IF NOT EXISTS relies (
  grp TEXT NOT NULL, repo TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL, PRIMARY KEY (grp, path));
CREATE TABLE IF NOT EXISTS secret_values (hash TEXT PRIMARY KEY, length INTEGER NOT NULL, start INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS findings_grp ON findings (grp);
"""


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    path: str
    line: int
    title: str
    #: What makes it the same finding next time: never a line number, which moves.
    identity: str
    commit: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    #: Of a secret, `_start` of its value.
    start: int = 0


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: A shorter value is too likely to be an ordinary word in the code.
MIN_KNOWN = 6
#: Changes when a scan starts keeping something more, so that history is read again once.
_KEEPS = "2"


def _value_hash(key: bytes, value: str) -> str:
    return hmac.digest(key, value.encode(), "sha256").hex()


def _start(value: str) -> int:
    """12 bits of a value's first characters: enough to skip nearly all of a text without hashing it,
    and too few to tell what they were."""
    return zlib.crc32(value[:MIN_KNOWN].encode()) & 0xFFF


class Store:
    """Every finding and the verdict on it, in <home>/findings.db (mode 600)."""

    def __init__(self, home: Path) -> None:
        self.home = home
        home.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)
        path = home / "findings.db"
        path.touch(mode=0o600)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    @property
    def clones(self) -> Path:
        return self.home / "clones"

    def value_key(self) -> bytes:
        """The key secret values are hashed under, so findings.db alone can't confirm a guess (`_start` can rule one out)."""
        path = self.home / "value.key"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return path.read_bytes()
        with os.fdopen(fd, "wb") as f:
            key = secrets.token_bytes(32)
            f.write(key)
        return key

    def known_values(self) -> dict[int, dict[int, set[str]]]:
        """How a value starts (`_start`), to its length, to hashes: the values the secret scanners found."""
        known: dict[int, dict[int, set[str]]] = {}
        for r in self.db.execute("SELECT * FROM secret_values ORDER BY length DESC"):
            known.setdefault(r["start"], {}).setdefault(r["length"], set()).add(r["hash"])
        return known

    def mask(self, text: str, known: Mapping[int, Mapping[int, Container[str]]] | None = None) -> str:
        """`text` without the values the secret scanners found in any repository of the set, or anything
        `mask` knows by its shape. Only the values' hashes are kept, so each stretch of the text that is as
        long as one, starts like it, and doesn't start or end inside a word, is hashed and looked up."""
        if known is None:
            known = self.known_values()
        if known:
            key, n, found = self.value_key(), len(text), []
            # After a backslash, a letter is an escape such as \n, not the start of the word.
            edge = [i == 0 or i == n or not (text[i - 1].isalnum() and text[i].isalnum()) or i > 1 and text[i - 2] == "\\"
                    for i in range(n + 1)]
            for i in range(n):
                if not edge[i]:
                    continue
                for size, hashes in known.get(_start(text[i:i + MIN_KNOWN]), {}).items():  # longest first
                    if i + size <= n and edge[i + size] and _value_hash(key, text[i:i + size]) in hashes:
                        found.append((i, i + size))  # one that overlaps it still counts: mask() joins them
                        break
            return mask(text, found)
        return mask(text)

    def set_repos(self, repos: Iterable[tuple[str, str, bool]]) -> None:
        with self.db:
            for name, visibility, archived in repos:
                self.db.execute("INSERT INTO repos VALUES (?,?,?) ON CONFLICT (name) DO UPDATE SET "
                                "visibility = excluded.visibility, archived = excluded.archived",
                                (_check_repo(name), visibility.lower(), int(archived)))

    def repos(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM repos ORDER BY name").fetchall()

    def scanned(self, repo: str, tool: str) -> str:
        row = self.db.execute("SELECT digest FROM scans WHERE repo = ? AND tool = ?", (repo, tool)).fetchone()
        return row["digest"] if row else ""

    def notes(self, since: str, repo: str = "") -> list[str]:
        """What the scans that finished since then say they couldn't check in full."""
        return [f"{r['repo']}: {r['tool']}: {r['note']}" for r in self.db.execute(
            "SELECT * FROM scans WHERE note <> '' AND at >= ? AND ? IN ('', repo) ORDER BY repo, tool", (since, repo))]

    def record(self, repo: str, tool: str, found: Iterable[Finding], *, digest: str = "", note: str = "",
               known: Iterable[Known] = (), tree: Mapping[str, str] | None = None, skipped: Container[str] = (),
               commits: Container[str] = ()) -> int:
        """One finished scan of one repo. What it no longer finds is marked absent, with its verdict
        kept in case it comes back. Returns how many findings are new. Never call it for a scan
        that failed: that would mark everything absent.

        A finding that went away with nothing to explain it is kept and marked unchecked: its file
        (`tree`, path to content hash) is the same as before or was `skipped`, or the commit
        holding the secret is still among `commits`."""
        now, new, known, tree = _now(), 0, tuple(known), tree or {}
        with self.db:
            before = self.db.execute("SELECT id, path, blob, commit_sha FROM findings WHERE present = 1 AND repo = ? "
                                     "AND tool = ?", (repo, tool)).fetchall()
            self.db.execute("UPDATE findings SET present = 0 WHERE repo = ? AND tool = ?", (repo, tool))
            for f in found:
                if tool in SECRET_TOOLS and f.detail.get("length", 0) >= MIN_KNOWN:
                    self.db.execute("INSERT OR IGNORE INTO secret_values VALUES (?,?,?)", (f.identity, f.detail["length"], f.start))
                fid = _digest(repo, tool, f.rule, f.path, f.identity)[:16]
                grp = _digest(repo, tool, f.rule, f.path)[:12]
                cur = self.db.execute(
                    "INSERT INTO findings (id, grp, repo, tool, rule, severity, path, line, commit_sha, title, detail, "
                    "present, first_seen, last_seen, blob) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?,?) ON CONFLICT (id) DO NOTHING",
                    (fid, grp, repo, tool, f.rule, f.severity, f.path, f.line, f.commit, f.title,
                     json.dumps(f.detail), now, now, tree.get(f.path, "")))
                if not cur.rowcount:
                    self.db.execute("UPDATE findings SET present = 1, unchecked = 0, last_seen = ?, line = ?, severity = ?, "
                                    "title = ?, blob = ? WHERE id = ?", (now, f.line, f.severity, f.title, tree.get(f.path, ""), fid))
                    # Whoever called it fixed, it isn't: it is anyone's to judge again.
                    self.db.execute("UPDATE findings SET verdict = 'new', decided_by = '', reason = ? || reason "
                                    "WHERE id = ? AND verdict = 'fixed'", (CAME_BACK, fid))
                    continue
                new += 1
                for k in known:
                    if k.covers(repo, tool, f.path):
                        self.db.execute("UPDATE findings SET verdict = 'fixture', reason = ?, decided_by = 'config', "
                                        "decided_at = ? WHERE id = ?", (k.reason, now, fid))
                        new -= 1
                        break
            for r in before:
                now_blob = tree.get(r["path"], "")
                if (r["commit_sha"] in commits if tool in SECRET_TOOLS
                        else now_blob and (now_blob == r["blob"] or r["path"] in skipped)):
                    self.db.execute("UPDATE findings SET present = 1, unchecked = 1 WHERE id = ? AND present = 0",
                                    (r["id"],))
            self.db.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?)", (repo, tool, digest, now, note))
        return new

    def report(self, repo: str, path: str, line: int, title: str, severity: str, reason: str, blob: str = "") -> str:
        """A problem the agent found by reading, which no scanner named. Returns its group."""
        self.visibility(repo)
        title, reason = self.mask(title), self.mask(reason)
        if severity not in SEVERITIES[:4]:
            raise NemesisError(f"severity must be one of {', '.join(SEVERITIES[:4])}")
        rule, now = "read", _now()
        fid, grp = _digest(repo, "nemesis", rule, path, title)[:16], _digest(repo, "nemesis", rule, path, title)[:12]
        with self.db:
            self.db.execute(
                "INSERT INTO findings (id, grp, repo, tool, rule, severity, path, line, commit_sha, title, detail, present, "
                "first_seen, last_seen, verdict, reason, decided_by, decided_at, judged) "
                "VALUES (?,?,?,?,?,?,?,?,'',?,'{}',1,?,?,'real',?,'nemesis',?,?) "
                "ON CONFLICT (id) DO UPDATE SET last_seen = excluded.last_seen, line = excluded.line",
                (fid, grp, repo, "nemesis", rule, severity, path, line, title, now, now, reason, now, severity))
            # Fixed once, and found again.
            self.db.execute("UPDATE findings SET present = 1, verdict = 'real', reason = ?, decided_by = 'nemesis', "
                            "decided_at = ? WHERE id = ? AND verdict = 'fixed'", (reason, now, fid))
            if blob:
                self.db.execute("INSERT OR REPLACE INTO relies VALUES (?,?,?,?)", (grp, repo, path, blob))
        return grp

    def saw(self, repo: str, files: Mapping[str, str]) -> None:
        """The agent was shown lines of these files (path to content hash)."""
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO opened VALUES (?,?,?,?)",
                                [(repo, p, b, _now()) for p, b in files.items()])

    def opened(self, repo: str) -> set[tuple[str, str]]:
        return {(r["path"], r["blob"]) for r in self.db.execute("SELECT path, blob FROM opened WHERE repo = ?", (repo,))}

    def reopen(self, repo: str, tree: Mapping[str, str]) -> int:
        """Put back in the queue what the agent settled on files that have changed since: her
        dismissals of code and package findings, and the problems only she found, which no scanner
        looks for again. A person's decision stands, and so does one about a key: what is in the
        history doesn't change. Returns how many groups."""
        changed: dict[str, list[str]] = {}
        for r in self.db.execute(
                "SELECT DISTINCT r.grp, r.path, r.blob FROM relies r JOIN findings f ON f.grp = r.grp WHERE r.repo = ? "
                "AND f.present = 1 AND f.decided_by = 'nemesis' AND (f.tool = 'nemesis' OR "
                "(f.tool IN ('semgrep', 'osv-scanner') AND f.verdict IN ('fixture', 'false_alarm'))) ORDER BY r.path", (repo,)):
            if tree.get(r["path"], "") != r["blob"]:
                changed.setdefault(r["grp"], []).append(r["path"])
        with self.db:
            for grp, paths in changed.items():
                self.db.execute("UPDATE findings SET reason = 'Reopened: ' || ? || ' changed. Before that, ' || verdict || "
                                "': ' || reason, verdict = 'new', decided_by = '' "
                                "WHERE grp = ? AND present = 1 AND decided_by = 'nemesis'", (", ".join(paths), grp))
                self.db.execute("DELETE FROM relies WHERE grp = ?", (grp,))
            if changed:  # she has to look again, not remember
                self.db.execute("DELETE FROM opened WHERE repo = ?", (repo,))
        return len(changed)

    def visibility(self, repo: str) -> str:
        row = self.db.execute("SELECT visibility FROM repos WHERE name = ?", (repo,)).fetchone()
        if row is None:
            raise NemesisError(f"{repo} is not a repository Nemesis scans")
        return row["visibility"]

    def groups(self, *, verdicts: Iterable[str] = (), repo: str = "", limit: int = 0) -> list[dict[str, Any]]:
        """Findings still present, one row per repo, tool, rule and file, with the worst severity in
        it; worst first. A group whose findings were decided differently has a row for each verdict."""
        where, args = ["f.present = 1"], []
        if verdicts := tuple(verdicts):
            where.append(f"f.verdict IN ({','.join('?' * len(verdicts))})")
            args += verdicts
        if repo:
            where.append("f.repo = ?")
            args.append(repo)
        rows = self.db.execute(
            f"SELECT f.grp, f.repo, f.tool, f.rule, {_WORST} AS worst, f.path, f.verdict, f.reason, f.decided_by, "
            "MIN(f.line) AS line, MIN(f.title) AS title, MIN(f.first_seen) AS first_seen, COUNT(*) AS findings, "
            "SUM(f.unchecked) AS unchecked, "
            f"r.visibility FROM findings f LEFT JOIN repos r ON r.name = f.repo WHERE {' AND '.join(where)} "
            "GROUP BY f.grp, f.verdict, f.reason, f.decided_by ORDER BY worst, f.repo, f.path, f.rule", args).fetchall()
        out = [{**{k: r[k] for k in r.keys() if k != "worst"}, "severity": SEVERITIES[r["worst"]],
                "route": route(r["tool"], r["visibility"])} for r in rows]
        return out[:limit] if limit else out

    def group(self, grp: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM findings WHERE grp = ? ORDER BY present DESC, line", (grp,)).fetchall()
        if not rows:
            raise NemesisError(f"no group {grp}")
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    def decide(self, grp: str, verdict: str, reason: str, by: str, severity: str = "",
               relies: Mapping[str, str] | None = None) -> int:
        """Record a verdict on a group's present findings. A later finding in the same group starts
        undecided. The agent can't change what a person or the config file decided. `relies` is the
        files the verdict rests on, for `reopen`."""
        allowed = AGENT_VERDICTS if by == "nemesis" else VERDICTS
        if verdict not in allowed:
            raise NemesisError(f"verdict must be one of {', '.join(allowed)}")
        if severity and severity not in SEVERITIES[:4]:
            raise NemesisError(f"severity must be one of {', '.join(SEVERITIES[:4])}")
        if len(reason.strip()) < 15:
            raise NemesisError("say why, in a sentence: the reason is what the next reader has to go on")
        rows = [r for r in self.group(grp) if r["present"]]
        if verdict == "fixed" and any(r["tool"] != "nemesis" and not r["unchecked"] for r in rows):
            raise NemesisError("the scanner still finds this; it goes away by itself when a scan no longer does")
        keep = " AND decided_by IN ('', 'nemesis')" if by == "nemesis" else ""
        with self.db:
            n = self.db.execute("UPDATE findings SET verdict = ?, reason = ?, decided_by = ?, decided_at = ?, judged = ?, "
                                f"present = ? WHERE grp = ? AND present = 1{keep}",
                                (verdict, self.mask(reason.strip()), by, _now(), severity, verdict != "fixed", grp)).rowcount
            if n:
                self.db.execute("DELETE FROM relies WHERE grp = ?", (grp,))
                self.db.executemany("INSERT INTO relies VALUES (?,?,?,?)",
                                    [(grp, rows[0]["repo"], p, b) for p, b in (relies or {}).items()])
        if not n:
            raise NemesisError(f"nothing in group {grp} is yours to decide: a person settled it, or it is gone")
        return n

    def settled(self, since: str, repo: str = "") -> list[dict[str, str]]:
        """The groups the agent has given a verdict since then: group, severity and verdict."""
        rows = self.db.execute(f"SELECT grp, {_WORST} AS worst, verdict "
                               "FROM findings f WHERE decided_by = 'nemesis' AND decided_at >= ? AND ? IN ('', repo) "
                               "GROUP BY grp, verdict ORDER BY grp", (since, repo)).fetchall()
        return [{"grp": r["grp"], "severity": SEVERITIES[r["worst"]], "verdict": r["verdict"]} for r in rows]

    def summary(self) -> dict[str, Any]:
        rows = self.db.execute("SELECT verdict, COUNT(*) AS n, COUNT(DISTINCT grp) AS g FROM findings "
                               "WHERE present = 1 GROUP BY verdict").fetchall()
        scans = self.db.execute("SELECT tool, COUNT(*) AS repos, MIN(at) AS oldest FROM scans GROUP BY tool").fetchall()
        unchecked = self.db.execute("SELECT COUNT(DISTINCT grp) FROM findings WHERE present = 1 AND unchecked = 1").fetchone()[0]
        return {"repos": len(self.repos()), "unchecked_groups": unchecked,
                "verdicts": {r["verdict"]: {"findings": r["n"], "groups": r["g"]} for r in rows},
                "scans": {r["tool"]: {"repos": r["repos"], "oldest": r["oldest"]} for r in scans}}


def route(tool: str, visibility: str | None) -> str:
    """Where a finding may be written down. `private`: a leaked key wherever it is, and any flaw in
    a repository that isn't known to be private or internal, since a public issue would point attackers at it."""
    return "issue" if visibility in ("private", "internal") and tool not in SECRET_TOOLS else "private"


# -- reading a repository, for the agent ---------------------------------------------

def _git(clone: Path, *args: str, timeout: int = 60, ok: tuple[int, ...] = (0,)) -> str:
    try:
        p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                            "--literal-pathspecs", "-C", str(clone), *args],
                           capture_output=True, timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        raise NemesisError(f"git {args[0]} took longer than {timeout} seconds") from None
    if p.returncode not in ok:
        raise NemesisError(f"git {args[0]} failed: {mask(p.stderr.decode(errors='replace').strip())[:300]}")
    return p.stdout.decode(errors="replace")


def _clone(store: Store, repo: str) -> Path:
    store.visibility(repo)
    clone = store.clones / repo
    if not (clone / ".git").is_dir():
        raise NemesisError(f"no copy of {repo} here")
    return clone


def due_again(row: Mapping[str, Any]) -> bool:
    """An undecided group a person should see without asking: one she reported herself, or one that
    was called fixed and came back."""
    return row["tool"] == "nemesis" or row["reason"].startswith(CAME_BACK)


def head(store: Store, repo: str) -> dict[str, str]:
    """Each file of the current code and a hash of its content."""
    out = {}
    for row in _git(_clone(store, repo), "ls-tree", "-r", "-z", "HEAD").split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            out[path] = meta.split()[2]
    return out


def commit(store: Store, repo: str) -> str:
    """The commit of the current code, or "" for an empty repository."""
    return _git(_clone(store, repo), "rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)).strip()


def judge(store: Store, grp: str, verdict: str, reason: str, severity: str = "", relied_on: Iterable[str] = ()) -> int:
    """The agent's verdict. She can't dismiss a finding, or call one fixed, without having been
    shown its file, or another file she says settles it. For code and packages that means the file
    as it is now, unless it is gone; for a secret any commit's copy will do, and one in a commit message has no file."""
    first = next((r for r in store.group(grp) if r["present"]), None)
    if first is None:
        raise NemesisError(f"group {grp} is gone")
    repo, tool, path = first["repo"], first["tool"], first["path"]
    tree, opened = head(store, repo), store.opened(repo)
    relies = {}
    for p in relied_on:
        if p not in tree:
            raise NemesisError(f"relied_on: {repo} has no file {p}")
        if (p, tree[p]) not in opened:
            raise NemesisError(f"relied_on: you haven't opened {p} as it is now")
        relies[p] = tree[p]
    if verdict in (*DISMISSALS, "fixed") and not relies:
        seen = (path == NO_FILE or any(p == path for p, _ in opened) if tool in SECRET_TOOLS
                else path not in tree or (path, tree[path]) in opened)
        if not seen:
            raise NemesisError(f"read {path} first, or name the files you relied on")
    # A lock file changes too often to mean anything, and a new version is a new finding anyway.
    if tool in ("semgrep", "nemesis") and path in tree:
        relies[path] = tree[path]
    return store.decide(grp, verdict, reason, "nemesis", severity, relies)


def _masked_lines(store: Store, clone: Path, at: str) -> list[str]:
    """A file's lines, numbered as git numbers them. Always masked whole: a secret can span lines."""
    lines = store.mask(_git(clone, "show", at)).split("\n")
    return [x.removesuffix("\r") for x in (lines if lines[-1] else lines[:-1])]


def read(store: Store, repo: str, path: str, start: int = 1, lines: int = 80, commit: str = "") -> str:
    """Lines of a file as committed, masked. Read through git, so a link can't lead outside."""
    if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise NemesisError("commit must be a hash")
    clone, at = _clone(store, repo), f"{commit or 'HEAD'}:{path}"
    text = _masked_lines(store, clone, at)
    first, lines = max(1, start), max(1, min(lines, 400))
    out = [f"{n}: {line[:400]}" for n, line in enumerate(text, 1) if first <= n < first + lines]
    if out:
        store.saw(repo, {path: _git(clone, "rev-parse", at).strip()})
    return "\n".join(out) or f"{path} has {len(text)} lines"


def find_quote(store: Store, repo: str, path: str, line: int, quote: str) -> int:
    """The line where `quote` starts in the current file, as `read` shows it. It has to be within QUOTE_NEAR
    lines of `line`: a problem reported at a place that doesn't hold the code it describes isn't recorded."""
    def plain(text: str) -> str:
        return " ".join(text.split())
    want = plain(quote)
    if len(want) < 6:
        raise NemesisError("quote the code that is wrong, at least a few words of it")
    text = _masked_lines(store, _clone(store, repo), f"HEAD:{path}")
    size = len([x for x in quote.splitlines() if x.strip()])
    for at in sorted(range(max(1, line - QUOTE_NEAR), min(len(text), line + QUOTE_NEAR) + 1), key=lambda n: abs(n - line)):
        # Blank lines may sit between the quoted ones.
        rows = [x for x in text[at - 1:at - 1 + 2 * size + QUOTE_NEAR] if x.strip()][:size]
        # It has to start in the first of them, however she wrapped it.
        if text[at - 1].strip() and -1 < plain("\n".join(rows)).find(want) < len(plain(rows[0])):
            return at
    raise NemesisError(f"that quote isn't within {QUOTE_NEAR} lines of {path}:{line}. Read the file and quote it as shown, "
                       "without the line numbers")


def search(store: Store, repo: str, pattern: str, path: str = "") -> str:
    """Matches of an extended regular expression in the current code, masked; at most 100."""
    clone = _clone(store, repo)
    out = _git(clone, "grep", "-znIE", "-e", pattern, "HEAD", *(["--", path] if path else []), ok=(0, 1))
    # A path may hold a colon, which is why it ends with a NUL.
    found = [(m[1], int(m[2])) for m in re.finditer(r"^HEAD:([^\0]*)\0(\d+)[\0:]", out, re.M)]
    shown = found[:100]
    # git can't be asked for a file by a name that isn't UTF-8, since the name was changed to read it here.
    files = {p: _masked_lines(store, clone, f"HEAD:{p}") for p in dict.fromkeys(p for p, _ in shown) if "\ufffd" not in p}
    if files:
        tree = head(store, repo)
        store.saw(repo, {p: tree[p] for p in files})
    more = f"\n({len(found) - 100} more; narrow the pattern or give a path)" if len(found) > 100 else ""
    return "\n".join(f"{p}:{n}:{files[p][n - 1][:300] if p in files else '(not shown: the file name is not UTF-8)'}" for p, n in shown) + more or "no match"


# -- the scanners -------------------------------------------------------------------

_SAFE_DIR = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}


def argv(cfg: Config, tool: str, source: Path, inside: str = "/src") -> list[str]:
    """How to run a scanner over `source`, which it sees as `inside` in docker and at its real path
    when native. The secret scanners get no network in docker: nothing they find can leave."""
    src = inside if cfg.runner == "docker" else str(source)
    args = {
        "gitleaks": ["git", src, "--log-opts=--all", "--no-banner", "--report-format", "json", "--report-path", "-"],
        "trufflehog": ["git", f"file://{src}", "--no-verification", "--no-update", "--json"],
        "semgrep": ["semgrep", "scan", "--metrics=off", "--disable-version-check", "--no-git-ignore",
                    "--config", "p/default", "--json", "--quiet", src],
        "osv-scanner": ["scan", "source", "-r", "--offline-vulnerabilities", "--download-offline-databases",
                        "--no-ignore", "--format", "json", src],
    }[tool]
    if cfg.runner == "native":
        return args if tool == "semgrep" else [tool, *args]
    net = ["--network", "none"] if tool in SECRET_TOOLS else []
    env = [x for k, v in _SAFE_DIR.items() for x in ("-e", f"{k}={v}")]
    return ["docker", "run", "--rm", *net, *env, "-v", f"{source}:{inside}:ro", cfg.images[tool], *args]


#: Exit codes that mean the scan finished. gitleaks and osv-scanner use 1 for "found some";
#: osv-scanner uses 128 for "no lockfiles here".
_FINISHED = {"gitleaks": (0, 1), "trufflehog": (0,), "semgrep": (0,), "osv-scanner": (0, 1, 128)}


def run_tool(cfg: Config, tool: str, source: Path, timeout: int, inside: str = "/src") -> str:
    log.debug("running %s over %s", tool, source)
    # A scanner reads other people's files and needs no token of ours.
    env = {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}
    try:
        p = subprocess.run(argv(cfg, tool, source, inside), capture_output=True, timeout=timeout,
                           env={**env, **_SAFE_DIR})
    except FileNotFoundError as exc:
        raise NemesisError(f"{tool}: {exc.filename} is not installed") from None
    except subprocess.TimeoutExpired:
        raise NemesisError(f"{tool} took longer than {timeout} seconds") from None
    out = p.stdout.decode(errors="replace")
    if p.returncode not in _FINISHED[tool]:
        # stderr can quote a match, so it is masked like everything else.
        raise NemesisError(f"{tool} exited {p.returncode}: {mask(p.stderr.decode(errors='replace'))[-300:].strip()}")
    if p.returncode == 1 and not out.strip():
        raise NemesisError(f"{tool} exited 1 with no report: {mask(p.stderr.decode(errors='replace'))[-300:].strip()}")
    return out


def _secret(key: bytes, rule: str, path: str, line: int, commit: str, value: str, title: str) -> Finding:
    return Finding(rule, "high", path, line, title, _value_hash(key, value),
                   commit, features(value), _start(value))


def parse_gitleaks(text: str, key: bytes) -> list[Finding]:
    return [_secret(key, r["RuleID"], r["File"], int(r["StartLine"]), r["Commit"], r["Secret"], r["Description"])
            for r in json.loads(text or "[]") or []]


def parse_trufflehog(text: str, key: bytes) -> list[Finding]:
    out = []
    for row in text.splitlines():
        r = json.loads(row) if row.startswith("{") else {}
        if "DetectorName" not in r:
            continue  # its own log lines share stdout with some versions
        at = r["SourceMetadata"]["Data"]["Git"]
        # A hit in a commit message has no file.
        out.append(_secret(key, r["DetectorName"], at.get("file") or NO_FILE, int(at.get("line") or 0),
                           at["commit"], r["Raw"], f"{r['DetectorName']} credential"))
    return out


def _split(path: str, root: str) -> tuple[str, str]:
    """(owner/name, path in the repo) of a path the scanner printed under the clones folder."""
    owner, name, rest = path.removeprefix(root).lstrip("/").split("/", 2)
    return f"{owner}/{name}", rest


_SEMGREP_SEVERITY = {"CRITICAL": "critical", "ERROR": "high", "HIGH": "high", "WARNING": "medium",
                     "MEDIUM": "medium", "INFO": "low", "LOW": "low"}


def parse_semgrep(text: str, root: str, clones: Path) -> tuple[dict[str, list[Finding]], dict[str, set[str]]]:
    """(findings by repo, files by repo that semgrep couldn't check in full)."""
    raw = json.loads(text)
    out: dict[str, list[Finding]] = {}
    seen: Counter[tuple[str, ...]] = Counter()
    for r in raw["results"]:
        repo, path = _split(r["path"], root)
        start, end = r["start"]["line"], r["end"]["line"]
        # Known again by the matched text, not its line number; the count tells twins apart.
        source = (clones / repo / path).read_text(errors="replace").splitlines()[start - 1:end]
        text_id = _digest(*(" ".join(s.split()) for s in source))
        same = (repo, r["check_id"], path, text_id)
        seen[same] += 1
        extra = r["extra"]
        meta, rule = extra.get("metadata", {}), r["check_id"].rsplit(".", 1)[-1]
        # Never the rule's message: semgrep fills it with the matched code, so it can hold a password
        # `mask` wouldn't know. The rule's name and metadata are the same for every match.
        cwe = meta.get("cwe") or ()
        title = "; ".join([rule.replace("-", " "), *([cwe] if isinstance(cwe, str) else cwe)])
        out.setdefault(repo, []).append(Finding(
            rule, _SEMGREP_SEVERITY.get(extra["severity"], "unknown"), path, start,
            title[:300], f"{text_id}:{seen[same]}", "",
            {"check": r["check_id"], "confidence": meta.get("confidence", "")}))
    skipped: dict[str, set[str]] = {}
    for e in raw.get("errors", ()):
        if str(e.get("path", "")).startswith(root):
            repo, path = _split(e["path"], root)
            skipped.setdefault(repo, set()).add(path)
    return out, skipped


def _score(value: str) -> str:
    try:
        n = float(value)
    except ValueError:
        return "unknown"
    return "critical" if n >= 9 else "high" if n >= 7 else "medium" if n >= 4 else "low"


def parse_osv(text: str, root: str) -> dict[str, list[Finding]]:
    out: dict[str, list[Finding]] = {}
    for result in (json.loads(text).get("results") or []) if text.strip() else []:
        repo, path = _split(result["source"]["path"], root)
        for entry in result["packages"]:
            pkg = entry["package"]
            vulns = {v["id"]: v for v in entry.get("vulnerabilities", ())}
            for g in entry.get("groups", ()):
                v = vulns.get(g["ids"][0], {})
                fixed = sorted({e["fixed"] for a in v.get("affected", ()) for r in a.get("ranges", ())
                                for e in r.get("events", ()) if "fixed" in e})
                out.setdefault(repo, []).append(Finding(
                    pkg["name"], _score(g.get("max_severity", "")), path, 0,
                    f"{pkg['name']} {pkg['version']}: {v.get('summary') or g['ids'][0]}"[:300],
                    f"{pkg['version']}:{g['ids'][0]}", "",
                    {"version": pkg["version"], "advisories": g.get("aliases") or g["ids"], "fixed_in": fixed}))
    return out


# -- a scan -------------------------------------------------------------------------

def covers(cfg: Config, repo: str) -> bool:
    """Whether the config file asks for this repository. GitHub ignores the case of a name."""
    low = repo.casefold()
    asked = low.split("/")[0] == cfg.owner.casefold() if cfg.owner else low in {r.casefold() for r in cfg.repos}
    return asked and not _excluded(cfg, repo)


def _excluded(cfg: Config, repo: str) -> bool:
    return any(fnmatch.fnmatchcase(repo.casefold(), x.casefold()) for x in cfg.exclude)


def discover(cfg: Config, only: str = "") -> list[tuple[str, str, bool]]:
    """(owner/name, visibility, archived) of each repository to scan, from `gh`; or of `only` one."""
    if only:
        if not covers(cfg, _check_repo(only)):
            raise NemesisError(f"nemesis.toml doesn't cover {only}")
        cfg = Config(repos=(only,))
    fields = "nameWithOwner,visibility,isArchived"
    cmds = ([["gh", "repo", "list", cfg.owner, "-L", "1000", "--json", fields]] if cfg.owner
            else [["gh", "repo", "view", r, "--json", fields] for r in cfg.repos])
    out = []
    for cmd in cmds:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if p.returncode:
            raise NemesisError(f"{' '.join(cmd[:3])} failed: {mask(p.stderr.strip())[:300]}")
        rows = json.loads(p.stdout)
        out += [(r["nameWithOwner"], r["visibility"], r["isArchived"]) for r in (rows if cfg.owner else [rows])]
    return [r for r in out if not any(fnmatch.fnmatchcase(r[0], x) for x in cfg.exclude)]


def fetch(store: Store, repo: str, url: str = "") -> None:
    """Every branch and pull request head, with the default branch checked out."""
    clone = store.clones / _check_repo(repo)
    if not (clone / ".git").is_dir():
        clone.parent.mkdir(parents=True, exist_ok=True)
        _git(clone.parent, "clone", "-q", "--no-checkout", url or f"https://github.com/{repo}.git", clone.name,
             timeout=900)
    _git(clone, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*",
         "+refs/pull/*/head:refs/remotes/pr/*", timeout=900)
    _git(clone, "remote", "set-head", "origin", "--auto", ok=(0, 1, 128))
    if _git(clone, "for-each-ref", "--count=1", "refs/remotes"):  # an empty repository has nothing to check out
        _git(clone, "checkout", "-q", "-f", "--detach", "refs/remotes/origin/HEAD", timeout=300)


def scan(store: Store, cfg: Config, *, refresh: bool = True, full: bool = False, jobs: int = 4,
         only: str = "") -> tuple[int, list[str]]:
    """Scan everything, or `only` one repository. (findings new since last time, what went wrong).
    One repository or scanner failing doesn't stop the rest, and never marks its findings absent.
    One scan at a time: two would fetch into the same copies."""
    with open(store.home / "scan.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NemesisError("another scan of this set is running") from None
        return _scan(store, cfg, refresh, full, jobs, only)


def _scan(store: Store, cfg: Config, refresh: bool, full: bool, jobs: int, only: str) -> tuple[int, list[str]]:
    if refresh:
        store.set_repos(discover(cfg, only))
    names = [r["name"] for r in store.repos() if not _excluded(cfg, r["name"])
             and (not only or r["name"].casefold() == only.casefold())]
    if not names:
        raise NemesisError("no repositories to scan")
    problems: list[str] = []
    key, new = store.value_key(), 0

    def attempt(fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except (NemesisError, ValueError, KeyError, OSError) as exc:
            return exc if isinstance(exc, NemesisError) else NemesisError(f"{type(exc).__name__} reading the report")

    stale: set[str] = set()
    with ThreadPoolExecutor(jobs) as pool:
        if refresh:
            for name, err in zip(names, pool.map(lambda n: attempt(fetch, store, n), names), strict=True):
                if err:
                    problems.append(f"{name}: not refreshed: {err}")
                    stale.add(name)
        ready = [n for n in names if (store.clones / n / ".git").is_dir()]
        problems += [f"{n}: no copy to scan" for n in names if n not in ready and n not in stale]
        refs = {n: _git(store.clones / n, "for-each-ref", "--format=%(objectname) %(refname)") for n in ready}
        todo = [(n, t, _digest(refs[n], cfg.images[t], _KEEPS)) for n in ready if refs[n] for t in SECRET_TOOLS]
        trees = {n: head(store, n) for n in ready if refs[n]}
        # The same history and scanner give the same answer.
        todo = [x for x in todo if full or store.scanned(x[0], x[1]) != x[2]]
        parsers = {"gitleaks": parse_gitleaks, "trufflehog": parse_trufflehog}

        def secrets_in(job: tuple[str, str, str]) -> Any:
            return attempt(lambda: parsers[job[1]](run_tool(cfg, job[1], store.clones / job[0], 1800), key))

        for (name, tool, digest), got in zip(todo, pool.map(secrets_in, todo), strict=True):
            if isinstance(got, NemesisError):
                problems.append(f"{name}: {tool}: {got}")
                continue
            commits = set(_git(store.clones / name, "rev-list", "--all", timeout=300).split())
            new += store.record(name, tool, got, digest=digest, known=cfg.known, commits=commits)
    root = "/src" if cfg.runner == "docker" else str(store.clones)
    # A finding's path starts with owner/name either way, which is how _split tells whose it is.
    source, inside = (store.clones / names[0], f"/src/{names[0]}") if only else (store.clones, "/src")
    # Nobody runs or fixes an archived repository's code, but a key in its history still works.
    archived = {r["name"] for r in store.repos() if r["archived"]}
    for tool in CODE_TOOLS:
        # One run over every clone: these two load their rules or database each time they start.
        if only and not ready:
            break
        got = attempt(run_tool, cfg, tool, source, 3600, inside)
        skipped: dict[str, set[str]] = {}
        if not isinstance(got, NemesisError):
            if tool == "semgrep":
                got = attempt(parse_semgrep, got, root, store.clones)
                if isinstance(got, tuple):
                    got, skipped = got
            else:
                got = attempt(parse_osv, got, root)
        if isinstance(got, NemesisError):
            problems.append(f"{tool}: {got}")
            continue
        for name in (n for n in ready if n not in archived):
            missed = skipped.get(name, set())
            new += store.record(name, tool, got.get(name, []), known=cfg.known, tree=trees.get(name), skipped=missed,
                                note=f"{len(missed)} files not checked in full" if missed else "")
    for name, tree in trees.items():
        store.reopen(name, tree)
    return new, problems


def missing_tools(cfg: Config) -> list[str]:
    need = ["docker"] if cfg.runner == "docker" else list(TOOLS)
    return [t for t in ("git", *need) if shutil.which(t) is None]
