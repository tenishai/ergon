"""The register Job of a rendered set (`ergon render`): register each seat in cabal, once.

What `cbl persona graduate` did by hand in the step-2 kit, as a Job that can run on every
apply. `graduate` isn't idempotent (each call retires the active row and adds a new
generation), so a seat already active in cabal as a federated agent at the same endpoint is
left alone. The audience isn't compared: cabal's /admin/agents doesn't return it, and it is
derived from the set and seat names, as the endpoint is.

The operator login lives in cabal's home on the set's volume ($CABAL_HOME/token), which no seat
mounts. With no working login, the Job trades cabal's current bootstrap code for one; cabal
writes a fresh code at every start.

    python -m ergon.k8s_register '<json list of {"name", "endpoint", "audience"}>'
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

WAIT_CABAL_S = 300
WAIT_CODE_S = 120


def log(msg: str) -> None:
    print(f"register: {msg}", file=sys.stderr, flush=True)


class Failed(Exception):
    pass


def wait_for(check, what: str, timeout: float) -> None:
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise Failed(f"timed out after {timeout:g}s waiting for {what}")
        time.sleep(2)


def cbl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["cbl", *args], capture_output=True, text=True, check=False)


def healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/healthz", timeout=5) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError):
        return False


def login(home: str) -> None:
    """Keep a working operator login, or trade cabal's bootstrap code for one."""
    if cbl("status").returncode == 0:
        log("the operator login works")
        return
    code_file = os.path.join(home, "bootstrap_code")

    def code() -> str:
        try:
            with open(code_file) as f:
                return f.read().strip()
        except OSError:
            return ""

    wait_for(lambda: bool(code()), f"cabal's bootstrap code in {code_file}", WAIT_CODE_S)
    r = cbl("login", "--code", code())
    if r.returncode != 0:
        if cbl("status").returncode == 0:
            log("the operator login works")  # cabal's login container (k8s_login.py) used the code first
            return
        # A code is used once. If it's gone, restarting cabal writes a new one.
        raise Failed(f"cbl login failed (restart cabal for a fresh bootstrap code): {(r.stderr or r.stdout).strip()[-300:]}")
    log("logged in with cabal's bootstrap code")


def active_agents(url: str, home: str) -> dict[str, dict]:
    with open(os.path.join(home, "token")) as f:
        token = f.read().strip()
    req = urllib.request.Request(f"{url}/admin/agents", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.load(r)["agents"]
    return {a["name"]: a for a in rows if a.get("status") == "active"}


def register(seats: list[dict], url: str, home: str) -> int:
    """Graduate each seat that isn't already active at its endpoint; the number graduated."""
    active = active_agents(url, home)
    done = 0
    for s in seats:
        name, endpoint, audience = s["name"], s["endpoint"], s["audience"]
        row = active.get(name)
        if row and row.get("kind") == "federated" and row.get("endpoint") == endpoint:
            log(f"{name}: already registered at {endpoint} (generation {row.get('generation')})")
            continue
        r = cbl("persona", "graduate", name, "--endpoint", endpoint, "--audience", audience)
        if r.returncode != 0:
            raise Failed(f"{name}: cbl persona graduate failed: {(r.stderr or r.stdout).strip()[-300:]}")
        log(f"{name}: registered at {endpoint}")
        done += 1
    return done


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        log("usage: python -m ergon.k8s_register '<json list of seats>'")
        return 2
    seats = json.loads(argv[0])
    url, home = os.environ["CABAL_URL"], os.environ["CABAL_HOME"]
    try:
        wait_for(lambda: healthy(url), f"cabal at {url}", WAIT_CABAL_S)
        login(home)
        n = register(seats, url, home)
    except Failed as e:
        log(str(e))
        return 1
    log(f"done: {n} registered, {len(seats) - n} unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
