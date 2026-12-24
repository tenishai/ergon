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
   (exit 78). cabal and the seat read that key only when they start, so when a key is missing
   on a set that already runs, cabal and that seat are restarted once each, after their files
   go in; step 2 counts that as a change, so running tasks are never cut off unasked.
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
from pathlib import Path

from .config import Set
from .k8s import (Render, dump, meter_secret, secret_names, seats, serve_oidc_secret, serve_secret,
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
                         "set [deploy] api_server to the one Prudence's runner pods should use", 78)
    return f"{addrs.pop()}:{ports.pop()}"


def with_api_server(s: Set, profile: str, k: Kubectl) -> Set:
    """The set, with [deploy] api_server read from the cluster when a Prudence runner pod or
    `ergon serve` ([serve]) needs it and the set file leaves it out. An address in the set file always wins."""
    d = s.deploy
    needs = s.serve.declared or (s.fates and s.fates.runner_pod
                                 and any(a.fate == "prudence" for a in seats(s, profile)))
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
    home = str(r.state.cabal_home)
    return k.run("-n", r.ns, "exec", "deploy/cabal", "--", "env", f"CABAL_HOME={home}",
                 f"CABAL_URL=http://127.0.0.1:{r.s.cabal_port}", "cbl", *args)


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
            body = _json(w.stdout)
            raise ApplyError(f"{len(body.get('tasks', []))} task(s) still running after {timeout:g}s, or the drain "
                             f"failed ({_text(w.stderr)[-200:]}); not applying. Wait longer, or apply with --force.",
                             EX_TEMPFAIL)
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


def put_secret(k: Kubectl, ns: str, name: str, key: str, value: bytes, annotations: dict | None = None) -> None:
    """Create or update a Secret from stdin: the manifest is built here and goes to kubectl's
    stdin, so the value is never in argv or ergon's output."""
    meta = {"name": name, "namespace": ns, **({"annotations": annotations} if annotations else {})}
    doc = {"apiVersion": "v1", "kind": "Secret", "metadata": meta,
           "type": "Opaque", "data": {key: base64.b64encode(value).decode()}}
    k.run("apply", "-f", "-", stdin=json.dumps(doc).encode(), check=True)


#: On a meter Secret whose readers (cabal and its seat) were running when apply made it and haven't
#: all restarted since: the debt outlives a run that dies or is stopped before the restart.
UNREAD = "ergon.tenishai/unread"


@dataclasses.dataclass
class Restarts:
    """The running Deployments an apply must restart even if their files don't change, each with
    why, and for each meter key the readers that must roll before its debt is paid. Found before
    anything is written, so guard_busy counts them as a change."""
    reasons: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    keys: dict[str, list[str]] = dataclasses.field(default_factory=dict)  # meter Secret -> its readers

    def add(self, deploy: str, why: str) -> None:
        self.reasons.setdefault(deploy, []).append(why)

    def __bool__(self) -> bool:
        return bool(self.reasons)

    def describe(self) -> list[str]:
        return [f"deploy/{d} restarts: {'; '.join(why)}" for d, why in self.reasons.items()]


def meter_keys(k: Kubectl, s: Set, r: Render) -> dict[str, str]:
    """Each metered seat's meter Secret and its state: "missing", "unread" (made while its readers
    ran, and they haven't all restarted since) or "ok". Every existing key is checked here, before
    anything is written, so a bad one refuses (78) the whole apply rather than half of it."""
    out = {}
    for a in r.metered_seats():
        name = meter_secret(s, a)
        if not exists(k, r.ns, f"secret/{name}"):
            out[name] = "missing"
            continue
        if not meter_key_ok(k, r.ns, name, "key"):
            raise ApplyError(f"secret {name} holds no meter key of 16 to 256 letters, digits, '-' and '_' "
                             "(a seat writes it into a URL and its pi models.json); delete it and apply "
                             "again: ergon makes a new one and restarts cabal and the seat, which read "
                             "the key only when they start. Nothing was changed.", 78)
        mark = k.run("-n", r.ns, "get", f"secret/{name}", "-o", "jsonpath={.metadata.annotations." +
                     UNREAD.replace(".", "\\.") + "}")
        out[name] = "unread" if _text(mark.stdout) == "true" else "ok"
    return out


def restarts_owed(k: Kubectl, s: Set, r: Render, keys: dict[str, str]) -> Restarts:
    """What must restart to read what this apply writes. A pod that already runs keeps the meter
    key it started with, so a key apply is about to make, or made on an earlier run that stopped
    before the restart, reaches cabal and its seat only once both restart. Reads only."""
    owed = Restarts()
    for a in r.metered_seats():
        name = meter_secret(s, a)
        if keys[name] == "ok":
            continue
        why = (f"ergon makes meter key {name}" if keys[name] == "missing"
               else f"meter key {name} was made on an earlier apply that stopped before this restart")
        readers = [d for d in ("cabal", a.name) if exists(k, r.ns, f"deploy/{d}")]
        for d in readers:
            owed.add(d, f"{why}, and it reads the key only when it starts")
        owed.keys[name] = readers
    return owed


def _template(k: Kubectl, r: Render, d: str) -> str:
    """The pod template of deploy/<d> as the cluster has it: a change to it rolls the pods."""
    return _text(k.run("-n", r.ns, "get", f"deploy/{d}", "-o", "jsonpath={.spec.template}").stdout)


def apply_secrets(k: Kubectl, s: Set, r: Render, owed: Restarts | None = None) -> None:
    """Create the set's Secrets from their sources. A meter key is made once; restarts_owed
    found, before the busy check, which pods must restart to read one, and a key made while
    they run carries UNREAD until they have."""
    meter = {meter_secret(s, a) for a in r.metered_seats()}
    for name, (key, value) in secret_values(s, r).items():
        found = exists(k, r.ns, f"secret/{name}")
        if name in meter:
            if found:  # checked by meter_keys before anything was written
                print(f"ergon: secret {name}: kept (a meter key is never replaced)")
            else:
                # Letters, digits, '-' and '_': a seat writes it into a URL and its pi models.json.
                mark = {UNREAD: "true"} if owed and owed.keys.get(name) else None
                put_secret(k, r.ns, name, key, secrets.token_urlsafe(32).encode(), mark)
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
    files = check_dir(s, profile, out, r)
    if namespaced_only:
        files = split(files, namespaced=True)

        def body(name: str) -> bytes:
            return dump(s.path, files[name], profile).encode()
    else:
        def body(name: str) -> bytes:
            return (out / name).read_bytes()
    names = sorted(files)
    keys = meter_keys(k, s, r)
    if not exists(k, r.ns, "deploy/cabal"):
        print(f"ergon: {s.name} isn't running in the cluster yet")
        jobs = _job_files(files)
        drained = False
        owed = restarts_owed(k, s, r, keys)  # a seat can run without cabal; then it restarts too
    else:
        changed, jobs = plan(k, r, body, files, force=force)
        owed = restarts_owed(k, s, r, keys)
        for line in owed.describe():
            print(f"ergon: {line}")
        drained = guard_busy(k, r, changed or bool(owed), jobs, drain=drain, force=force, timeout=timeout,
                             why=owed.describe())
    job_names = [files[n][0]["metadata"]["name"] for n in jobs]
    try:
        # The first file before Secrets, Secrets before anything that mounts them. It holds the
        # Namespaces and the volume; with namespaced_only the Namespaces already exist and it's the
        # volume alone.
        k.run("apply", "-f", "-", stdin=body(names[0]), check=True)
        apply_secrets(k, s, r, owed)
        rolled: set[str] = set()
        for job in job_names:
            k.run("-n", r.ns, "delete", f"job/{job}", "--ignore-not-found", "--wait=true", check=True)
        for name in names:
            if name in _job_files(files) and name not in jobs:
                print(f"ergon: kept {name} (unchanged and completed)")
                continue
            mine = [d for d in owed.reasons if _deploys(files[name], d)]
            before = {d: _template(k, r, d) for d in mine}
            k.run("apply", "-f", "-", stdin=body(name), check=True)
            print(f"ergon: applied {name}")
            for d in mine:
                # Once each: a pod template the file just changed rolls by itself, after the key
                # was made. Restarted here, before cabal is drained again below.
                if _template(k, r, d) == before[d]:
                    k.run("-n", r.ns, "rollout", "restart", f"deploy/{d}", check=True)
                    print(f"ergon: restarted deploy/{d}, so it reads the new meter key")
                rolled.add(d)
            if drained and _deploys(files[name], "cabal"):
                redrain(k, r, timeout)
            if wait and r.job in job_names and files[name][0]["metadata"]["name"] == r.job:
                # The Fate seats read what this Job writes, only at start, so they go in after
                # it completes: a seat rolled before then would start on the old Fates (ergon
                # issue 177). Still inside the drain, so no review starts on a half-rolled set.
                wait_job(k, r, r.job)
        for name, readers in owed.keys.items():
            if readers and set(readers) <= rolled:  # each reader's template now starts it on this key
                k.run("-n", r.ns, "annotate", f"secret/{name}", f"{UNREAD}-", check=True)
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
        if r.job in job_names:
            print(f"ergon: --no-wait: the Fate seats may start before job/{r.job} rewrites their "
                  "config; restart them once it completes")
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
