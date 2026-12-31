"""The login container in cabal's pod (k8s_login.py), with cbl faked (issue 112)."""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys

import pytest
import yaml

from ergon import k8s_login as kl
from ergon.cli import main

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import set_file

DAY = 86400.0
NOW = 1_800_000_000.0


def token(left: float, life: float = 30 * DAY) -> str:
    body = json.dumps({"iat": NOW + left - life, "exp": NOW + left}).encode()
    return "h." + base64.urlsafe_b64encode(body).decode().rstrip("=") + ".s"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A cabal home, and a cbl that renews a live token and takes the code GOOD once."""
    calls: list[tuple[str, ...]] = []
    rc = {"token": 0, "login": 0}

    def cbl(*args):
        calls.append(args)
        if not rc[args[0]]:
            (tmp_path / "token").write_text(token(30 * DAY))
        return subprocess.CompletedProcess(args, rc[args[0]], "", "refused" if rc[args[0]] else "")
    monkeypatch.setattr(kl, "cbl", cbl)
    monkeypatch.setattr(kl, "healthy", lambda url: True)
    k = kl.Keeper(tmp_path, "http://127.0.0.1:7400")
    k.calls, k.rc = calls, rc
    return k


@pytest.mark.parametrize("left,renews", [(29, False), (23, False), (22, True), (0.01, True)])
def test_a_login_is_renewed_once_a_quarter_of_its_life_is_gone(box, left, renews):
    (box.home / "token").write_text(token(left * DAY))
    assert box.step(NOW) == kl.CHECK_S
    assert box.calls == ([("token", "renew")] if renews else [])


def test_a_short_login_is_looked_at_often_enough(box):
    (box.home / "token").write_text(token(600, life=600))
    assert box.step(NOW) == 75


def test_a_failed_renewal_is_tried_again_soon_and_says_so(box, capsys):
    (box.home / "token").write_text(token(10 * DAY))
    box.rc["token"] = 1
    assert box.step(NOW) == kl.RETRY_S
    err = capsys.readouterr().err
    assert "240 h left" in err and "refused" in err


@pytest.mark.parametrize("held", [None, token(-DAY), "not-a-token"])
def test_no_login_or_an_ended_one_is_replaced_with_cabals_code(box, held):
    if held:
        (box.home / "token").write_text(held)
    assert box.step(NOW) == 2.0 and box.calls == []  # cabal hasn't written its code yet
    (box.home / "bootstrap_code").write_text("GOOD\n")
    box.step(NOW)
    assert box.calls == [("login", "--code", "GOOD")]
    box.step(NOW)
    assert len(box.calls) == 1  # the new login has its whole life left


def test_a_used_code_is_not_sent_again_but_a_new_one_is(box, capsys):
    (box.home / "bootstrap_code").write_text("USED")
    box.rc["login"] = 1
    for _ in range(3):
        assert box.step(NOW) == kl.RETRY_S
    assert box.calls == [("login", "--code", "USED")]
    assert capsys.readouterr().err.count("restarting cabal") == 1
    (box.home / "bootstrap_code").write_text("NEXT")
    box.step(NOW)
    assert box.calls[-1] == ("login", "--code", "NEXT")


def test_the_token_is_never_logged(box, capsys):
    t = token(DAY)
    (box.home / "token").write_text(t)
    box.rc["token"] = 1
    box.step(NOW)
    assert t.split(".")[1] not in capsys.readouterr().err


def test_it_stops_at_once_on_sigterm(tmp_path):
    p = subprocess.Popen([sys.executable, "-m", "ergon.k8s_login"], stderr=subprocess.PIPE, text=True,
                         env={**os.environ, "CABAL_HOME": str(tmp_path), "CABAL_URL": "http://127.0.0.1:9"})
    assert "no working operator login" in p.stderr.readline()
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=5) == 0


def test_it_runs_beside_cabal_with_none_of_cabals_secrets(tmp_path, release, home):  # noqa: F811
    out = tmp_path / "out"
    assert main(["render", str(set_file(tmp_path, release)), "-o", str(out), "--profile", "fates"]) == 0
    docs = [d for f in sorted(out.glob("*.yaml")) for d in yaml.safe_load_all(f.read_text()) if d]
    (pod,) = [d["spec"]["template"] for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "cabal"]
    cabal, login = pod["spec"]["containers"]
    assert (cabal["name"], login["name"]) == ("cabal", "login")
    assert pod["metadata"]["annotations"]["kubectl.kubernetes.io/default-container"] == "cabal"
    env = {e["name"]: e.get("value") for e in login["env"]}
    assert set(env) == {"CABAL_HOME", "CABAL_URL"} and env["CABAL_URL"].startswith("http://127.0.0.1:")
    assert env["CABAL_HOME"] == next(e["value"] for e in cabal["env"] if e["name"] == "CABAL_HOME")
    assert login["securityContext"] == cabal["securityContext"] and login["image"] == cabal["image"]


# -- the token each runner holds for its daedalus ------------------------------------------------

@pytest.fixture
def judged(box, tmp_path):
    box.judges = [{"agent": "looker", "audience": "judge:ergon-s-looker", "file": str(tmp_path / "judge/looker/token")}]
    (box.home / "token").write_text(token(30 * DAY))
    inner, box.out = kl.cbl, token(30 * DAY)

    def cbl(*args):
        r = inner(*args[:2]) if args[1] != "mint-service" else None
        if r is None:
            box.calls.append(args)
            r = subprocess.CompletedProcess(args, 0 if box.out else 1, f"{box.out}\n", "" if box.out else "no scope")
        return r
    kl.cbl = cbl  # box's monkeypatch puts the real one back
    return box


def test_a_runner_gets_a_token_only_its_daedalus_takes(judged, tmp_path):
    assert judged.step(NOW) == kl.CHECK_S
    (call,) = judged.calls
    assert call == ("token", "mint-service", "--sub", "runner:looker", "--scope", "dispatch", "--aud",
                    "judge:ergon-s-looker", "--ttl-days", "30")
    file = tmp_path / "judge/looker/token"
    assert file.read_text() == judged.out and file.stat().st_mode & 0o777 == 0o600
    judged.step(NOW)
    assert len(judged.calls) == 1  # it still has most of its life
    judged.step(NOW + 8 * DAY)
    assert [c[1] for c in judged.calls].count("mint-service") == 2


def test_every_start_makes_a_new_one_in_case_cabals_key_changed(judged, tmp_path):
    judged.step(NOW)
    again = kl.Keeper(judged.home, judged.url, judged.judges)
    again.step(NOW)
    assert len(judged.calls) == 2


def test_a_failure_is_tried_again_soon_and_no_token_is_logged(judged, tmp_path, capsys):
    judged.out = ""
    assert judged.step(NOW) == kl.RETRY_S
    assert "no scope" in capsys.readouterr().err and not (tmp_path / "judge/looker/token").exists()
    judged.out = token(30 * DAY)
    assert judged.step(NOW) == kl.CHECK_S
    assert judged.out not in capsys.readouterr().err


def test_a_first_login_is_followed_by_the_tokens_at_once(judged, tmp_path):
    """The first dispatch after an install failed on a live cluster, a minute before its token was made."""
    (judged.home / "token").unlink()
    (judged.home / "bootstrap_code").write_text("GOOD")
    assert judged.step(NOW) == 0
    judged.step(NOW)
    assert (tmp_path / "judge/looker/token").exists()
