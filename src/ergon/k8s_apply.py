"""`ergon apply`: put a set's rendered manifests into a cluster (render design, step 3 PR 2).

The manifests come from `ergon render`; the set file says where each Secret's value comes from.
The order is the design's:

1. The directory must be exactly what `ergon render` writes for this set and profile now, so
   what goes in is what was reviewed and the Secrets line up with it.
2. `kubectl diff` says what would change. If the cluster already runs the set and something
   would, cabal is asked for its running tasks (`cbl tasks --json` in the cabal pod). A busy set
   is refused (exit 75): a restart loses a running review. `--drain` lets those tasks finish
   first, with cabal taking no new work meanwhile; `--force` goes ahead.
3. Secrets: each one is created or updated from its source, its value passed to kubectl on
   stdin and never through argv or ergon's output (knowledge 6838). A Secret whose source isn't
   on this host but which already exists is left as it is. cabal's master key is made once and
   never replaced: cabal couldn't decrypt what it stored with the old one. With a sign-in, so is
   the Work page's session key (`<set>-serve-session`); one that exists without its `key` is
   refused. With `[cabal] meter = true`, so is each metered seat's meter key
   (`<set>-meter-<seat>`); one that isn't 16 to 256 letters, digits, `-` and `_` is refused
   (exit 78). A Deployment that reads a Secret only when it starts (through env or a subPath
   mount) carries that Secret's generation from ConfigMap `<set>-secret-generations` in its pod
   template. The generation goes up, before the value is written, when a value from its source
   differs from the cluster's or a meter key is about to be made, for a Secret a running
   Deployment reads. A reader whose stamp lags rolls once when its file goes in; step 2 counts
   that as a change, so running tasks are never cut off unasked.
4. A Job runs again only when something else changed, its own spec
   changed or it hasn't completed: the render Job rewrites the Fates that seats read. Such a Job
   is deleted first, since a Job can't be changed in place. Then every file is applied in name
   order, and each file top to bottom. 00 is the namespaces (and the volume's claim), 05 the
   egress policies, and each seat's file starts with its ingress policy, so a pod never starts
   with more access than the policies give it, and an apply that stops partway leaves less
   access, not more.
5. Wait for the Jobs that ran.

The kubectl command comes from ERGON_KUBECTL (default `kubectl`), split like a shell would, so a
cluster in a container is `ERGON_KUBECTL="docker exec -i k3s kubectl"`. Manifests go to kubectl on
stdin, never as paths, so that works.
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import json
import logging
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any
from pathlib import Path

from .config import Set
from .k8s import (DATA, Render, dump, meter_secret, runner_seats, secret_names, seats, serve_oidc_secret, serve_secret,
                  serve_session_secret, split, ssh_secret)
from .state import StateDir
from .work import describe

log = logging.getLogger(__name__)

EX_TEMPFAIL = 75  # as `ergon down` uses it: a busy set, or one ergon can't read
EX_FAILED = 1
JOB_TIMEOUT_S = 600
JOB_POLL_S = 3.0
CABAL_ROLLOUT_S = 300
#: A Job pod's container waiting for one of these won't start without a new image or render, so
#: the Job never reaches Complete or Failed (ergon issue 43). ErrImagePull isn't here: it can be
#: a registry hiccup, and turns into ImagePullBackOff once the retry fails too.
STUCK_REASONS = frozenset({"ImagePullBackOff", "ErrImageNeverPull", "InvalidImageName",
                           "CreateContainerConfigError", "CreateContainerError"})


class ApplyError(Exception):
    """A refusal or failure, with the exit code to use."""

    def __init__(self, msg: str, code: int = EX_FAILED):
        super().__init__(msg)
        self.code = code


class Kubectl:
    def __init__(self, argv: list[str] | None = None):
        self.argv = argv or shlex.split(os.environ.get("ERGON_KUBECTL", "kubectl"))

    def run(self, *args: str, stdin: bytes | None = None, check: bool = False) -> subprocess.CompletedProcess:
        log.debug("kubectl %s", " ".join(args))
        r = subprocess.run([*self.argv, *args], input=stdin, capture_output=True, check=False)
        if check and r.returncode != 0:
            raise ApplyError(f"kubectl {' '.join(args)} failed: {_text(r.stderr or r.stdout)[-400:]}")
        return r


def cluster_api_server(k: Kubectl) -> str:
    """The API server's "<ip>:<port>" as pods reach it, from the `kubernetes` Service's
    EndpointSlices in namespace default. Refuses anything but one IPv4 address and one port,
    the single-server shape [deploy] api_server is limited to (ergon issue 186)."""
    def unread(why: str) -> ApplyError:
        return ApplyError("can't read the API server's address from the cluster (set [deploy] api_server "
                          f"instead): {why}", EX_TEMPFAIL)

    try:  # a kubectl that can't start (not installed, say) is a failed read too, not a traceback
        r = k.run("get", "endpointslices", "-n", "default", "-l", "kubernetes.io/service-name=kubernetes",
                  "-o", "json")
    except OSError as e:
        raise unread(str(e)) from e
    if r.returncode != 0:
        raise unread(_text(r.stderr)[-300:])
    try:
        items = json.loads(r.stdout or b"{}").get("items", [])
    except (ValueError, AttributeError) as e:
        raise unread(f"kubectl's output isn't the JSON list expected: {_text(r.stdout)[:200]}") from e
    addrs, ports = set(), set()
    for item in items:
        if item.get("addressType") != "IPv4":
            continue
        for e in item.get("endpoints") or []:
            addrs.update(e.get("addresses") or [])
        ports.update(p["port"] for p in item.get("ports") or [] if p.get("port"))
    if len(addrs) != 1 or len(ports) != 1:
        raise ApplyError(f"the cluster's API server has addresses {sorted(addrs)} and ports {sorted(ports)}; "
                         "set [deploy] api_server to the one the Fates' runner pods should use", 78)
    return f"{addrs.pop()}:{ports.pop()}"


def with_api_server(s: Set, profile: str, k: Kubectl) -> Set:
    """The set, with [deploy] api_server read from the cluster when a Fate's runner pod or
    `ergon serve` ([serve]) needs it and the set file leaves it out. An address in the set file always wins."""
    d = s.deploy
    needs = s.serve.declared or runner_seats(s, seats(s, profile))
    if d is None or d.api_server or not needs:
        return s
    api = cluster_api_server(k)
    print(f"ergon: api_server {api}, read from the cluster ([deploy] api_server is unset)")
    return dataclasses.replace(s, deploy=dataclasses.replace(d, api_server=api))


def exists(k: Kubectl, ns: str, obj: str) -> bool:
    """Whether `obj` (kind/name) exists. Only NotFound is "no": any other failure (a timeout,
    the API server away) raises, so a blip can't pass for an empty cluster (Prudence, PR 163)."""
    r = k.run("-n", ns, "get", obj, "--ignore-not-found", "-o", "name")
    if r.returncode != 0:
        raise ApplyError(f"can't tell whether {obj} exists in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    return bool(_text(r.stdout))


def secret_has_template(key: str) -> str:
    """The go-template secret_has asks kubectl for: "yes" when the Secret's data holds `key`."""
    return f'go-template={{{{if .data}}}}{{{{if index .data "{key}"}}}}yes{{{{end}}}}{{{{end}}}}'


def secret_has(k: Kubectl, ns: str, name: str, key: str) -> bool:
    """Whether Secret `name` holds a non-empty `key`. The template prints only "yes", so the
    value never reaches ergon."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", key):
        raise ValueError(f"not a Secret key: {key!r}")
    # The outer `if .data`: on a Secret with no data at all, `index` on nil fails (exit 1).
    r = k.run("-n", ns, "get", f"secret/{name}", "-o", secret_has_template(key))
    if r.returncode != 0:
        raise ApplyError(f"can't read secret {name} in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    return _text(r.stdout) == "yes"


#: What a meter key may hold: secrets.token_urlsafe's alphabet, safe in a URL path and in sed.
METER_KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,256}")


def meter_key_ok(k: Kubectl, ns: str, name: str, key: str) -> bool:
    """Whether an existing meter Secret's key is one a seat can use. The value is read into
    memory to check it and is never printed or put in an error."""
    r = k.run("-n", ns, "get", f"secret/{name}", "-o", f"jsonpath={{.data.{key}}}")
    if r.returncode != 0:
        raise ApplyError(f"can't read secret {name} in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    try:
        value = base64.b64decode(_text(r.stdout), validate=True).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return False
    return bool(METER_KEY_RE.fullmatch(value))


def _text(b: bytes | str | None) -> str:
    return (b.decode(errors="replace") if isinstance(b, bytes) else (b or "")).strip()


def check_dir(s: Set, profile: str, out: Path, r: Render) -> dict[str, list[dict]]:
    """The files this set renders to now; refuses a directory that differs from them."""
    files = r.files()
    want = {name: dump(s.path, docs, profile) for name, docs in files.items()}
    have = {p.name: p.read_text() for p in sorted(out.glob("*.yaml"))}
    if have != want:
        stale = sorted(n for n in want.keys() | have.keys() if have.get(n) != want.get(n))
        raise ApplyError(f"{out} isn't what `ergon render` writes for {s.path} (profile {profile}) now: "
                         f"{', '.join(stale)} differ. Render again, review, then apply.", 78)
    return files


def cbl(k: Kubectl, r: Render, *args: str) -> subprocess.CompletedProcess:
    return cbl_of(k, r.s, *args)


def cbl_of(k: Kubectl, s: Set, *args: str) -> subprocess.CompletedProcess:
    """cabal's CLI in the cabal pod of a set that is in the cluster."""
    return k.run("-n", s.deploy.namespace if s.deploy else s.name, "exec", "deploy/cabal", "--", "env",
                 f"CABAL_HOME={StateDir(s.name, DATA).cabal_home}", f"CABAL_URL=http://127.0.0.1:{s.cabal_port}", "cbl", *args)


#: Trades cabal's bootstrap code for a login, inside cabal's pod. cabal's login container may get
#: there first, so a login that works ends it too.
_LOG_IN = ('i=0; while [ $i -lt 60 ]; do cbl status >/dev/null 2>&1 && exit 0; '
           'code=$(cat "$CABAL_HOME/bootstrap_code" 2>/dev/null) && [ -n "$code" ] && '
           'cbl login --code "$code" >/dev/null 2>&1 && exit 0; i=$((i+1)); sleep 2; done; exit 1')


def revive_login(k: Kubectl, r: Render) -> None:
    """Give the set a new operator login if its own has ended (ergon issue 112). Every check below
    asks cabal with it, so a set whose login ended could never be applied again. cabal makes a
    bootstrap code only at start, so this restarts it, and tasks running then are cut off: with
    no login there is no way to ask which."""
    st = cbl(k, r, "status")
    if st.returncode == 0 or "expired" not in _text(st.stderr) + _text(st.stdout):
        return
    print(f"ergon: {r.s.name}'s login to its cabal has ended; restarting cabal for a new one", flush=True)
    k.run("-n", r.ns, "rollout", "restart", "deploy/cabal", check=True)
    k.run("-n", r.ns, "rollout", "status", "deploy/cabal", f"--timeout={CABAL_ROLLOUT_S}s", check=True)
    done = k.run("-n", r.ns, "exec", "deploy/cabal", "--", "env", f"CABAL_HOME={r.state.cabal_home}",
                 f"CABAL_URL=http://127.0.0.1:{r.s.cabal_port}", "sh", "-c", _LOG_IN)
    if done.returncode != 0:
        raise ApplyError(f"{r.s.name}'s login to its cabal has ended, and cabal gave no new one after a restart; "
                         f"see `kubectl -n {r.ns} logs deploy/cabal`. Nothing was applied.", EX_TEMPFAIL)


def _job_files(files: dict[str, list[dict]]) -> list[str]:
    return [n for n in sorted(files) if all(d["kind"] == "Job" for d in files[n])]


def plan(k: Kubectl, r: Render, body: Callable[[str], bytes], files: dict[str, list[dict]],
         force: bool = False) -> tuple[bool, list[str]]:
    """What applying would change: (whether anything but the Jobs changes, the Job files to run).

    The Jobs are diffed one by one. A Job's pod template can't be changed, so its diff exits 2
    ("field is immutable", seen on k3s) when the template changed; any non-zero exit counts as
    a change. Every Job runs again when anything else changed (the render Job's input is the
    set's ConfigMap); otherwise only a Job whose own spec changed or that hasn't completed. A
    diff of the rest that fails refuses (75), unless `force`: then everything counts as changed."""
    jobs = _job_files(files)
    rest = b"".join(body(n) for n in sorted(files) if n not in jobs)
    d = k.run("diff", "-f", "-", stdin=rest)
    if d.returncode not in (0, 1):
        if force:
            print(f"ergon: kubectl diff failed ({_text(d.stderr)[-200:]}); --force: applying everything")
            return True, jobs
        raise ApplyError(f"kubectl diff failed, so I can't tell what would change: {_text(d.stderr)[-300:]}. "
                         "Apply anyway with --force.", EX_TEMPFAIL)
    if d.returncode == 1:
        return True, jobs
    run = []
    for n in jobs:
        name = files[n][0]["metadata"]["name"]
        done = k.run("-n", r.ns, "get", f"job/{name}", "-o",
                     "jsonpath={.status.conditions[?(@.type=='Complete')].status}")
        if _text(done.stdout) != "True" or k.run("diff", "-f", "-", stdin=body(n)).returncode != 0:
            run.append(n)
    return False, run


def guard_busy(k: Kubectl, r: Render, changed: bool, jobs: list[str], *, drain: bool, force: bool,
               timeout: float, why: list[str] = ()) -> bool:
    """Refuse (ApplyError 75) if applying would change the set while cabal has tasks running.
    True if a drain was started, so the caller ends it after the apply."""
    if force:
        print("ergon: --force: not checking for running tasks")
        return False
    if not changed and not jobs:
        print("ergon: nothing would change")
        return False
    if drain:
        print(f"ergon: draining {r.s.name}: cabal takes no new work while running tasks finish", flush=True)
        try:
            w = cbl(k, r, "drain", "--deadline", f"{timeout:g}", "--wait", "--json")
        except KeyboardInterrupt:
            # The drain may have started; cancelling is a no-op if it didn't (as `ergon down`).
            undrain(k, r)
            raise ApplyError("interrupted while draining; not applying, and cabal takes work again", 130)
        if w.returncode != 0:
            undrain(k, r)
            left = _json(w.stdout).get("tasks", [])
            if left:  # timed out: only these words say tasks still ran (the setup helper matches them)
                raise ApplyError(f"{len(left)} task(s) still running after {timeout:g}s; not applying. Wait "
                                 "longer, or apply with --force.", EX_TEMPFAIL)
            raise ApplyError(f"the drain failed ({_text(w.stderr)[-200:]}); not applying. Apply again, or apply "
                             "with --force.", EX_TEMPFAIL)
        return True
    t = cbl(k, r, "tasks", "--json")
    if t.returncode != 0:
        raise ApplyError(f"can't ask cabal for its running tasks ({_text(t.stderr)[-200:]}). "
                         "Apply anyway with --force.", EX_TEMPFAIL)
    tasks = _json(t.stdout).get("tasks", [])
    if tasks:
        lines = "\n".join(f"  {line}" for line in describe(tasks))
        restarts = "".join(f"\n  {w}" for w in why)
        raise ApplyError(f"{r.s.name} has {len(tasks)} task(s) running; applying would change the set under them:\n"
                         f"{lines}{restarts}\nLet them finish with --drain, or apply now with --force (they fail).",
                         EX_TEMPFAIL)
    print("ergon: cabal has no tasks running")
    return False


def _deploys(docs: list[dict], name: str) -> bool:
    return any(d.get("kind") == "Deployment" and d["metadata"]["name"] == name for d in docs)


def redrain(k: Kubectl, r: Render, timeout: float) -> None:
    """Drain cabal again after its file went in. cabal keeps its drain in memory, so if the
    apply rolled it, the new pod takes work while the render Job runs and the seats are
    replaced (ergon issue 177). Draining a cabal that already drains only moves the deadline."""
    k.run("-n", r.ns, "rollout", "status", "deploy/cabal", f"--timeout={CABAL_ROLLOUT_S}s")
    if cbl(k, r, "drain", "--deadline", f"{timeout:g}", "--json").returncode != 0:
        raise ApplyError("cabal restarted and couldn't be drained again, so the rest of the set wasn't "
                         "applied; apply again once it's up", EX_TEMPFAIL)


def undrain(k: Kubectl, r: Render) -> None:
    """End the drain. If the apply rolled cabal, wait for the new pod first: `exec deploy/cabal`
    could otherwise reach the old one on its way out. If the cancel fails, warn only when
    cabal says it still drains, or can't say: the drain is in cabal's memory, so a restart
    ends it too, and the cancel then has nothing to end (ergon issue 166)."""
    k.run("-n", r.ns, "rollout", "status", "deploy/cabal", f"--timeout={CABAL_ROLLOUT_S}s")
    if cbl(k, r, "drain", "--cancel").returncode == 0:
        return
    t = cbl(k, r, "tasks", "--json")
    if t.returncode == 0 and _json(t.stdout).get("draining") is False:
        print("ergon: the drain cancel failed, but cabal reports it isn't draining")
        return
    print(f"ergon: couldn't end cabal's drain; it may still refuse new work. End it with "
          f"`cbl drain --cancel` in the cabal pod of {r.ns}.", file=sys.stderr)


def job_stuck(k: Kubectl, r: Render, job: str, uid: str) -> str:
    """Why the Job with this uid can't run, or "": its pod waits on a reason in STUCK_REASONS,
    or its controller can't create a pod at all (a FailedCreate event, such as a PodSecurity
    refusal, with no pod of this Job). Neither sets a Job condition, so wait_job would sit out
    its timeout (ergon issue 43). Filtered by uid, so a deleted Job of the same name doesn't
    count. A FailedCreate counts only while the Job has no pod: events last about an hour, and
    one early refusal (a quota briefly full) mustn't stay fatal once a pod is made."""
    pods = _json(k.run("-n", r.ns, "get", "pods", "-l", f"job-name={job}", "-o", "json").stdout)
    owned = [pod for pod in pods.get("items") or []
             if any(o.get("uid") == uid for o in pod.get("metadata", {}).get("ownerReferences") or [])]
    if not owned:
        events = _json(k.run("-n", r.ns, "get", "events", "-o", "json", "--field-selector",
                             f"involvedObject.uid={uid},reason=FailedCreate").stdout)
        for e in events.get("items") or []:
            return f"its pod can't be created: {e.get('message', '')}"
    for pod in owned:
        st = pod.get("status") or {}
        for c in (st.get("initContainerStatuses") or []) + (st.get("containerStatuses") or []):
            waiting = (c.get("state") or {}).get("waiting") or {}
            if waiting.get("reason") in STUCK_REASONS:
                return (f"container {c.get('name')} of pod {pod['metadata'].get('name')} is waiting: "
                        f"{waiting['reason']}: {waiting.get('message', '')}")
    return ""


def wait_job(k: Kubectl, r: Render, job: str) -> None:
    """Wait until the Job completes, and fail as soon as it fails (`kubectl wait` takes one
    condition, so a Failed Job waited out the whole timeout: ergon issue 165) or can't run
    (job_stuck, ergon issue 43)."""
    deadline = time.monotonic() + JOB_TIMEOUT_S
    uid = ""
    while True:
        g = k.run("-n", r.ns, "get", f"job/{job}", "-o",
                  "jsonpath={.status.conditions[?(@.status=='True')].type}")
        state = set(_text(g.stdout).split()) if g.returncode == 0 else set()
        if "Complete" in state:
            print(f"ergon: job {job} completed")
            return
        if "Failed" in state or time.monotonic() >= deadline:
            what = "failed" if "Failed" in state else f"didn't complete in {JOB_TIMEOUT_S}s"
            logs = _text(k.run("-n", r.ns, "logs", f"job/{job}", "--tail=15").stdout)
            raise ApplyError(f"job {job} {what}; its last lines:\n{logs}")
        if not uid:
            u = k.run("-n", r.ns, "get", f"job/{job}", "-o", "jsonpath={.metadata.uid}")
            uid = _text(u.stdout) if u.returncode == 0 else ""
        why = job_stuck(k, r, job, uid) if uid else ""
        if why:
            raise ApplyError(f"job {job} can't run: {why}")
        time.sleep(JOB_POLL_S)


def _json(b: bytes) -> dict:
    try:
        return json.loads(_text(b) or "{}")
    except json.JSONDecodeError:
        return {}


def secret_values(s: Set, r: Render) -> dict[str, tuple[str, bytes | None]]:
    """Secret name -> (key, value or None when its source isn't on this host)."""
    state = StateDir(s.name)
    out: dict[str, tuple[str, bytes | None]] = {}
    ssh_keys = {ssh_secret(s, a): a.ssh_key for a in r.chosen if a.ssh_key and not a.fate}
    meter_keys = {meter_secret(s, a) for a in r.metered_seats()}
    for name in secret_names(s, r.chosen):
        if name == f"{s.name}-cabal":
            out[name] = ("master-key", None)  # made once in apply_secrets
        elif name == serve_session_secret(s):
            out[name] = ("key", None)  # made once in apply_secrets
        elif name == serve_oidc_secret(s):
            v = state.read_secret(s.serve.oidc_secret or "")
            out[name] = ("client-secret", v.strip().encode() if v and v.strip() else None)
        elif name in meter_keys:
            out[name] = ("key", None)  # made once in apply_secrets
        elif name == f"{s.name}-github":
            v = state.read_secret(_github_file(s))
            out[name] = ("token", v.strip().encode() if v else None)
        elif name == serve_secret(s):
            v = state.read_secret(s.serve.token_secret or "")
            out[name] = ("token", v.strip().encode() if v and v.strip() else None)
        elif name in ssh_keys:
            # A private key keeps its trailing newline: ssh refuses one without it.
            v = state.read_secret(ssh_keys[name])
            out[name] = ("key", (v.strip() + "\n").encode() if v and v.strip() else None)
        else:
            src = s.models[name.removeprefix(f"{s.name}-model-")]
            v = src.key_file.read_text().strip() if src.key_file and src.key_file.is_file() else None
            out[name] = ("key", v.encode() if v else None)
    return out


def put_secret(k: Kubectl, ns: str, name: str, key: str, value: bytes) -> None:
    """Create or update a Secret from stdin: the manifest is built here and goes to kubectl's
    stdin, so the value is never in argv or ergon's output."""
    doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns},
           "type": "Opaque", "data": {key: base64.b64encode(value).decode()}}
    k.run("apply", "-f", "-", stdin=json.dumps(doc).encode(), check=True)


@dataclasses.dataclass
class Restarts:
    """The running Deployments an apply must restart even if their files don't change, each with
    why. Found before anything is written, so guard_busy counts them as a change."""
    reasons: dict[str, list[str]] = dataclasses.field(default_factory=dict)

    def add(self, deploy: str, why: str) -> None:
        self.reasons.setdefault(deploy, []).append(why)

    def __bool__(self) -> bool:
        return bool(self.reasons)

    def describe(self) -> list[str]:
        return [f"deploy/{d} restarts: {'; '.join(why)}" for d, why in self.reasons.items()]


#: Each Secret's generation: a counter raised whenever its value changes (never the value, a hash
#: of it, or a time). A ConfigMap, not an annotation on the Secret, because with sero External
#: Secrets owns the Secret's metadata.
GENS_SUFFIX = "-secret-generations"
#: In that ConfigMap, "<secret>.awaiting" = "<resourceVersion>:<generation>": the setup helper
#: raised the Secret's generation and stored its new value through sero, and External Secrets
#: hadn't changed the Secret yet (it still had that resourceVersion). Until it changes, readers
#: are stamped with the generation of the value it still holds, so none restarts on the old value.
AWAITING = ".awaiting"
#: On a reader's pod template: "<secret>=<generation>,..." for the Secrets it reads at start. A
#: pod whose annotation lags the ConfigMap started on an older value: applying the template rolls it.
GENS_ANNOTATION = "ergon.tenishai/secret-generations"


def gens_configmap(s: Set) -> str:
    return f"{s.name}{GENS_SUFFIX}"


def check_meter_keys(k: Kubectl, s: Set, r: Render) -> None:
    """Refuse (78) a meter key a seat can't use, before anything is written, so a bad key stops
    the whole apply rather than half of it."""
    for a in r.metered_seats():
        name = meter_secret(s, a)
        if exists(k, r.ns, f"secret/{name}") and not meter_key_ok(k, r.ns, name, "key"):
            raise ApplyError(f"secret {name} holds no meter key of 16 to 256 letters, digits, '-' and '_' "
                             "(a seat writes it into a URL and its pi models.json); delete it and apply "
                             "again: ergon makes a new one and restarts cabal and the seat, which read "
                             "the key only when they start. Nothing was changed.", 78)


def secret_readers(files: dict[str, list[dict]]) -> dict[str, list[str]]:
    """Secret name -> the Deployments that read it only when they start: through env
    (secretKeyRef, envFrom) or a subPath mount, which the kubelet doesn't refresh (a wright's push
    key, which it copies at start). A plain Secret volume (Prudence's token, which she reads on
    each use) is refreshed in place, so it's no reader."""
    out: dict[str, list[str]] = {}
    for docs in files.values():
        for d in docs:
            if d.get("kind") != "Deployment":
                continue
            spec = d["spec"]["template"]["spec"]
            names: set[str] = set()
            vols = {v["name"]: v["secret"]["secretName"] for v in spec.get("volumes", []) if "secret" in v}
            for c in spec.get("containers", []) + spec.get("initContainers", []):
                for e in c.get("env", []):
                    ref = (e.get("valueFrom") or {}).get("secretKeyRef")
                    if ref:
                        names.add(ref["name"])
                for e in c.get("envFrom", []):
                    if "secretRef" in e:
                        names.add(e["secretRef"]["name"])
                for m in c.get("volumeMounts", []):
                    if m.get("subPath") and m["name"] in vols:
                        names.add(vols[m["name"]])
            for n in names:
                out.setdefault(n, []).append(d["metadata"]["name"])
    return {n: sorted(set(ds)) for n, ds in out.items()}


@dataclasses.dataclass
class Gens:
    """The generations ConfigMap as read: each Secret's generation, the values still awaited
    (Secret -> (its resourceVersion when the helper stored the new value, the generation of the
    value it held then)), and the ConfigMap's own resourceVersion ("" when it doesn't exist)."""
    gens: dict[str, int]
    awaiting: dict[str, tuple[str, int]]
    version: str = ""


def read_gens_cm(k: Kubectl, ns: str, name: str) -> Gens:
    r = k.run("-n", ns, "get", f"configmap/{name}", "--ignore-not-found", "-o", "json")
    if r.returncode != 0:
        raise ApplyError(f"can't read configmap {name} in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    doc = _json(r.stdout)
    out = Gens({}, {}, str((doc.get("metadata") or {}).get("resourceVersion") or ""))
    try:
        for k_, v in (doc.get("data") or {}).items():
            if k_.endswith(AWAITING):
                rv, _, g = v.rpartition(":")
                out.awaiting[k_.removesuffix(AWAITING)] = (rv, int(g))
            else:
                out.gens[k_] = int(v)
    except ValueError:
        raise ApplyError(f"configmap {name} in {ns} holds something other than generation numbers; "
                         "delete it and apply again", 78) from None
    return out


def read_gens(k: Kubectl, ns: str, name: str) -> dict[str, int]:
    return read_gens_cm(k, ns, name).gens


def gens_doc(ns: str, name: str, g: Gens) -> dict:
    data = {k_: str(v) for k_, v in g.gens.items()}
    data.update({f"{k_}{AWAITING}": f"{rv}:{base}" for k_, (rv, base) in g.awaiting.items()})
    meta: dict[str, Any] = {"name": name, "namespace": ns}
    if g.version:
        meta["resourceVersion"] = g.version  # replace refuses it if another run wrote in between
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta, "data": dict(sorted(data.items()))}


GENS_TRIES = 5


def bump_gens(k: Kubectl, ns: str, name: str, secrets_: list[str],
              awaiting: dict[str, str] | None = None) -> dict[str, int]:
    """Raise each named Secret's generation in the cluster, before its new value is written: a
    run that stops in between leaves a restart owed, never a lost one. Returns the generations as
    written, which may include another run's raises.

    The write names the resourceVersion it read, so two runs at once can't lose a raise: the
    second is refused and reads again. `awaiting` (Secret -> its resourceVersion now) is the
    helper's, for a value it stores through sero: until External Secrets changes the Secret,
    its readers keep the generation of the value it still holds. A raise without it means the
    value is written directly, so any older wait for that Secret is dropped."""
    for _ in range(GENS_TRIES):
        g = read_gens_cm(k, ns, name)
        for n in secrets_:
            before = g.gens.get(n, 0)
            g.gens[n] = before + 1
            if awaiting and n in awaiting:
                old = g.awaiting.get(n)
                # Still waiting on the same Secret: the value it holds is still the older one.
                g.awaiting[n] = (awaiting[n], old[1] if old and old[0] == awaiting[n] else before)
            else:
                g.awaiting.pop(n, None)
        doc = json.dumps(gens_doc(ns, name, g)).encode()
        r = k.run("replace" if g.version else "create", "-f", "-", stdin=doc)
        if r.returncode == 0:
            return g.gens
        err = _text(r.stderr)
        if not any(w in err for w in ("Conflict", "has been modified", "AlreadyExists", "already exists")):
            raise ApplyError(f"can't write configmap {name} in {ns}: {err[-300:]}", EX_TEMPFAIL)
        log.debug("configmap %s changed under this run; reading it again", name)
    raise ApplyError(f"configmap {name} in {ns} kept changing under this run ({GENS_TRIES} tries); "
                     "is another apply running? Apply again once it's done.", EX_TEMPFAIL)


def drop_awaited(k: Kubectl, ns: str, name: str, secrets_: list[str]) -> None:
    """Forget the wait for each named Secret, once its readers were stamped with its value's
    generation: what it waited for has arrived. Guarded like bump_gens."""
    for _ in range(GENS_TRIES):
        g = read_gens_cm(k, ns, name)
        if not any(n in g.awaiting for n in secrets_):
            return
        for n in secrets_:
            g.awaiting.pop(n, None)
        r = k.run("replace", "-f", "-", stdin=json.dumps(gens_doc(ns, name, g)).encode())
        if r.returncode == 0:
            return
        err = _text(r.stderr)
        if not any(w in err for w in ("Conflict", "has been modified")):
            raise ApplyError(f"can't write configmap {name} in {ns}: {err[-300:]}", EX_TEMPFAIL)
    raise ApplyError(f"configmap {name} in {ns} kept changing under this run ({GENS_TRIES} tries); "
                     "is another apply running? Apply again once it's done.", EX_TEMPFAIL)


def secret_version(k: Kubectl, ns: str, name: str) -> str:
    """A Secret's resourceVersion, "" when it doesn't exist: it changes whenever the Secret does."""
    r = k.run("-n", ns, "get", f"secret/{name}", "--ignore-not-found", "-o", "jsonpath={.metadata.resourceVersion}")
    if r.returncode != 0:
        raise ApplyError(f"can't read secret {name} in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    return _text(r.stdout).strip()


def still_awaited(k: Kubectl, ns: str, g: Gens) -> dict[str, int]:
    """Secret -> the generation of the value it still holds, for each awaited Secret External
    Secrets hasn't changed yet."""
    return {n: base for n, (rv, base) in g.awaiting.items() if secret_version(k, ns, n) == rv}


def same_value(current: bytes | None, value: bytes) -> bool:
    """Whether the cluster's value is the source's, ignoring surrounding whitespace (a file's
    trailing newline). Compared in memory only."""
    return (current or b"").strip() == value.strip()


def secret_value(k: Kubectl, ns: str, name: str, key: str) -> bytes | None:
    """The value under `key` in a Secret, or None when it or the key is missing. Compared in
    memory only; never printed or logged."""
    r = k.run("-n", ns, "get", f"secret/{name}", "--ignore-not-found", "-o",
              f'go-template={{{{if .data}}}}{{{{index .data "{key}"}}}}{{{{end}}}}')
    if r.returncode != 0:
        raise ApplyError(f"can't read secret {name} in {ns}: {_text(r.stderr)[-300:]}", EX_TEMPFAIL)
    b = _text(r.stdout).strip()
    if not b or b == "<no value>":
        return None
    return base64.b64decode(b)


def stamp(files: dict[str, list[dict]], readers: dict[str, list[str]], gens: dict[str, int]) -> dict[str, list[dict]]:
    """The files with each reader's pod template carrying the generations of the Secrets it reads.
    A Secret at generation 0 (never replaced) adds nothing, so a set none of whose values ever
    changed renders as before."""
    want: dict[str, list[str]] = {}
    for sec, ds in readers.items():
        if gens.get(sec):
            for d in ds:
                want.setdefault(d, []).append(f"{sec}={gens[sec]}")
    out: dict[str, list[dict]] = {}
    for name, docs in files.items():
        new = []
        for d in docs:
            if d.get("kind") == "Deployment" and d["metadata"]["name"] in want:
                d = copy.deepcopy(d)
                meta = d["spec"]["template"].setdefault("metadata", {})
                meta.setdefault("annotations", {})[GENS_ANNOTATION] = ",".join(sorted(want[d["metadata"]["name"]]))
            new.append(d)
        out[name] = new
    return out


def _live_gens(k: Kubectl, r: Render, d: str) -> dict[str, int]:
    got = _text(k.run("-n", r.ns, "get", f"deploy/{d}", "-o",
                      'go-template={{with .spec.template.metadata.annotations}}'
                      f'{{{{index . "{GENS_ANNOTATION}"}}}}{{{{end}}}}').stdout).strip()
    out = {}
    for part in got.split(","):
        n, _, g = part.partition("=")
        if g.isdigit():
            out[n] = int(g)
    return out


def effective(gens: dict[str, int], held: dict[str, int]) -> dict[str, int]:
    """The generations to stamp: an awaited Secret's readers get the generation of the value it
    still holds."""
    return {**gens, **held}


def restarts_owed(k: Kubectl, s: Set, r: Render, files: dict[str, list[dict]]
                  ) -> tuple[Restarts, dict[str, int], list[str], dict[str, int]]:
    """What must restart to read a Secret's new value, with why; the generations to stamp; the
    Secrets whose generation this apply raises; and the awaited Secrets External Secrets hasn't
    changed yet, each with the generation of the value it still holds. Reads only.

    For a Secret a running Deployment reads, the generation goes up when apply is about to make a
    meter key, or to write a value from its source that differs from the cluster's (compared in
    memory). A running reader whose pod template lags owes a restart from an earlier run that was
    refused or stopped, whatever the values compare to now. A seat runs without cabal too."""
    owed = Restarts()
    readers = secret_readers(files)
    g = read_gens_cm(k, r.ns, gens_configmap(s))
    held = still_awaited(k, r.ns, g)
    running = {d for ds in readers.values() for d in ds if exists(k, r.ns, f"deploy/{d}")}
    raise_: dict[str, str] = {}
    meter = {meter_secret(s, a) for a in r.metered_seats()}
    for name, (key, value) in secret_values(s, r).items():
        if not running & set(readers.get(name, [])) or name in held:
            continue
        if name in meter:
            if not exists(k, r.ns, f"secret/{name}"):
                raise_[name] = f"ergon makes meter key {name}"
        elif value is not None and not same_value(secret_value(k, r.ns, name, key), value):
            raise_[name] = f"secret {name} gets a new value from its source"
    new = dict(g.gens)
    for name in raise_:
        new[name] = new.get(name, 0) + 1
    new = effective(new, held)
    for name, ds in readers.items():
        for d in ds:
            if d not in running:
                continue
            if name in raise_:
                owed.add(d, f"{raise_[name]}, which it reads only when it starts")
            elif new.get(name, 0) > _live_gens(k, r, d).get(name, 0):
                owed.add(d, f"secret {name} changed in an earlier run that didn't restart it")
    return owed, new, sorted(raise_), held


def apply_secrets(k: Kubectl, s: Set, r: Render) -> None:
    """Create the set's Secrets from their sources, or keep them. Which pods must restart to read
    a new value was found by restarts_owed, before the busy check."""
    meter_keys = {meter_secret(s, a) for a in r.metered_seats()}
    for name, (key, value) in secret_values(s, r).items():
        found = exists(k, r.ns, f"secret/{name}")
        if name in meter_keys:
            if found:  # checked by check_meter_keys before anything was written
                print(f"ergon: secret {name}: kept (a meter key is never replaced)")
            else:
                # Letters, digits, '-' and '_': a seat writes it into a URL and its pi models.json.
                put_secret(k, r.ns, name, key, secrets.token_urlsafe(32).encode())
                print(f"ergon: secret {name}: made a new meter key")
        elif name in (f"{s.name}-cabal", serve_session_secret(s)):
            cabal_key = name == f"{s.name}-cabal"
            what = "cabal's master key" if cabal_key else "the Work page's session key"
            if found and not cabal_key and not secret_has(k, r.ns, name, key):
                raise ApplyError(f"secret {name} exists but holds no {key!r}; delete it and apply again, "
                                 "and ergon makes a new one", 78)
            if found:
                print(f"ergon: secret {name}: kept ({what} is never replaced)")
            else:
                put_secret(k, r.ns, name, key, base64.urlsafe_b64encode(os.urandom(32)))
                print(f"ergon: secret {name}: made a new {'master' if cabal_key else 'session'} key")
        elif value is not None and found and same_value(secret_value(k, r.ns, name, key), value):
            print(f"ergon: secret {name}: unchanged")  # compared in memory; nothing written
        elif value is not None:
            put_secret(k, r.ns, name, key, value)
            print(f"ergon: secret {name}: set from its source")
        elif found:
            print(f"ergon: secret {name}: its source isn't on this host; kept the one in the cluster")
        else:
            raise ApplyError(f"secret {name} doesn't exist and its source isn't on this host "
                             f"({_source(s, name)}); make it, or put the source in place", 78)


def _github_file(s: Set) -> str:
    """The secrets-dir file the GitHub token comes from: [cabal] github_token_secret, else
    Prudence's posting token, which `ergon up` reads for [fates] post."""
    return s.github_token_secret or "prudence-gh-token"


def _source(s: Set, name: str) -> str:
    if name == f"{s.name}-github":
        return f"{StateDir(s.name).secrets / _github_file(s)}"
    if name == serve_secret(s):
        return f"{StateDir(s.name).secrets / (s.serve.token_secret or '')} ([serve] token_secret)"
    if name == serve_oidc_secret(s):
        return f"{StateDir(s.name).secrets / (s.serve.oidc_secret or '')} ([serve] oidc_secret)"
    for a in s.agents:
        if a.ssh_key and name == ssh_secret(s, a):
            return f"{StateDir(s.name).secrets / a.ssh_key} ([[agent]] {a.name} ssh_key)"
    src = s.models[name.removeprefix(f"{s.name}-model-")]
    return f"[models.{src.name}] key_file = {src.key_file}"


def apply(s: Set, profile: str, out: Path, *, drain: bool = False, force: bool = False,
          timeout: float = 1800, wait: bool = True, kubectl: Kubectl | None = None,
          namespaced_only: bool = False) -> int:
    """With `namespaced_only`, the Namespaces and the runner pods' admission policy are left out:
    an administrator made them first, from `ergon render --cluster-scoped`, and whoever applies
    holds rights in the set's namespaces only (bento's setup helper)."""
    k = kubectl or Kubectl()
    s = with_api_server(s, profile, k)
    r = Render(s, profile)
    files = check_dir(s, profile, out, r)  # the directory as rendered; the stamps below aren't on disk
    if namespaced_only:
        files = split(files, namespaced=True)
    check_meter_keys(k, s, r)
    running_set = exists(k, r.ns, "deploy/cabal")
    owed, gens, raised, held = restarts_owed(k, s, r, files)
    # Awaited values that have arrived: once their readers are stamped below, the wait is done.
    arrived = sorted(set(read_gens_cm(k, r.ns, gens_configmap(s)).awaiting) - set(held))
    for name in held:
        print(f"ergon: secret {name}: its new value hasn't reached the cluster yet (External Secrets "
              "hasn't changed it), so nothing restarts for it now; apply again once it has")
    # Each reader's pod template carries the generations of the Secrets it reads, so a value that
    # changed, now or in a run that stopped before its restart, shows in the diff and rolls the
    # pod once when its file goes in.
    readers, rendered = secret_readers(files), files
    files = stamp(rendered, readers, gens)

    def body(name: str) -> bytes:
        return dump(s.path, files[name], profile).encode()
    names = sorted(files)
    for line in owed.describe():
        print(f"ergon: {line}")
    if not running_set:
        print(f"ergon: {s.name} isn't running in the cluster yet")
        jobs = _job_files(files)
        drained = False
    else:
        revive_login(k, r)
        changed, jobs = plan(k, r, body, files, force=force)
        drained = guard_busy(k, r, changed or bool(owed), jobs, drain=drain, force=force, timeout=timeout,
                             why=owed.describe())
    job_names = [files[n][0]["metadata"]["name"] for n in jobs]
    try:
        # The first file before Secrets, Secrets before anything that mounts them. It holds the
        # Namespaces and the volume; with namespaced_only the Namespaces already exist and it's the
        # volume alone.
        k.run("apply", "-f", "-", stdin=body(names[0]), check=True)
        if raised:  # raised before the values are written, so a stop in between leaves a restart owed
            # Stamped from what was written: another run may have raised a Secret meanwhile.
            files = stamp(rendered, readers, effective(bump_gens(k, r.ns, gens_configmap(s), raised), held))
        apply_secrets(k, s, r)
        for job in job_names:
            k.run("-n", r.ns, "delete", f"job/{job}", "--ignore-not-found", "--wait=true", check=True)
        for name in names:
            if name in _job_files(files) and name not in jobs:
                print(f"ergon: kept {name} (unchanged and completed)")
                continue
            k.run("apply", "-f", "-", stdin=body(name), check=True)
            print(f"ergon: applied {name}")
            for d in owed.reasons:
                if _deploys(files[name], d):
                    print(f"ergon: deploy/{d} rolls, so it reads the new value")
            if drained and _deploys(files[name], "cabal"):
                redrain(k, r, timeout)
            if r.job in job_names and files[name][0]["metadata"]["name"] == r.job:
                # The Fate seats read what this Job writes, only at start, so they go in after
                # it completes: a seat rolled before then would start on the old Fates (ergon
                # issue 177), with --no-wait too (issue 113). Still inside the drain, so no review
                # starts on a half-rolled set.
                wait_job(k, r, r.job)
        if arrived:
            drop_awaited(k, r.ns, gens_configmap(s), arrived)
        if wait and not drained:
            for d in owed.reasons:
                k.run("-n", r.ns, "rollout", "status", f"deploy/{d}", f"--timeout={CABAL_ROLLOUT_S}s")
        if drained and wait:
            # The drain ends once the seats are back, not as soon as their files are in.
            for a in r.chosen:
                if any(_deploys(files[n], a.name) for n in names):
                    k.run("-n", r.ns, "rollout", "status", f"deploy/{a.name}", f"--timeout={CABAL_ROLLOUT_S}s")
    finally:
        if drained:
            undrain(k, r)
    if not wait:
        return 0
    for job in job_names:
        if job != r.job:
            wait_job(k, r, job)
    check_claude_login(k, r)
    return 0


def check_claude_login(k: Kubectl, r: Render) -> None:
    """Say how to sign each Claude Code seat in when its login is missing. Each seat has its own
    config dir in its home (k8s.claude_dir), so each needs its own one-time sign-in (ergon
    issue 179)."""
    for name in (a.name for a in r.chosen if a.engine == "claude-code"):
        seat = f"deploy/{name}"
        if k.run("-n", r.ns, "rollout", "status", seat, "--timeout=300s").returncode != 0:
            print(f"ergon: {seat} isn't ready, so its Claude login wasn't checked")
        elif k.run("-n", r.ns, "exec", seat, "--", "claude", "auth", "status").returncode == 0:
            print(f"ergon: {name} is signed in to Claude")
        else:
            print(f"ergon: {name} isn't signed in to Claude. Sign it in once, in a terminal: "
                  f"kubectl -n {r.ns} exec -it {seat} -- claude auth login")
