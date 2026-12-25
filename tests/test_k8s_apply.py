"""`ergon apply` (k8s_apply.py) against a fake kubectl that records every call."""
from __future__ import annotations

import base64
import json
import subprocess

import pytest
import yaml

from ergon import k8s_apply
from ergon.cli import main
from ergon.config import load
from ergon.state import StateDir

from test_fates import home, release  # noqa: F401  (fixtures)
from test_k8s import KEY_MARK, set_file

GH_MARK = "ghp-MARKER-github-token"


class FakeKubectl(k8s_apply.Kubectl):
    """Answers like a cluster: `exists` says whether the set runs already, `diff_rest` is the
    exit of the diff of every non-Job file, `jobs` maps a Job to (complete, its diff exit),
    `tasks` is what cabal reports running, `drain_rc` what `cbl drain --wait` exits with.
    `outcomes` is a Job's state once it ran ("Complete", "Failed" or "" for still running;
    default Complete); `cancel_rc` what `cbl drain --cancel` exits with, and `draining` what
    `cbl tasks --json` says after it. A Job's uid is `uid-<name>`; `events` maps a uid to its
    FailedCreate messages, and `pods` maps a Job to its pods (name, owner uid, waiting reason)."""

    def __init__(self, *, exists=True, secrets=(), diff_rest=0, jobs=None, tasks=(), drain_rc=0, get_fails=(),
                 outcomes=None, cancel_rc=0, draining=False, events=None, pods=None, values=None, login="",
                 log_in_rc=0):
        super().__init__(["kubectl"])
        self.values = dict(values or {})  # what each Secret holds, for apply's in-memory compare
        self.get_fails = set(get_fails)  # objects whose `get` fails with something other than NotFound
        self.exists, self.secrets, self.diff_rest = exists, set(secrets), diff_rest
        self.jobs = jobs if jobs is not None else {"fates-render": (True, 0), "fates-register": (True, 0)}
        self.tasks, self.drain_rc = list(tasks), drain_rc
        self.outcomes, self.cancel_rc, self.draining = outcomes or {}, cancel_rc, draining
        self.events, self.pods = events or {}, pods or {}
        self.calls: list[tuple[tuple[str, ...], bytes | None]] = []
        self.login, self.log_in_rc = login, log_in_rc  # what `cbl status` fails with, "" if it works
        self.held = False  # cabal is draining now; a re-applied cabal Deployment forgets it
        self.held_at_render_wait: list[bool] = []

    def run(self, *args, stdin=None, check=False):
        self.calls.append((args, stdin))
        rc, out = self._answer(args, stdin)
        if check and rc != 0:
            raise k8s_apply.ApplyError(f"kubectl {' '.join(args)} failed")
        return subprocess.CompletedProcess(args, rc, out.encode(), b"")

    def _answer(self, args, stdin):
        a = list(args)
        if any(x.startswith("go-template={{if .data}}{{index .data") for x in a):
            v = self.values.get(a[a.index("get") + 1].removeprefix("secret/"))
            return 0, (base64.b64encode(v).decode() if v is not None else "")
        if "cbl" in a:
            cmd = a[a.index("cbl") + 1:]
            if self.login and cmd != ["status"]:
                return 1, ""  # cabal refuses everything asked with a login that ended
            if cmd == ["status"]:
                return (1, self.login) if self.login else (0, "")
            if cmd[:1] == ["tasks"]:
                return 0, json.dumps({"tasks": self.tasks, "draining": self.draining})
            if cmd[:2] == ["drain", "--cancel"]:
                self.held = False
                return self.cancel_rc, "{}"
            if cmd[:1] == ["drain"]:
                self.held = not self.drain_rc
                return self.drain_rc, json.dumps({"tasks": self.tasks if self.drain_rc else []})
        if k8s_apply._LOG_IN in a:
            if not self.log_in_rc:
                self.login = ""
            return self.log_in_rc, ""
        if "get" in a and "--ignore-not-found" in a:
            obj = a[a.index("get") + 1]
            if obj in self.get_fails:
                return 1, ""
            there = self.exists if obj == "deploy/cabal" else obj.removeprefix("secret/") in self.secrets
            return 0, (obj if there else "")
        if "get" in a and "events" in a:
            uid = next(x for x in a if x.startswith("involvedObject.uid=")).split(",")[0].split("=")[1]
            return 0, json.dumps({"items": [{"message": m} for m in self.events.get(uid, [])]})
        if "get" in a and "pods" in a:
            job = next(x for x in a if x.startswith("job-name=")).removeprefix("job-name=")
            return 0, json.dumps({"items": [
                {"metadata": {"name": n, "ownerReferences": [{"uid": owner}]},
                 "status": {"containerStatuses": [{"name": "c", "state": {"waiting": {"reason": why, "message": "m"}}}]}}
                for n, owner, why in self.pods.get(job, [])]})
        if "get" in a and "jsonpath={.metadata.uid}" in a:
            return 0, "uid-" + next(x for x in a if x.startswith("job/")).removeprefix("job/")
        if a[:1] == ["apply"] and stdin and b"kind: Deployment" in stdin and b"\n  name: cabal\n" in stdin:
            self.held = False
        if "get" in a and any(x.startswith("job/") for x in a) and any(".type}" in x for x in a):
            name = next(x for x in a if x.startswith("job/")).removeprefix("job/")
            if name == "fates-render":
                self.held_at_render_wait.append(self.held)
            return 0, self.outcomes.get(name, "Complete")
        if "get" in a and any(x.startswith("job/") for x in a):
            name = next(x for x in a if x.startswith("job/")).removeprefix("job/")
            complete = self.jobs.get(name, (False, 1))[0]
            return 0, "True" if complete else ""
        if a[:1] == ["diff"]:
            docs = [d for d in yaml.safe_load_all(stdin.decode()) if d]
            if docs and all(d["kind"] == "Job" for d in docs):
                return self.jobs.get(docs[0]["metadata"]["name"], (False, 1))[1], ""
            return self.diff_rest, ""
        return 0, ""

    # what the apply did
    def applied(self) -> list[str]:
        out = []
        for args, stdin in self.calls:
            if args[:1] == ("apply",) and stdin:
                docs = [d for d in yaml.safe_load_all(stdin.decode()) if d] if b"kind: " in stdin else [json.loads(stdin)]
                out += [f"{d['kind']}/{d['metadata']['name']}" for d in docs]
        return out

    def secret_puts(self) -> dict[str, dict]:
        return {d["metadata"]["name"]: d["data"] for args, stdin in self.calls
                if args[:1] == ("apply",) and stdin and stdin.startswith(b"{")
                for d in [json.loads(stdin)]}

    def ran(self, *words: str) -> bool:
        return any(all(w in args for w in words) for args, _ in self.calls)


@pytest.fixture
def setup(tmp_path, release, home):  # noqa: F811
    p = set_file(tmp_path, release)
    st = StateDir("fates")
    st.ensure()
    st.write_secret("gh-token", GH_MARK + "\n")
    out = tmp_path / "out"
    assert main(["render", str(p), "-o", str(out), "--profile", "fates"]) == 0
    return load(p), out


def go(setup, k, **kw):
    s, out = setup
    return k8s_apply.apply(s, "fates", out, kubectl=k, **kw)


def test_a_fresh_cluster_gets_every_file_its_secrets_and_its_jobs_run(setup, capsys):
    k = FakeKubectl(exists=False, jobs={})
    assert go(setup, k) == 0
    puts = k.secret_puts()
    assert set(puts) == {"fates-cabal", "fates-github", "fates-model-gateway"}
    assert base64.b64decode(puts["fates-github"]["token"]).decode() == GH_MARK
    assert base64.b64decode(puts["fates-model-gateway"]["key"]).decode() == KEY_MARK
    assert len(base64.urlsafe_b64decode(base64.b64decode(puts["fates-cabal"]["master-key"]))) == 32
    # Values only ever on stdin: never in argv, never printed.
    argv = " ".join(" ".join(a) for a, _ in k.calls)
    printed = capsys.readouterr()
    for mark in (GH_MARK, KEY_MARK):
        assert mark not in argv and mark not in printed.out + printed.err
    assert k.ran("delete", "job/fates-render") and k.ran("get", "job/fates-render", "jsonpath={.status.conditions[?(@.status=='True')].type}")
    assert not k.ran("cbl")  # nothing running yet, so nothing to ask cabal
    applied = k.applied()
    assert applied[0] == "Namespace/fates"
    # Namespaces, then the Secrets, then the egress policies before any workload.
    first_policy = applied.index("NetworkPolicy/deny-egress")
    assert applied.index("Secret/fates-cabal") < first_policy < applied.index("Deployment/cabal")
    assert "Job/fates-render" in applied


def test_cabals_master_key_is_never_replaced(setup, capsys):
    k = FakeKubectl(secrets={"fates-cabal"})
    assert go(setup, k) == 0
    assert "fates-cabal" not in k.secret_puts()
    assert "kept (cabal's master key is never replaced)" in capsys.readouterr().out


def test_a_missing_source_keeps_the_clusters_secret_or_refuses(setup, tmp_path, capsys):
    (tmp_path / "gateway.key").unlink()
    k = FakeKubectl(secrets={"fates-cabal", "fates-model-gateway"})
    assert go(setup, k) == 0
    assert "fates-model-gateway" not in k.secret_puts()
    assert "isn't on this host; kept the one in the cluster" in capsys.readouterr().out
    k = FakeKubectl(secrets={"fates-cabal"})
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code == 78 and "fates-model-gateway doesn't exist" in str(e.value)
    assert not any(a.startswith("Deployment/") for a in k.applied())


def test_a_directory_that_isnt_the_current_render_is_refused(setup):
    s, out = setup
    (out / "10-cabal.yaml").write_text((out / "10-cabal.yaml").read_text() + "# edited\n")
    k = FakeKubectl()
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code == 78 and "10-cabal.yaml" in str(e.value)
    assert k.calls == []


def test_nothing_changed_runs_no_job_and_asks_cabal_only_if_its_login_works(setup, capsys):
    k = FakeKubectl(secrets={"fates-cabal"}, tasks=[{"target_agent": "temperance", "task_id": "t1"}],
                    values={"fates-github": GH_MARK.encode()})  # the cluster already holds the token
    assert go(setup, k) == 0
    assert [a[-1] for a, _ in k.calls if "cbl" in a] == ["status"] and not k.ran("restart") and not k.ran("delete") and not k.ran("logs")
    assert "Job/fates-render" not in k.applied()
    assert "kept 15-render-job.yaml (unchanged and completed)" in capsys.readouterr().out


def test_a_job_that_didnt_complete_runs_again_alone(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, jobs={"fates-render": (False, 0), "fates-register": (True, 0)})
    assert go(setup, k) == 0
    assert k.ran("delete", "job/fates-render") and "Job/fates-render" in k.applied()
    assert not k.ran("delete", "job/fates-register") and "Job/fates-register" not in k.applied()


def test_a_change_while_a_task_runs_is_refused_and_applies_nothing(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1,
                    tasks=[{"task_id": "t1", "target_agent": "temperance", "state": "working",
                            "started_at": "2026-12-21T19:44:04"}])
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code == 75 and "temperance: task t1" in str(e.value) and "--drain" in str(e.value)
    assert k.applied() == [] and not k.ran("delete")


def test_a_changed_job_alone_counts_as_a_change(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, jobs={"fates-render": (True, 2), "fates-register": (True, 0)}, tasks=[{"task_id": "t1",
                    "target_agent": "constance"}])
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code == 75


def test_drain_waits_then_applies_and_ends_the_drain(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1)
    assert go(setup, k, drain=True, timeout=60) == 0
    drain = next(i for i, (a, _) in enumerate(k.calls) if "drain" in a and "--wait" in a)
    cancel = next(i for i, (a, _) in enumerate(k.calls) if "--cancel" in a)
    first_apply = next(i for i, (a, _) in enumerate(k.calls) if a[:1] == ("apply",))
    assert drain < first_apply < cancel
    assert "60" in k.calls[drain][0]
    assert not k.ran("cbl", "tasks")


def test_a_drain_that_runs_out_ends_the_drain_and_applies_nothing(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, drain_rc=3, tasks=[{"task_id": "t1",
                    "target_agent": "prudence"}])
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k, drain=True, timeout=5)
    assert e.value.code == 75 and "1 task(s) still running after 5s" in str(e.value)
    assert k.ran("drain", "--cancel") and k.applied() == []


def test_a_drain_that_failed_says_so_not_that_tasks_still_run(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, drain_rc=1, tasks=[])
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k, drain=True, timeout=5)
    assert e.value.code == 75 and "the drain failed" in str(e.value) and "still running" not in str(e.value)
    assert k.ran("drain", "--cancel") and k.applied() == []


def test_force_skips_the_check_but_not_the_job_rule(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, tasks=[{"task_id": "t1", "target_agent": "prudence"}])
    assert go(setup, k, force=True) == 0
    assert not k.ran("tasks") and not k.ran("drain") and k.ran("delete", "job/fates-render")  # something else changed
    k = FakeKubectl(secrets={"fates-cabal"}, tasks=[{"task_id": "t1", "target_agent": "prudence"}])
    assert go(setup, k, force=True) == 0
    assert not k.ran("delete")  # nothing changed: the completed Job isn't run again


def test_a_post_only_set_takes_the_github_token_from_prudences_file(setup, tmp_path, release, home):  # noqa: F811
    p = set_file(tmp_path, release)
    p.write_text(p.read_text().replace('github_token_secret = "gh-token"\n', ""))
    st = StateDir("fates")
    st.write_secret("prudence-gh-token", "ghp-POST-ONLY\n")
    out = tmp_path / "out2"
    assert main(["render", str(p), "-o", str(out), "--profile", "fates"]) == 0
    k = FakeKubectl(exists=False, jobs={})
    assert k8s_apply.apply(load(p), "fates", out, kubectl=k) == 0
    assert base64.b64decode(k.secret_puts()["fates-github"]["token"]).decode() == "ghp-POST-ONLY"


def test_a_diff_that_fails_refuses_rather_than_guessing(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=2)
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code == 75 and "--force" in str(e.value)
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=2)
    assert go(setup, k, force=True) == 0  # the remedy the message names works
    assert k.ran("delete", "job/fates-render") and "Deployment/cabal" in k.applied()


def test_the_kubectl_command_comes_from_ergon_kubectl(monkeypatch):
    monkeypatch.setenv("ERGON_KUBECTL", "docker exec -i 'k3s box' kubectl")
    assert k8s_apply.Kubectl().argv == ["docker", "exec", "-i", "k3s box", "kubectl"]
    monkeypatch.delenv("ERGON_KUBECTL")
    assert k8s_apply.Kubectl().argv == ["kubectl"]


def test_the_cli_returns_the_refusals_code(setup, monkeypatch, capsys):
    s, out = setup
    monkeypatch.setattr(k8s_apply, "Kubectl", lambda: FakeKubectl(secrets={"fates-cabal"}, diff_rest=1,
                                                                   tasks=[{"task_id": "t1", "target_agent": "x"}]))
    assert main(["apply", str(s.path), str(out), "--profile", "fates"]) == 75
    assert "task(s) running" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["apply", str(s.path), str(out), "--drain", "--force"])


def test_an_interrupt_while_draining_ends_the_drain_and_applies_nothing(setup):
    class Interrupting(FakeKubectl):
        def run(self, *args, stdin=None, check=False):
            if "drain" in args and "--wait" in args:
                self.calls.append((args, stdin))
                raise KeyboardInterrupt
            return super().run(*args, stdin=stdin, check=check)

    k = Interrupting(secrets={"fates-cabal"}, diff_rest=1)
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k, drain=True, timeout=60)
    assert e.value.code == 130 and k.ran("drain", "--cancel") and k.applied() == []


@pytest.mark.parametrize("obj", ["secret/fates-cabal", "deploy/cabal"])
def test_a_get_that_fails_is_not_taken_for_not_found(setup, obj):
    # A blip on the master key's get must not mint a new key, and one on cabal's must not skip
    # the busy check (Prudence, PR 163).
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, get_fails={obj},
                    tasks=[{"task_id": "t1", "target_agent": "prudence"}])
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k, force=(obj == "secret/fates-cabal"))
    assert e.value.code == 75 and obj in str(e.value)
    assert "fates-cabal" not in k.secret_puts() and not any(a.startswith("Deployment/") for a in k.applied())


def test_ctrl_c_during_the_apply_ends_the_drain_and_exits_130(setup, monkeypatch, capsys):
    s, out = setup

    class Interrupting(FakeKubectl):
        def run(self, *args, stdin=None, check=False):
            if args[:1] == ("apply",) and stdin and b"kind: Deployment" in stdin:
                raise KeyboardInterrupt
            return super().run(*args, stdin=stdin, check=check)

    k = Interrupting(secrets={"fates-cabal"}, diff_rest=1)
    monkeypatch.setattr(k8s_apply, "Kubectl", lambda: k)
    assert main(["apply", str(s.path), str(out), "--profile", "fates", "--drain"]) == 130
    assert k.ran("drain", "--cancel") and "interrupted" in capsys.readouterr().err


def test_a_failed_job_fails_the_apply_at_once(setup, monkeypatch):
    # kubectl wait --for=condition=complete sat out the timeout on a Failed Job (ergon issue 165).
    monkeypatch.setattr(k8s_apply.time, "sleep", lambda _: pytest.fail("polled a Job that had failed"))
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-register": "Failed"})
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert e.value.code != 0 and "fates-register failed" in str(e.value)
    assert k.ran("logs", "job/fates-register")


def test_a_job_whose_pod_cant_be_created_fails_the_apply_at_once(setup, monkeypatch):
    # No Job condition is set while its controller retries a refused pod (ergon issue 43).
    monkeypatch.setattr(k8s_apply.time, "sleep", lambda _: pytest.fail("polled a Job that can't run"))
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-render": ""},
                    events={"uid-fates-render": ['violates PodSecurity "restricted:latest"']})
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert "fates-render can't run: its pod can't be created" in str(e.value) and "PodSecurity" in str(e.value)


def test_a_refusal_the_controller_got_past_is_waited_on(setup, monkeypatch):
    # A FailedCreate from a quota briefly full stays in the events after a pod is made (PR 75 review).
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-render": ""},
                    events={"uid-fates-render": ["exceeded quota"]},
                    pods={"fates-render": [("p", "uid-fates-render", "ContainerCreating")]})
    polls = []

    def sleep(_):
        polls.append(1)
        k.outcomes["fates-render"] = "Complete"
    monkeypatch.setattr(k8s_apply.time, "sleep", sleep)
    assert go(setup, k) == 0 and polls == [1]


@pytest.mark.parametrize("reason", sorted(k8s_apply.STUCK_REASONS))
def test_a_job_whose_pod_waits_on_its_image_or_config_fails_the_apply_at_once(setup, monkeypatch, reason):
    monkeypatch.setattr(k8s_apply.time, "sleep", lambda _: pytest.fail("polled a Job that can't run"))
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-render": ""},
                    pods={"fates-render": [("fates-render-x", "uid-fates-render", reason)]})
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert f"fates-render can't run: container c of pod fates-render-x is waiting: {reason}" in str(e.value)


def test_a_pull_that_may_still_work_or_an_old_jobs_pod_and_events_are_waited_on(setup, monkeypatch):
    # ErrImagePull can be a registry hiccup; a deleted Job of the same name isn't this one.
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-render": ""},
                    events={"uid-old": ["refused"]},
                    pods={"fates-render": [("a", "uid-fates-render", "ErrImagePull"), ("b", "uid-old", "ImagePullBackOff")]})
    polls = []

    def sleep(_):
        polls.append(1)
        k.outcomes["fates-render"] = "Complete"
    monkeypatch.setattr(k8s_apply.time, "sleep", sleep)
    assert go(setup, k) == 0 and polls == [1]


def test_a_job_still_running_at_the_deadline_times_out(setup, monkeypatch):
    monkeypatch.setattr(k8s_apply, "JOB_TIMEOUT_S", 0)
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False, outcomes={"fates-render": ""})
    with pytest.raises(k8s_apply.ApplyError) as e:
        go(setup, k)
    assert "fates-render didn't complete in 0s" in str(e.value)


def test_a_job_that_runs_a_while_is_polled_until_it_completes(setup, monkeypatch):
    k = FakeKubectl(secrets={"fates-cabal"}, exists=False)
    k.outcomes["fates-render"] = ""
    monkeypatch.setattr(k8s_apply.time, "sleep", lambda _: k.outcomes.update({"fates-render": "Complete"}))
    assert go(setup, k) == 0


def test_the_drain_ends_after_cabals_rollout(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1)
    assert go(setup, k, drain=True, timeout=60) == 0
    calls = [" ".join(a) for a, _ in k.calls]
    roll = next(i for i, c in enumerate(calls) if "rollout status deploy/cabal" in c)
    cancel = next(i for i, c in enumerate(calls) if "drain --cancel" in c)
    assert roll < cancel


@pytest.mark.parametrize("draining, warns", [(False, False), (True, True)])
def test_a_failed_cancel_warns_only_if_cabal_still_drains(setup, capsys, draining, warns):
    # A restart of cabal ends its drain and the cancel can then fail; a failed cancel is worth a
    # warning only when cabal still drains (ergon issue 166).
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, cancel_rc=1, draining=draining)
    assert go(setup, k, drain=True, timeout=60) == 0
    out = capsys.readouterr()
    assert ("couldn't end cabal's drain" in out.err) is warns
    assert ("reports it isn't draining" in out.out) is (not warns)


# --- [deploy] api_server read from the cluster (issue 186) -----------------------------------

class SliceKubectl(k8s_apply.Kubectl):
    """Answers only `get endpointslices` with `slices` (or fails with rc), and records calls."""

    def __init__(self, slices=(), rc=0):
        super().__init__(["kubectl"])
        self.slices, self.rc, self.calls = list(slices), rc, []

    def run(self, *args, stdin=None, check=False):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.rc, json.dumps({"items": self.slices}).encode(), b"boom")


def ep_slice(addrs, port=6443, kind="IPv4"):
    return {"addressType": kind, "endpoints": [{"addresses": addrs}], "ports": [{"name": "https", "port": port}]}


def no_api_set(tmp_path, release, **kw):
    from test_k8s import IMAGE
    return load(set_file(tmp_path, release, deploy=f'image = "{IMAGE}"', **kw))


def test_an_unset_api_server_is_read_from_the_cluster(tmp_path, release, home):
    k = SliceKubectl([ep_slice(["10.0.0.9"]), ep_slice(["fd00::1"], kind="IPv6")])
    s = k8s_apply.with_api_server(no_api_set(tmp_path, release), "fates", k)
    assert s.deploy.api_server == "10.0.0.9:6443"
    assert k.calls == [("get", "endpointslices", "-n", "default", "-l", "kubernetes.io/service-name=kubernetes",
                        "-o", "json")]


def test_an_api_server_in_the_set_file_wins_and_no_cluster_call_is_made(tmp_path, release, home):
    k = SliceKubectl([ep_slice(["10.0.0.9"])])
    s = load(set_file(tmp_path, release))
    assert k8s_apply.with_api_server(s, "fates", k) is s
    assert k.calls == []


def test_no_cluster_call_without_a_runner_pod(tmp_path, release, home):
    k = SliceKubectl([ep_slice(["10.0.0.9"])])
    s = no_api_set(tmp_path, release, runner='["runner-exec"]')
    assert k8s_apply.with_api_server(s, "fates", k).deploy.api_server is None
    assert k.calls == []


@pytest.mark.parametrize("slices", [[], [ep_slice(["10.0.0.9", "10.0.0.10"])],
                                    [ep_slice(["10.0.0.9"]), ep_slice(["10.0.0.9"], port=443)]])
def test_anything_but_one_address_and_one_port_is_refused(tmp_path, release, home, slices):
    with pytest.raises(k8s_apply.ApplyError, match=r"set \[deploy\] api_server") as e:
        k8s_apply.with_api_server(no_api_set(tmp_path, release), "fates", SliceKubectl(slices))
    assert e.value.code == 78


def test_a_failed_cluster_read_is_a_temporary_failure(tmp_path, release, home):
    with pytest.raises(k8s_apply.ApplyError, match="can't read the API server") as e:
        k8s_apply.with_api_server(no_api_set(tmp_path, release), "fates", SliceKubectl(rc=1))
    assert e.value.code == k8s_apply.EX_TEMPFAIL


def test_a_kubectl_that_cant_start_is_a_temporary_failure_not_a_traceback(tmp_path, release, home):
    with pytest.raises(k8s_apply.ApplyError, match=r"can't read the API server.*set \[deploy\] api_server") as e:
        k8s_apply.with_api_server(no_api_set(tmp_path, release), "fates",
                                  k8s_apply.Kubectl([str(tmp_path / "no-such-kubectl")]))
    assert e.value.code == k8s_apply.EX_TEMPFAIL


@pytest.mark.parametrize("out", [b"Welcome to the cluster!\n{}", b"[]"])
def test_output_that_isnt_the_expected_json_is_a_temporary_failure(tmp_path, release, home, out):
    class Banner(SliceKubectl):
        def run(self, *args, stdin=None, check=False):
            return subprocess.CompletedProcess(args, 0, out, b"")
    with pytest.raises(k8s_apply.ApplyError, match="isn't the JSON list expected") as e:
        k8s_apply.with_api_server(no_api_set(tmp_path, release), "fates", Banner())
    assert e.value.code == k8s_apply.EX_TEMPFAIL


def test_render_reads_the_address_and_writes_it_into_prudences_egress(tmp_path, release, home, monkeypatch):
    monkeypatch.setattr(k8s_apply, "Kubectl", lambda *a, **kw: SliceKubectl([ep_slice(["10.0.0.9"])]))
    out = tmp_path / "out"
    assert main(["render", str(no_api_set(tmp_path, release).path), "--profile", "fates", "-o", str(out)]) == 0
    text = "".join(p.read_text() for p in sorted(out.glob("*.yaml")))
    assert "10.0.0.9/32" in text

def test_the_seats_go_in_after_the_render_job_completes_and_inside_the_drain(setup):
    # ergon issue 177: a seat reads the render Job's output only at start, so a seat rolled
    # before the Job completes would start on the old Fates.
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1)
    assert go(setup, k, drain=True, timeout=60) == 0
    calls = [a for a, _ in k.calls]
    waited = next(i for i, a in enumerate(calls) if a[:3] == ("-n", "fates", "get") and "job/fates-render" in a)
    seats = [i for i, (a, stdin) in enumerate(k.calls)
             if a[:1] == ("apply",) and stdin and b"kind: Deployment" in stdin and b"\n  name: temperance\n" in stdin]
    cancel = next(i for i, a in enumerate(calls) if "--cancel" in a)
    assert seats and waited < min(seats) and max(seats) < cancel


def test_no_wait_still_waits_for_the_render_job_before_the_seats_and_for_nothing_else(setup):
    # ergon issue 113: with data kept from an earlier install, a seat finds the old agent.yaml.
    k = FakeKubectl(exists=False, jobs={})
    assert go(setup, k, wait=False) == 0
    waited = next(i for i, (a, _) in enumerate(k.calls) if "job/fates-render" in a and any(".type}" in x for x in a))
    seats = [i for i, (_, stdin) in enumerate(k.calls)
             if stdin and b"kind: Deployment" in stdin and b"\n  name: temperance\n" in stdin]
    assert seats and waited < min(seats)
    assert not k.ran("rollout") and not any("job/fates-register" in a and "get" in a for a, _ in k.calls)


def test_no_wait_puts_no_seat_in_when_the_render_job_fails(setup):
    k = FakeKubectl(exists=False, jobs={}, outcomes={"fates-render": "Failed"})
    with pytest.raises(k8s_apply.ApplyError, match="fates-render failed"):
        go(setup, k, wait=False)
    assert "Deployment/cabal" in k.applied() and "Deployment/temperance" not in k.applied()


def test_a_restarted_cabal_is_drained_again_before_the_render_job_and_the_seats(setup):
    # Prudence on PR 190: cabal keeps its drain in memory, so a rolled cabal would take work
    # while the render Job runs and the seats are replaced.
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1)
    assert go(setup, k, drain=True, timeout=60) == 0
    assert k.held_at_render_wait and all(k.held_at_render_wait)
    calls = [a for a, _ in k.calls]
    seats_ready = [i for i, a in enumerate(calls) if "rollout" in a and "deploy/temperance" in a]
    cancel = next(i for i, a in enumerate(calls) if "--cancel" in a)
    assert seats_ready and max(seats_ready) < cancel


def test_a_cabal_that_wont_drain_again_stops_the_apply_before_the_seats(setup, monkeypatch):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1)
    real = k._answer
    def answer(args, stdin):
        a = list(args)
        if "cbl" in a and a[a.index("cbl") + 1:][:1] == ["drain"] and "--wait" not in a and "--cancel" not in a:
            return 1, "{}"
        return real(args, stdin)
    monkeypatch.setattr(k, "_answer", answer)
    with pytest.raises(k8s_apply.ApplyError, match="couldn't be drained again"):
        go(setup, k, drain=True, timeout=60)
    assert "Deployment/temperance" not in k.applied()
    assert k.ran("drain", "--cancel")


# -- a helper with rights in the set's namespaces only (bento's setup helper) ------------------

CLUSTER_KINDS = {"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}


def test_namespaced_only_sends_no_cluster_scoped_object_to_diff_or_apply(setup):
    k = FakeKubectl(exists=True, jobs={"fates-render": (True, 0), "fates-register": (True, 0)}, diff_rest=1)
    assert go(setup, k, namespaced_only=True) == 0
    sent = [d for args, stdin in k.calls if args[:1] in (("apply",), ("diff",)) and stdin and b"kind: " in stdin
            for d in yaml.safe_load_all(stdin.decode()) if d]
    assert sent and not [d for d in sent if d["kind"] in CLUSTER_KINDS]
    applied = k.applied()
    # Everything namespaced still goes in: the PVC, cabal, the runners' Roles and bindings.
    for want in ("PersistentVolumeClaim/fates-data", "Deployment/cabal", "Role/runner-prudence", "RoleBinding/runner-prudence"):
        assert want in applied


def test_without_namespaced_only_the_cluster_scoped_objects_are_applied(setup):
    k = FakeKubectl(exists=False, jobs={})
    assert go(setup, k) == 0
    applied = k.applied()
    for want in ("Namespace/fates", "Namespace/fates-runners", "ValidatingAdmissionPolicy/fates-runner-template",
                 "ValidatingAdmissionPolicyBinding/fates-runner-template"):
        assert want in applied


def test_render_cluster_scoped_prints_exactly_what_namespaced_only_leaves_out(setup, capsys):
    s, out = setup
    capsys.readouterr()
    assert main(["render", str(s.path), "--profile", "fates", "--cluster-scoped"]) == 0
    printed = [d for d in yaml.safe_load_all(capsys.readouterr().out) if d]
    rendered = [d for p in sorted(out.glob("*.yaml")) for d in yaml.safe_load_all(p.read_text()) if d]
    assert printed == [d for d in rendered if d["kind"] in CLUSTER_KINDS]
    assert {d["kind"] for d in printed} == CLUSTER_KINDS
    assert all("namespace" not in d["metadata"] for d in printed)


def test_render_without_out_or_cluster_scoped_is_refused(setup, capsys):
    s, _ = setup
    assert main(["render", str(s.path), "--profile", "fates"]) != 0
    assert "-o DIR" in capsys.readouterr().err


# -- a login to cabal that ended (issue 112) ---------------------------------------------

@pytest.mark.parametrize("changed", [0, 1])
def test_an_ended_login_is_replaced_before_anything_asks_cabal(setup, changed, capsys):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=changed, login="status failed: token expired")
    assert go(setup, k) == 0
    calls = [" ".join(a) for a, _ in k.calls]
    restart = next(i for i, c in enumerate(calls) if "rollout restart deploy/cabal" in c)
    log_in = next(i for i, c in enumerate(calls) if k8s_apply._LOG_IN in c)
    assert "rollout status deploy/cabal" in calls[restart + 1] and restart < log_in
    assert not any("cbl tasks" in c or c.startswith("apply") for c in calls[:log_in])
    assert "has ended" in capsys.readouterr().out


def test_no_new_login_stops_the_apply_with_nothing_applied(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, login="status failed: token expired", log_in_rc=1)
    with pytest.raises(k8s_apply.ApplyError, match="gave no new one") as e:
        go(setup, k)
    assert e.value.code == 75 and k.applied() == []


def test_a_cabal_that_is_down_is_not_restarted_for_a_login(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, diff_rest=1, login="could not reach daemon at http://127.0.0.1:7400")
    with pytest.raises(k8s_apply.ApplyError, match="can't ask cabal"):
        go(setup, k)
    assert not k.ran("restart") and k.applied() == []


@pytest.mark.parametrize("code_after", [0, 1])
def test_the_log_in_script_trades_the_code_once_cabal_writes_it(tmp_path, code_after):
    # The real shell script against a cbl that has no login until it is given the right code.
    cbl = tmp_path / "bin" / "cbl"
    cbl.parent.mkdir()
    cbl.write_text('#!/bin/sh\necho "$@" >> "$CABAL_HOME/calls"\n'
                   'case "$1" in status) [ -f "$CABAL_HOME/in" ];; login) [ "$3" = GOOD ] && touch "$CABAL_HOME/in";; esac\n')
    cbl.chmod(0o755)
    (tmp_path / "bin" / "sleep").write_text('#!/bin/sh\nprintf GOOD > "$CABAL_HOME/bootstrap_code"\n')
    (tmp_path / "bin" / "sleep").chmod(0o755)
    if not code_after:
        (tmp_path / "bootstrap_code").write_text("GOOD\n")
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "CABAL_HOME": str(tmp_path)}
    assert subprocess.run(["sh", "-c", k8s_apply._LOG_IN], env=env, timeout=20).returncode == 0
    assert (tmp_path / "calls").read_text().splitlines()[-1] == "login --code GOOD"


def test_force_still_replaces_an_ended_login(setup):
    k = FakeKubectl(secrets={"fates-cabal"}, login="status failed: token expired")
    assert go(setup, k, force=True) == 0
    assert k.login == "" and k.ran("rollout", "restart", "deploy/cabal")
