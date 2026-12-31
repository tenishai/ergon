"""A set's recurring work (ergon issue 27): `[[schedule]]` in the set file.

    [[schedule]]
    name = "build-window"
    at = "17:00"                       # wall-clock time in `tz`
    days = ["mon", "tue", "wed", "thu", "fri"]   # default: every day
    tz = "America/New_York"            # default: this machine's zone
    agents = ["wright-secundus"]
    message = "The build window is open: run your pending build."   # or message_file

ergon doesn't fire these itself. While the set is up it keeps each entry's next start
handed to cabal as a not-before dispatch (`cbl dispatch --detach --not-before`,
tenishai/cabal issue 406), one per agent. cabal holds it as a `scheduled` task, which
survives a cabal restart, shows in `cbl tasks --scheduled` and can be cancelled. Once a
start passes, the following one is handed over. Before dispatching, ergon reads cabal's
scheduled list and skips a start that is already there, so `ergon restart` doesn't book
the same start twice.

An agent with a `dispatch.yaml` (issue 150) gets `target` and `options` in place of a message.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from .dispatch import METADATA_KEY

log = logging.getLogger(__name__)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class Schedule:
    name: str
    at: time
    days: frozenset[int]  # 0 = Monday
    tz: tzinfo | None  # None: this machine's zone
    agents: tuple[str, ...]
    message: str
    metadata: tuple[tuple[str, Any], ...] = ()
    notify: str | None = None  # an agent cabal tells when a booked task settles (issue 57)
    records: tuple[tuple[str, dict[str, Any]], ...] = ()  # agent -> its dispatch record, for one with a target (issue 150)


def _at(day: date, s: Schedule) -> datetime:
    if s.tz is not None:
        return datetime.combine(day, s.at, tzinfo=s.tz)
    return datetime.combine(day, s.at).astimezone()  # local wall time, made aware


def next_start(s: Schedule, now: datetime) -> datetime:
    """The first start strictly after `now` (aware)."""
    local = now.astimezone(s.tz) if s.tz is not None else now.astimezone()
    for ahead in range(8):
        day = local.date() + timedelta(days=ahead)
        if day.weekday() not in s.days:
            continue
        when = _at(day, s)
        if when > now:
            return when
    raise AssertionError(f"schedule {s.name} has no start within a week")  # days is never empty


class Scheduler:
    """Keeps every entry's next start handed to cabal. `tick` is cheap when nothing is due:
    it dispatches only a start it hasn't handed over yet."""

    def __init__(self, schedules: tuple[Schedule, ...], dispatch: Callable[..., str],
                 scheduled: Callable[[], list[dict[str, Any]]]) -> None:
        self.schedules = schedules
        self._dispatch = dispatch  # cbl(*args) -> stdout
        self._scheduled = scheduled  # cabal's scheduled tasks
        self.handed: set[tuple[str, str, datetime]] = set()

    def tick(self, now: datetime) -> None:
        # In UTC: cabal lists starts in UTC, and an aware == across zones is False for a
        # time whose offset depends on fold (a DST-ambiguous hour, PEP 495).
        wanted = [(s, agent, next_start(s, now).astimezone(UTC)) for s in self.schedules for agent in s.agents]
        todo = [(s, a, w) for s, a, w in wanted if (s.name, a, w) not in self.handed]
        if not todo:
            return
        try:
            booked = {(r.get("target_agent"), _parse(r.get("not_before"))) for r in self._scheduled()}
        except Exception as e:  # noqa: BLE001 -- cabal down or busy; the next tick tries again
            log.warning("schedule: couldn't read cabal's scheduled tasks (%s); will retry", e)
            return
        for s, agent, when in todo:
            if (agent, when) in booked:
                log.info("schedule %s: %s at %s is already booked in cabal", s.name, agent, when.isoformat())
                self.handed.add((s.name, agent, when))
                continue
            args = ["dispatch", "--detach", "--not-before", when.isoformat()]
            metadata = dict(s.metadata)
            if record := dict(s.records).get(agent):
                metadata[METADATA_KEY] = record
            if metadata:
                args += ["--metadata", json.dumps(metadata)]
            if s.notify:
                args += ["--notify", s.notify]
            try:
                # `--` so a message starting with `-` (a markdown bullet, front matter)
                # is read as the message, not as an option.
                out = self._dispatch(*args, "--", agent, s.message)
            except Exception as e:  # noqa: BLE001 -- logged; the next tick tries again
                log.warning("schedule %s: couldn't book %s at %s (%s); will retry",
                            s.name, agent, when.isoformat(), e)
                continue
            self.handed.add((s.name, agent, when))
            log.info("schedule %s: booked %s at %s: %s", s.name, agent, when.isoformat(), out.strip())
        # Forget starts that have passed, so the set stays small on a set left up for months.
        self.handed = {k for k in self.handed if k[2] > now - timedelta(days=1)}


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None
