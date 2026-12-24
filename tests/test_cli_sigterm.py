"""ergon serve and the setup helper stop on SIGTERM, as a pod's PID 1 must."""
from __future__ import annotations

import signal

import pytest

from ergon import cli


def test_sigterm_stops_the_servers_as_ctrl_c_does():
    old = signal.getsignal(signal.SIGTERM)
    try:
        cli._stop_on_term()
        with pytest.raises(KeyboardInterrupt):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, old)
