"""[[schedule]]: recurring dispatches kept booked in cabal (ergon issue 27)."""
import json
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from ergon.config import ConfigError, load
from ergon.schedule import Schedule, Scheduler, next_start

NY = ZoneInfo("America/New_York")
WEEKDAYS = frozenset(range(5))


def sched(**kw) -> Schedule:
    base = dict(name="build", at=time(17, 0), days=WEEKDAYS, tz=NY, agents=("a",), message="go")
    return Schedule(**(base | kw))


def test_next_start_is_later_today_then_tomorrow():
    s = sched()
    morning = datetime(2026, 11, 13, 9, 23, tzinfo=NY)  # a Friday
    assert next_start(s, morning) == datetime(2026, 11, 13, 17, 0, tzinfo=NY)
    # At 17:00 exactly the start has come: the next is Monday's, skipping the weekend.
    assert next_start(s, datetime(2026, 11, 13, 17, 0, tzinfo=NY)) == datetime(2026, 11, 16, 17, 0, tzinfo=NY)


def test_next_start_reads_now_in_the_schedules_zone():
    # 23:00 UTC Friday is 18:00 in New York: Friday's start has passed there.
    assert next_start(sched(), datetime(2026, 11, 13, 23, 0, tzinfo=UTC)) == datetime(2026, 11, 16, 17, 0, tzinfo=NY)


def test_next_start_keeps_wall_time_across_a_dst_change():
    s = sched(days=frozenset(range(7)))
    # US DST ended 2026-11-01: 17:00 is UTC-4 before and UTC-5 after.
    before = next_start(s, datetime(2026, 10, 31, 12, 0, tzinfo=NY))
    after = next_start(s, datetime(2026, 11, 1, 12, 0, tzinfo=NY))
    assert (before.hour, after.hour) == (17, 17)
    assert before.utcoffset() == timedelta(hours=-4) and after.utcoffset() == timedelta(hours=-5)


def test_next_start_in_the_machines_zone():
    s = sched(tz=None, days=frozenset(range(7)))
    now = datetime(2026, 11, 13, 12, 0).astimezone()
    got = next_start(s, now)
    assert got > now and got.tzinfo is not None and (got.hour, got.minute) == (17, 0)


class Cabal:
    def __init__(self):
        self.booked: list[dict] = []
        self.calls: list[tuple] = []
        self.list_error: Exception | None = None
        self.dispatch_error: Exception | None = None

    def dispatch(self, *args):
        if self.dispatch_error:
            raise self.dispatch_error
        self.calls.append(args)
        i = args.index("--not-before")
        self.booked.append({"target_agent": args[-2], "not_before": args[i + 1]})
        return "t-1 [scheduled]\n"

    def scheduled(self):
        if self.list_error:
            raise self.list_error
        # cabal answers in UTC, whatever offset the dispatch named.
        return [{"target_agent": r["target_agent"],
                 "not_before": datetime.fromisoformat(r["not_before"]).astimezone(UTC).isoformat()}
                for r in self.booked]


FRI_MORNING = datetime(2026, 11, 13, 9, 23, tzinfo=NY)


def test_tick_books_each_agents_next_start_once():
    cabal = Cabal()
    sc = Scheduler((sched(agents=("a", "b"), metadata=(("k", "v"),)),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    sc.tick(FRI_MORNING + timedelta(minutes=1))
    assert [c[-2] for c in cabal.calls] == ["a", "b"]
    assert cabal.calls[0] == ("dispatch", "--detach", "--not-before", "2026-11-13T22:00:00+00:00",
                              "--metadata", json.dumps({"k": "v"}), "--", "a", "go")


def test_a_booking_with_notify_passes_it_before_the_separator():
    cabal = Cabal()
    Scheduler((sched(notify="b"),), cabal.dispatch, cabal.scheduled).tick(FRI_MORNING)
    assert cabal.calls == [("dispatch", "--detach", "--not-before", "2026-11-13T22:00:00+00:00",
                            "--notify", "b", "--", "a", "go")]


def test_a_booking_without_notify_has_the_old_argv():
    cabal = Cabal()
    Scheduler((sched(),), cabal.dispatch, cabal.scheduled).tick(FRI_MORNING)
    assert cabal.calls == [("dispatch", "--detach", "--not-before", "2026-11-13T22:00:00+00:00", "--", "a", "go")]


def test_after_a_start_passes_the_next_one_is_booked():
    cabal = Cabal()
    sc = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    sc.tick(datetime(2026, 11, 13, 17, 0, 30, tzinfo=NY))
    assert [c[3] for c in cabal.calls] == ["2026-11-13T22:00:00+00:00", "2026-11-16T22:00:00+00:00"]


def test_a_restart_finds_the_start_already_booked_in_cabal():
    cabal = Cabal()
    Scheduler((sched(),), cabal.dispatch, cabal.scheduled).tick(FRI_MORNING)
    again = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)  # a fresh ergon up
    again.tick(FRI_MORNING + timedelta(hours=1))
    assert len(cabal.calls) == 1


def test_an_unreadable_scheduled_list_books_nothing_and_retries():
    cabal = Cabal()
    cabal.list_error = RuntimeError("cabal down")
    sc = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    assert cabal.calls == []
    cabal.list_error = None
    sc.tick(FRI_MORNING)
    assert len(cabal.calls) == 1


def test_a_failed_dispatch_is_retried_next_tick():
    cabal = Cabal()
    cabal.dispatch_error = RuntimeError("refused")
    sc = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    cabal.dispatch_error = None
    sc.tick(FRI_MORNING)
    assert len(cabal.calls) == 1


def test_nothing_to_book_reads_nothing():
    cabal = Cabal()
    sc = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    cabal.list_error = AssertionError("read the list with nothing to book")
    sc.tick(FRI_MORNING + timedelta(minutes=5))


# ---- the set file ------------------------------------------------------------------


def write_set(tmp_path, schedule: str) -> object:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "agent.yaml").write_text("name: x\n")
    p = tmp_path / "ergon.toml"
    p.write_text(f'[set]\nname = "lab"\n[[agent]]\nname = "a"\nbundle = "a"\nport = 19201\n{schedule}')
    return p


def test_a_schedule_loads(tmp_path):
    (tmp_path / "brief.md").write_text("open\n")
    s = load(write_set(tmp_path, '''
[[schedule]]
name = "build"
at = "17:00"
days = ["Mon", "fri"]
tz = "America/New_York"
agents = ["a"]
message_file = "brief.md"
metadata = { daedalus_workspace = "w" }
'''))
    [sc] = s.schedules
    assert (sc.name, sc.at, sc.days, sc.tz, sc.agents, sc.message) == ("build", time(17), frozenset({0, 4}), NY,
                                                                       ("a",), "open\n")
    assert sc.metadata == (("daedalus_workspace", "w"),)


def test_defaults_every_day_in_the_machines_zone(tmp_path):
    [sc] = load(write_set(tmp_path, '[[schedule]]\nname = "n"\nat = "08:05"\nagents = ["a"]\nmessage = "m"\n')).schedules
    assert sc.days == frozenset(range(7)) and sc.tz is None


@pytest.mark.parametrize("body, msg", [
    ('name = "n"\nat = "5pm"\nagents = ["a"]\nmessage = "m"', "at must be HH:MM"),
    ('name = "n"\nat = "24:00"\nagents = ["a"]\nmessage = "m"', "at must be HH:MM"),
    ('name = "n"\nat = "17:00"\ndays = ["someday"]\nagents = ["a"]\nmessage = "m"', "days must be"),
    ('name = "n"\nat = "17:00"\ndays = []\nagents = ["a"]\nmessage = "m"', "days must be"),
    ('name = "n"\nat = "17:00"\ntz = "Mars/Olympus"\nagents = ["a"]\nmessage = "m"', "isn't an IANA time zone"),
    ('name = "n"\nat = "17:00"\nagents = ["nobody"]\nmessage = "m"', "no [[agent]] named 'nobody'"),
    ('name = "n"\nat = "17:00"\nagents = []\nmessage = "m"', "agents must be"),
    ('name = "n"\nat = "17:00"\nagents = ["a"]', "exactly one of message and message_file"),
    ('name = "n"\nat = "17:00"\nagents = ["a"]\nmessage = "m"\nmessage_file = "x"', "exactly one of"),
    ('name = "n"\nat = "17:00"\nagents = ["a"]\nmessage_file = "missing.md"', "message_file"),
    ('name = "n"\nat = "17:00"\nagents = ["a"]\nmessage = "m"\nevery = "day"', "unknown key 'every'"),
    ('at = "17:00"\nagents = ["a"]\nmessage = "m"', "'name' is required"),
])
def test_bad_schedules_are_refused(tmp_path, body, msg):
    with pytest.raises(ConfigError, match=msg.replace("[", r"\[").replace("]", r"\]")):
        load(write_set(tmp_path, f"[[schedule]]\n{body}\n"))


def test_two_schedules_cant_share_a_name(tmp_path):
    one = '[[schedule]]\nname = "n"\nat = "17:00"\nagents = ["a"]\nmessage = "m"\n'
    with pytest.raises(ConfigError, match="two schedules have this name"):
        load(write_set(tmp_path, one + one))


# ---- the watch loop ----------------------------------------------------------------


def test_watch_ticks_at_once_and_then_on_its_interval(tmp_path, monkeypatch):
    from ergon import supervisor as sup_mod
    from ergon.state import StateDir

    clock = [0.0]
    monkeypatch.setattr(sup_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sup_mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 10))
    ticks: list[float] = []
    sup = sup_mod.Supervisor(StateDir("t", root=tmp_path))
    sup.watch(lambda: clock[0] >= 100, tick=lambda: ticks.append(clock[0]), tick_s=30)
    assert ticks == [0.0, 30.0, 60.0, 90.0]


def test_a_failing_tick_doesnt_stop_the_watch(tmp_path, monkeypatch):
    from ergon import supervisor as sup_mod
    from ergon.state import StateDir

    clock = [0.0]
    monkeypatch.setattr(sup_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sup_mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 10))
    calls = []

    def bad():
        calls.append(1)
        raise RuntimeError("boom")

    sup_mod.Supervisor(StateDir("t", root=tmp_path)).watch(lambda: clock[0] >= 70, tick=bad, tick_s=30)
    assert len(calls) == 3


def test_ergon_up_keeps_the_schedules_booked(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ergon import cli, work
    from ergon.state import StateDir

    st = StateDir("t", root=tmp_path)
    st.ensure()
    calls: list[tuple] = []

    class Suite:
        def __init__(self, *_):
            pass

        def up(self):
            pass

        def cbl(self, *args):
            calls.append(args)
            return "t-1 [scheduled]"

    class Sup:
        children: list = []

        def watch(self, should_stop, tick=None):
            assert tick is not None, "a set with schedules must tick"
            tick()

        def stop_all(self):
            pass

    monkeypatch.setattr(work, "scheduled", lambda state: [])
    s = SimpleNamespace(name="t", agents=[SimpleNamespace(name="a")], schedules=(sched(),))
    assert cli.run_up(s, st, Sup(), Suite) == 0
    assert [c[:3] for c in calls] == [("dispatch", "--detach", "--not-before")]
    assert calls[0][-3:] == ("--", "a", "go")


def test_a_restart_finds_a_start_in_the_dst_ambiguous_hour():
    """01:30 New York on 2026-11-01 happens twice; cabal lists it in UTC. The dedupe
    must still match it (Prudence on PR 46)."""
    s = sched(at=time(1, 30), days=frozenset(range(7)))
    cabal = Cabal()
    Scheduler((s,), cabal.dispatch, cabal.scheduled).tick(datetime(2026, 10, 31, 18, 0, tzinfo=NY))
    Scheduler((s,), cabal.dispatch, cabal.scheduled).tick(datetime(2026, 10, 31, 19, 0, tzinfo=NY))
    assert len(cabal.calls) == 1


def test_a_message_starting_with_a_dash_is_passed_after_the_separator():
    cabal = Cabal()
    Scheduler((sched(message="- run the build"),), cabal.dispatch, cabal.scheduled).tick(FRI_MORNING)
    args = cabal.calls[0]
    assert args[args.index("--") + 1:] == ("a", "- run the build")


def test_a_cancelled_start_isnt_rebooked_by_the_same_ergon():
    cabal = Cabal()
    sc = Scheduler((sched(),), cabal.dispatch, cabal.scheduled)
    sc.tick(FRI_MORNING)
    cabal.booked.clear()  # the operator cancelled it
    sc.tick(FRI_MORNING + timedelta(minutes=1))
    assert len(cabal.calls) == 1


def test_a_schedule_needs_a_login_that_outlives_a_week(tmp_path):
    body = '[[schedule]]\nname = "n"\nat = "17:00"\nagents = ["a"]\nmessage = "m"\n'
    p = write_set(tmp_path, body)
    p.write_text(p.read_text().replace('[set]\nname = "lab"\n', '[set]\nname = "lab"\n[cabal]\noperator_token_ttl_s = 3600\n'))
    with pytest.raises(ConfigError, match="operator_token_ttl_s of at least 691200"):
        load(p)
    p.write_text(p.read_text().replace("operator_token_ttl_s = 3600", "operator_token_ttl_s = 691200"))
    assert load(p).schedules


def test_metadata_must_be_json(tmp_path):
    body = '[[schedule]]\nname = "n"\nat = "17:00"\nagents = ["a"]\nmessage = "m"\nmetadata = { d = 2026-01-01 }\n'
    with pytest.raises(ConfigError, match="metadata must hold JSON values"):
        load(write_set(tmp_path, body))
