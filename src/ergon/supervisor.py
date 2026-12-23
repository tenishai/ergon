"""Start children in order, wait for each to be ready, watch them, stop them by process group.

No restarts: in a lab, a child that dies is the finding, so the set stops and says which
child it was, how it exited and what its log said last.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import EX_CONFIG
from .config import LOOPBACK
from .state import Holder, StateDir

log = logging.getLogger(__name__)

Probe = Callable[[], bool]
POLL_S = 0.2
TICK_S = 30.0  # how often a set's schedules are checked
STOP_GRACE_S = 10.0
KILL_WAIT_S = 5.0  # how long a group may take to vanish after SIGKILL before the stop counts as failed
ERROR_LINE = re.compile(r"error|exception|traceback|fatal|refused|denied|failed|cannot|not found", re.I)


class ChildFailed(Exception):
    def __init__(self, child: str, why: str, tail: list[str], code: int | None = None):
        self.child, self.why, self.tail, self.code = child, why, tail, code
        super().__init__(f"{child}: {why}")

    def report(self) -> str:
        lines = [f"ergon: {self.child} {self.why}"]
        lines += [f"  | {t}" for t in self.tail]
        return "\n".join(lines)


@dataclass
class ChildSpec:
    name: str
    argv: list[str]
    env: dict[str, str]
    port: int | None = None
    ready: Probe | None = None
    ready_timeout: float = 60.0
    cwd: Path | None = None


@dataclass
class Running:
    spec: ChildSpec
    proc: subprocess.Popen
    log_path: Path
    pgid: int
    started_at: float = field(default_factory=time.time)


def http_probe(url: str, ok: tuple[int, ...] = (200,)) -> Probe:
    """Ready when the URL answers with one of `ok`. Listing 401/404 there treats an auth or
    routing refusal as proof the process is up (architect 669e92815300ca87)."""
    def probe() -> bool:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                return r.status in ok
        except urllib.error.HTTPError as e:
            return e.code in ok
        except (urllib.error.URLError, OSError):
            return False
    return probe


def tcp_probe(port: int) -> Probe:
    def probe() -> bool:
        try:
            with socket.create_connection((LOOPBACK, port), timeout=1):
                return True
        except OSError:
            return False
    return probe


def salvage(path: Path, keep_tail: int = 5, max_lines: int = 12) -> list[str]:
    """The error-shaped lines plus the last few, instead of the whole log (architect b1df1649ab83d416)."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    window = lines[-200:]
    errors = [ln for ln in window[:-keep_tail] if ERROR_LINE.search(ln)]
    picked = errors[-(max_lines - keep_tail):] + window[-keep_tail:]
    return [ln[:240] for ln in picked]


def _gone(pid: int) -> bool:
    """Is this pid gone from the process table (reaped, or never ours to see)?"""
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _group_alive(pgid: int, leader: int | None = None) -> bool:
    """Is anything running in the group? EPERM from killpg is ambiguous: another user's process
    would give it, and so does a group whose processes are all zombies on macOS (issue 60). With
    the leader reaped and EPERM, nothing of ours is left, so the group counts as gone."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return not (leader is not None and _gone(leader))


def parse_etime(text: str) -> int | None:
    """Seconds from ps's elapsed time, `[[dd-]hh:]mm:ss`; None if it isn't that."""
    days, _, rest = text.strip().rpartition("-")
    parts = rest.split(":")
    if not 2 <= len(parts) <= 3 or not all(p.isdigit() for p in parts) or (days and not days.isdigit()):
        return None
    secs = 0
    for p in parts:
        secs = secs * 60 + int(p)
    return secs + int(days or 0) * 86400


#: Linux's process table; tests point it elsewhere.
PROC = Path("/proc")


def _proc_started_at(pid: int, proc: Path) -> float | None:
    """Linux: the start time from `/proc/<pid>/stat` (field 22, clock ticks after boot) and the boot
    time from `/proc/stat`. No uptime is read, so there's no race with a process that starts while we
    look (issue 135). None if either can't be read."""
    try:
        stat = (proc / str(pid) / "stat").read_text()
        btime = next(int(line.split()[1]) for line in (proc / "stat").read_text().splitlines()
                     if line.startswith("btime "))
        # The command name (field 2) can hold spaces and parentheses, so count fields after the last ")".
        ticks = int(stat[stat.rindex(")") + 2:].split()[19])
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration) as e:
        log.debug("couldn't read pid %d's start time from %s (%s)", pid, proc, e)
        return None


def process_started_at(pid: int) -> float | None:
    """When `pid` started, in epoch seconds (to the second), or None if it can't be read. The start time
    survives an exec, so it tells our child from a later process that reused its pid (issue 120). On Linux
    it comes from /proc; elsewhere from `ps -o etime=` (time since it started), so no time zone is
    involved. procps-ng's ps can print a wrapped, huge elapsed time for a process that starts while it
    reads (issue 135), so an elapsed time from before the epoch counts as unknown."""
    if (PROC / "self" / "stat").exists():
        return _proc_started_at(pid, PROC)
    try:
        r = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("couldn't read the start time of pid %d (%s)", pid, e)
        return None
    now = time.time()
    elapsed = parse_etime(r.stdout) if r.returncode == 0 else None
    if elapsed is None or elapsed > now:
        log.debug("pid %d: no usable elapsed time from ps (exit %d, %r)", pid, r.returncode, r.stdout.strip())
        return None
    return now - elapsed


def describe_exit(code: int) -> str:
    """"exited with code 3", or for a signal "killed by SIGKILL (possibly out of memory)" (issue 129)."""
    if code >= 0:
        return f"exited with code {code}"
    try:
        name = signal.Signals(-code).name
    except ValueError:
        return f"killed by signal {-code}"
    return f"killed by {name}" + (" (possibly out of memory)" if name == "SIGKILL" else "")


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass  # not our child (ergon down from another process), or already reaped


def _signal_group(pid: int, pgid: int, sig: signal.Signals) -> bool | None:
    """Send `sig` to the group. True: sent. False: nothing left to signal (the group is gone, or
    the signal was refused and the leader is reaped, a zombie-only group). None: refused with the
    leader still there; logged, and it can't be helped."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError as e:
        _reap(pid)
        if _gone(pid):
            return False  # EPERM on a group of zombies: stopped
        log.error("group %d: %s refused (%s); leaving it", pgid, sig.name, e)
        return None


def stop_group(pid: int, pgid: int, grace: float | None = None) -> bool:
    """SIGTERM the child's whole process group, then SIGKILL the group if anything in it is
    still running. Done when the group is empty, so a grandchild can't outlive `down`.
    Never by name or pattern (architect cc52fb5ed08192b7).
    Returns True when the group is gone, False when it is left running because a signal was
    refused (EPERM with the leader still there; logged). A return value rather than an exception,
    because "left running" is an expected outcome the caller must act on, not a failure of the
    call, and a caller that ignores it is the bug issue 60 was about, so every caller checks it.
    EPERM with the leader reaped is a group of zombies on macOS: gone (issue 60)."""
    try:
        if os.getpgid(pid) != pgid:
            log.warning("pid %d is no longer in group %d; not signalling it", pid, pgid)
            return True
    except ProcessLookupError:
        if not _group_alive(pgid, pid):
            return True
    grace = STOP_GRACE_S if grace is None else grace  # read late, so a test can shorten it
    sent = _signal_group(pid, pgid, signal.SIGTERM)
    if sent is None:
        return False
    if sent is False:
        return True
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        _reap(pid)
        if not _group_alive(pgid, pid):
            return True
        time.sleep(POLL_S)
    log.warning("group %d ignored SIGTERM for %.0fs; sending SIGKILL", pgid, grace)
    if _signal_group(pid, pgid, signal.SIGKILL) is None:
        return False
    # SIGKILL is not proof: a process in uninterruptible I/O outlives it for a while (issue 129).
    deadline = time.monotonic() + KILL_WAIT_S
    while True:
        _reap(pid)
        if not _group_alive(pgid, pid):
            return True
        if time.monotonic() >= deadline:
            log.error("group %d is still there %.0fs after SIGKILL; leaving its record", pgid, KILL_WAIT_S)
            return False
        time.sleep(POLL_S)


def _unblock_signals() -> None:
    """In the child, before exec: a child inherits the signal mask, and SIGTERM must reach it."""
    signal.pthread_sigmask(signal.SIG_SETMASK, set())


class Supervisor:
    def __init__(self, state: StateDir):
        self.state = state
        self.children: list[Running] = []

    def start(self, spec: ChildSpec) -> Running:
        log_path = self.state.log_path(spec.name)
        logf = open(log_path, "ab", buffering=0)
        logf.write(f"\n--- ergon starting {spec.name}: {' '.join(spec.argv)}\n".encode())
        log.debug("starting %s: %s", spec.name, spec.argv)
        # A stop signal landing between Popen and the bookkeeping would orphan the child, so
        # SIGINT and SIGTERM wait until the child is recorded.
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            try:
                proc = subprocess.Popen(spec.argv, env=spec.env, cwd=spec.cwd, stdin=subprocess.DEVNULL,
                                        stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                                        preexec_fn=_unblock_signals)
            except OSError as e:
                raise ChildFailed(spec.name, f"couldn't start: {e}", [], EX_CONFIG) from None
            finally:
                logf.close()
            run = Running(spec, proc, log_path, pgid=proc.pid)  # start_new_session: the child leads its group
            self.children.append(run)
            self.state.record(Holder(spec.name, proc.pid, run.pgid, spec.port, spec.argv, run.started_at))
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        return run

    def wait_ready(self, run: Running) -> None:
        if run.spec.ready is None:
            return
        deadline = time.monotonic() + run.spec.ready_timeout
        while time.monotonic() < deadline:
            code = run.proc.poll()
            if code is not None:
                raise ChildFailed(run.spec.name, f"exited with code {code} before it was ready",
                                  salvage(run.log_path), code)
            if run.spec.ready():
                log.info("%s ready (pid %d%s)", run.spec.name, run.proc.pid,
                         f", port {run.spec.port}" if run.spec.port else "")
                return
            time.sleep(POLL_S)
        raise ChildFailed(run.spec.name, f"wasn't ready after {run.spec.ready_timeout:.0f}s",
                          salvage(run.log_path))

    def start_ready(self, spec: ChildSpec) -> Running:
        run = self.start(spec)
        self.wait_ready(run)
        return run

    def watch(self, should_stop: Callable[[], bool], tick: Callable[[], None] | None = None,
              tick_s: float = TICK_S) -> None:
        """Block until a child exits (raises ChildFailed) or should_stop() turns true.
        `tick`, if given, runs at once and then every `tick_s` (the set's schedules)."""
        next_tick = time.monotonic()
        while not should_stop():
            for run in self.children:
                code = run.proc.poll()
                if code is not None:
                    raise ChildFailed(run.spec.name, describe_exit(code), salvage(run.log_path), code)
            if tick is not None and time.monotonic() >= next_tick:
                next_tick = time.monotonic() + tick_s
                try:
                    tick()
                except Exception:  # noqa: BLE001 -- a bad tick mustn't take the set down
                    log.exception("watch: the tick failed")
            time.sleep(POLL_S)

    def stop_all(self) -> list[str]:
        """Stop every child, last started first. A child that can't be stopped is logged and the
        rest still are: a stop isn't done until the whole tree is gone. Returns the names of the
        children left running; their records stay, so `ergon down` can find them."""
        left: list[str] = []
        for run in reversed(self.children):
            log.info("stopping %s (pid %d)", run.spec.name, run.proc.pid)
            try:
                gone = stop_group(run.proc.pid, run.pgid)
            except Exception:  # noqa: BLE001 -- one child's failure mustn't leave the others running
                log.exception("couldn't stop %s (pid %d)", run.spec.name, run.proc.pid)
                gone = False
            run.proc.poll()
            if gone:
                self.state.forget(run.spec.name)
            else:
                log.error("%s (pid %d) is still running; its record stays", run.spec.name, run.proc.pid)
                left.append(run.spec.name)
        self.children.clear()
        return left
