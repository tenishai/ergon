"""The primus's questions to the operator: the files, and how to read them (ergon issue 116, part 2).

Two processes share these files, so they are plain JSON lines, appended with O_APPEND at mode 600:

- runs/<id>.asks, written by the ledger's `ask` tool and by `ergon run`'s `Asks` (waits.py). One event per
  line: `asked` {id, text, for_whom, at, deadline}, then `delivered` {channel}, `reminded` {channel} and
  one of `answered`, `expired`, `withdrawn`. Times are epoch seconds. A question is open from `asked`
  until one of those three closes it.
- runs/<id>.answers, written by `ergon answer`: {id, text, at, by}.
- runs/<id>.askconf, written by `ergon run` at its start: {"deadline_s": n, "max_open": m}, the default
  time a question stays open and how many may be open at once. The ledger finds it beside ERGON_FINISH_FILE, as it finds the brief, so no new variable
  reaches the primus's bundle.

Stdlib only: the ledger server imports this and installs nothing else.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_DEADLINE_S = 24 * 3600.0
DEFAULT_MAX_OPEN = 5
CLOSING = ("answered", "expired", "withdrawn")


def append_line(path: Path | str, row: dict[str, Any]) -> None:
    """Append one JSON line. A short write (a disk that filled part way) raises OSError like any failed one,
    and a torn last line it left is closed off first, so the next row doesn't join it and get skipped."""
    data = (json.dumps(row) + "\n").encode()
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data
        if os.write(fd, data) != len(data):
            raise OSError(f"short write to {path}")
    finally:
        os.close(fd)


def read_rows(path: Path | str) -> list[dict[str, Any]]:
    """The JSON objects of a line file, in order; a missing file is empty and bad lines are skipped."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        log.warning("couldn't read %s (%s)", path, e)
        return []
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


@dataclass
class Question:
    id: str
    text: str
    for_whom: str
    at: float
    deadline: float
    delivered: str | None = None  # the channel that took it
    reminded: bool = False
    closed: str | None = None  # answered, expired or withdrawn

    @property
    def is_open(self) -> bool:
        return self.closed is None

    @property
    def deadline_iso(self) -> str:
        return iso(self.deadline)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def read_asks(path: Path | str) -> dict[str, Question]:
    """Every question in runs/<id>.asks by id, in the order asked, folded from its events. An event for
    an id never asked is ignored."""
    out: dict[str, Question] = {}
    for row in read_rows(path):
        qid, event = row.get("id"), row.get("event")
        if event == "asked":
            try:
                out.setdefault(str(qid), Question(str(qid), str(row["text"]), str(row.get("for_whom") or ""),
                                                  float(row["at"]), float(row["deadline"])))
            except (KeyError, TypeError, ValueError):
                log.warning("a malformed asked line in %s was skipped", path)
            continue
        q = out.get(str(qid))
        if q is None:
            continue
        if event == "delivered" and q.delivered is None:
            q.delivered = str(row.get("channel") or "")
        elif event == "reminded":
            q.reminded = True
        elif event in CLOSING and q.closed is None:
            q.closed = str(event)
    return out


def open_questions(path: Path | str) -> list[Question]:
    return [q for q in read_asks(path).values() if q.is_open]


def read_answers(path: Path | str) -> list[dict[str, Any]]:
    """The valid lines of runs/<id>.answers (an id and a text), in order."""
    return [r for r in read_rows(path) if isinstance(r.get("id"), str) and isinstance(r.get("text"), str)]


def same_question(a: str, b: str) -> bool:
    """Two wordings that differ only in case or whitespace are one question (issue 126)."""
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _askconf(path: Path | str, key: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError, UnicodeDecodeError):
        return None


def read_deadline_s(path: Path | str) -> float:
    """How long a question stays open: runs/<id>.askconf, else a day."""
    value = _askconf(path, "deadline_s")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf"):
        return float(value)
    return DEFAULT_DEADLINE_S


def read_max_open(path: Path | str) -> int:
    """How many questions may be open at once: runs/<id>.askconf, else DEFAULT_MAX_OPEN."""
    value = _askconf(path, "max_open")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_MAX_OPEN


def write_askconf(path: Path | str, deadline_s: float, max_open: int = DEFAULT_MAX_OPEN) -> None:
    """Atomic, mode 600."""
    tmp = Path(str(path) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump({"deadline_s": deadline_s, "max_open": max_open}, f)
        f.write("\n")
    os.replace(tmp, path)
