"""The register Job's logic (k8s_register.py), with cbl and cabal's /admin/agents faked."""
from __future__ import annotations

import json
import subprocess

import pytest

from ergon import k8s_register as kr

SEATS = [{"name": n, "endpoint": f"http://{n}.fates.svc.cluster.local:{p}", "audience": f"ergon-fates-{n}"}
         for n, p in (("constance", 9201), ("prudence", 9203))]


class FakeCbl:
    def __init__(self, status_rc=0, login_rc=0, graduate_rc=0):
        self.calls: list[tuple[str, ...]] = []
        self.rc = {"status": status_rc, "login": login_rc, "persona": graduate_rc}

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        self.calls.append(args)
        return subprocess.CompletedProcess(["cbl", *args], self.rc[args[0]], "", "boom" if self.rc[args[0]] else "")


@pytest.fixture
def fake(monkeypatch, tmp_path):
    def install(active: dict | None = None, **rcs):
        cbl = FakeCbl(**rcs)
        monkeypatch.setattr(kr, "cbl", cbl)
        monkeypatch.setattr(kr, "active_agents", lambda url, home: active or {})
        monkeypatch.setattr(kr, "healthy", lambda url: True)
        monkeypatch.setattr(kr, "WAIT_CODE_S", 0.1)
        monkeypatch.setenv("CABAL_URL", "http://cabal:7400")
        monkeypatch.setenv("CABAL_HOME", str(tmp_path))
        return cbl
    return install


def graduated(cbl: FakeCbl) -> list[str]:
    return [c[2] for c in cbl.calls if c[:2] == ("persona", "graduate")]


def test_every_seat_is_graduated_on_a_fresh_cabal(fake):
    cbl = fake()
    assert kr.main([json.dumps(SEATS)]) == 0
    assert graduated(cbl) == ["constance", "prudence"]
    assert ("persona", "graduate", "prudence", "--endpoint", SEATS[1]["endpoint"],
            "--audience", "ergon-fates-prudence") in cbl.calls


def test_a_seat_already_active_at_its_endpoint_is_left_alone(fake):
    # graduate isn't idempotent: each call retires the row and adds a generation.
    cbl = fake(active={"constance": {"kind": "federated", "endpoint": SEATS[0]["endpoint"], "generation": 2},
                       "prudence": {"kind": "federated", "endpoint": "http://old:1", "generation": 1}})
    assert kr.main([json.dumps(SEATS)]) == 0
    assert graduated(cbl) == ["prudence"]  # moved endpoint: graduated again


def test_a_local_member_of_the_same_name_is_graduated(fake):
    cbl = fake(active={"constance": {"kind": "member", "endpoint": SEATS[0]["endpoint"], "generation": 1}})
    assert kr.main([json.dumps(SEATS)]) == 0
    assert graduated(cbl) == ["constance", "prudence"]


def test_with_no_working_login_it_trades_the_bootstrap_code(fake, tmp_path):
    (tmp_path / "bootstrap_code").write_text("ABC123\n")
    cbl = fake(status_rc=1)
    assert kr.main([json.dumps(SEATS)]) == 0
    assert ("login", "--code", "ABC123") in cbl.calls


def test_with_no_login_and_no_code_it_fails_without_registering(fake, capsys):
    cbl = fake(status_rc=1)
    assert kr.main([json.dumps(SEATS)]) == 1
    assert graduated(cbl) == []
    assert "bootstrap code" in capsys.readouterr().err


def test_a_used_code_fails_and_says_to_restart_cabal(fake, tmp_path, capsys):
    (tmp_path / "bootstrap_code").write_text("USED00")
    cbl = fake(status_rc=1, login_rc=1)
    assert kr.main([json.dumps(SEATS)]) == 1
    assert graduated(cbl) == []
    assert "restart cabal" in capsys.readouterr().err


def test_a_failed_graduate_fails_the_job(fake, capsys):
    fake(graduate_rc=1)
    assert kr.main([json.dumps(SEATS)]) == 1
    assert "constance: cbl persona graduate failed" in capsys.readouterr().err


def test_a_code_the_login_container_used_first_is_not_a_failure(fake, tmp_path, monkeypatch):
    (tmp_path / "bootstrap_code").write_text("USED00")
    cbl = fake(status_rc=1, login_rc=1)

    def call(*args):
        if args[0] == "login":
            cbl.rc["status"] = 0  # cabal's own container logged in with it a moment before
        return cbl(*args)
    monkeypatch.setattr(kr, "cbl", call)
    assert kr.main([json.dumps(SEATS)]) == 0
    assert graduated(cbl) == ["constance", "prudence"]
