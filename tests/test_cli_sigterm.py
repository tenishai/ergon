"""The SIGTERM handler that ergon serve and the setup helper install before serving: as a pod's
PID 1 they must stop on it. That both commands call it is read from cli.py, not run."""
from __future__ import annotations

import inspect
import signal

import pytest

from ergon import cli


def test_the_sigterm_handler_raises_the_same_stop_as_ctrl_c():
    old = signal.getsignal(signal.SIGTERM)
    try:
        cli._stop_on_term()
        with pytest.raises(KeyboardInterrupt):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, old)


@pytest.mark.parametrize("cmd", [cli.cmd_serve, cli.cmd_setup_serve])
def test_each_server_command_installs_it_before_serving(cmd):
    src = inspect.getsource(cmd)
    assert "_stop_on_term()" in src and src.index("_stop_on_term()") < src.index("serve_forever()")
