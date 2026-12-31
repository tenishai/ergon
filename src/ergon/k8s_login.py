"""Keeps a rendered set's operator login alive, beside cabal in its pod (ergon issue 112).

The login lives in cabal's home ($CABAL_HOME/token). `ergon serve` and `ergon apply` use it, and
cabal can only renew one that hasn't ended. So this renews it once a quarter of its life is gone:
about weekly for the default 30 days. With no login, or one that has ended (a machine that slept
past it, say), it trades cabal's bootstrap code for a new one; cabal writes a fresh code, good for
five minutes, at every start.

It also keeps the token each agent's runner holds for its model part (runner.py), one file per agent
that, of the agent's two containers, only the runner's mounts. ERGON_JUDGES lists them as [{"agent", "audience", "file"}].

    python -m ergon.k8s_login
"""
from __future__ import annotations

import base64
import json
import os
import signal
import sys
import time
from pathlib import Path

from .k8s_register import cbl, healthy

CHECK_S = 3600.0  # the longest between two looks
RETRY_S = 60.0  # after a failure, and while there is no login


def log(msg: str) -> None:
    print(f"login: {msg}", file=sys.stderr, flush=True)


def lifetime(token: str, now: float) -> tuple[float, float]:
    """(seconds left, whole life) of a cabal token; (0, 0) if it can't be read. Only its dates are
    read here: cabal verifies it."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"]) - now, float(claims["exp"]) - float(claims["iat"])
    except (IndexError, KeyError, TypeError, ValueError):
        return 0.0, 0.0


class Keeper:
    def __init__(self, home: Path, url: str, judges: list[dict[str, str]] | None = None) -> None:
        self.home, self.url, self.judges = home, url, judges or []
        self.minted: set[str] = set()  # the agents given a token since this started
        self.tried = ""  # the last bootstrap code used: each works once
        self.told = False  # that there is no login, so it's logged once and not every minute

    def _read(self, name: str) -> str:
        try:
            return (self.home / name).read_text().strip()
        except OSError:
            return ""

    def step(self, now: float) -> float:
        """Look once and do what's needed; the seconds until the next look."""
        left, life = lifetime(self._read("token"), now)
        if left <= 0:
            return self._log_in()
        self.told = False
        if left < life * 0.75:
            r = cbl("token", "renew")
            if r.returncode != 0:
                log(f"couldn't renew the operator login, which has {left / 3600:.0f} h left: "
                    f"{(r.stderr or r.stdout).strip()[-300:]}")
                return min(RETRY_S, life / 8)
            log("renewed the operator login")
        if not self._mint_judges(now):
            return min(RETRY_S, life / 8)
        return min(CHECK_S, life / 8)

    def _mint_judges(self, now: float) -> bool:
        """Give each runner a token with most of its life left. One is made at every start too, in
        case cabal's signing key changed while this was down."""
        ok = True
        for j in self.judges:
            agent, file = j["agent"], Path(j["file"])
            try:
                left, life = lifetime(file.read_text().strip(), now)
            except OSError:
                left, life = 0.0, 0.0
            if agent in self.minted and left > 0 and left >= life * 0.75:
                continue
            r = cbl("token", "mint-service", "--sub", f"runner:{agent}", "--scope", "dispatch",
                    "--aud", j["audience"], "--ttl-days", "30")
            token = (r.stdout.strip().splitlines() or [""])[-1]
            if r.returncode != 0 or token.count(".") != 2:
                # Only stderr: stdout may hold a token.
                log(f"couldn't make {agent}'s runner a token: {r.stderr.strip()[-300:]}")
                ok = False
                continue
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = file.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                f.write(token)
            os.replace(tmp, file)
            self.minted.add(agent)
            log(f"made {agent}'s runner a token")
        return ok

    def _log_in(self) -> float:
        code = self._read("bootstrap_code")
        if code and code != self.tried and healthy(self.url):
            self.tried = code
            r = cbl("login", "--code", code)
            if r.returncode == 0:
                log("logged in with cabal's bootstrap code")
                self.told = False
                return 0.0 if self.judges else RETRY_S  # the runners wait for their tokens
            log(f"cabal refused its bootstrap code: {(r.stderr or r.stdout).strip()[-300:]}")
        elif not self.told:
            log("no working operator login yet; restarting cabal makes a new bootstrap code")
            self.told = True
        return RETRY_S if self.tried == code and code else 2.0


def main() -> int:
    # The container's first process gets no default action for SIGTERM, so without this every
    # restart of cabal's pod would sit out the 30 s grace period.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    keeper = Keeper(Path(os.environ["CABAL_HOME"]), os.environ["CABAL_URL"],
                    json.loads(os.environ.get("ERGON_JUDGES", "[]")))
    while True:
        try:
            wait = keeper.step(time.time())
        except Exception as e:  # noqa: BLE001 -- one bad look mustn't end the renewals
            log(f"failed ({e.__class__.__name__}: {e}); trying again")
            wait = RETRY_S
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
