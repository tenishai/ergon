#!/usr/bin/env python3
"""Prudence's runner-pod client: the PRUDENCE_RUNNER prefix when `[fates] runner = "pod"`.

`ergon render` puts this file, `pod.json` and `client.json` in a ConfigMap mounted in
Prudence's pod at /etc/ergon/runner (fates.RUNNER_POD_CLIENT). Her review tool server calls

  runner-pod init --reap --setup ... < checkout.tar   once per review
  runner-pod run --timeout S --cwd REL -- ARGV        per command

`init` deletes the previous runner pod and creates a fresh one from pod.json: no Secrets,
no service-account token, no network (a deny-all NetworkPolicy), its own uid, and gVisor's
kernel (RuntimeClass gvisor). Before any of the review's code goes in, it checks the pod reports
a gVisor kernel, and refuses the review if not. Then it execs runner-exec in it with the tar on
stdin. Every other subcommand is exec'd in the current pod.
An admission policy holds every pod in the runner namespace to pod.json's security settings,
including an activeDeadlineSeconds of at most 2 hours, so a pod no later review replaces ends.

It runs as a script with only the standard library, because review_mcp starts it with PATH
alone in the environment; kubectl finds the in-cluster API from the two variables set below.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
RUNNER_EXEC = "/opt/ergon-fates/runner-exec"
GVISOR_KERNEL_SUFFIX = "-gvisor"  # what `uname -r` ends with under gVisor, e.g. 4.19.0-gvisor
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin",
       "KUBERNETES_SERVICE_HOST": "kubernetes.default.svc", "KUBERNETES_SERVICE_PORT": "443"}


def log(msg: str) -> None:
    print(f"runner-pod: {msg}", file=sys.stderr, flush=True)


def main(argv: list[str]) -> int:
    with open(os.path.join(HERE, "client.json")) as f:
        conf = json.load(f)
    pod_json = os.path.join(HERE, "pod.json")
    with open(pod_json) as f:
        pod = json.load(f)["metadata"]["name"]
    ns, kubectl = conf["namespace"], conf["kubectl"]

    def kc(*args: str, **kw) -> subprocess.CompletedProcess:
        return subprocess.run([kubectl, "-n", ns, *args], env=ENV, **kw)

    def quiet(*args: str) -> str:
        done = kc(*args, capture_output=True, text=True, stdin=subprocess.DEVNULL)  # the tar is for runner-exec
        if done.returncode != 0:
            err = (done.stderr or done.stdout).strip()
            log(f"kubectl {args[0]} failed: {err[-400:]}")
            if "RuntimeClass" in err:
                log("the cluster has no RuntimeClass gvisor, and runner pods only run on gVisor "
                    "(bento has it from tenishai/bento PR 29; an older bento image lacks it)")
            sys.exit(done.returncode or 1)
        return done.stdout

    if not argv:
        log("usage: runner-pod init|run|probe ...")
        return 2
    if argv[0] == "init":
        quiet("delete", "pod", pod, "--ignore-not-found", "--now", "--wait=true")
        quiet("create", "-f", pod_json)
        quiet("wait", "--for=condition=Ready", f"pod/{pod}", "--timeout=180s")
        # The admission policy checks the spec asks for gVisor; this checks gVisor is what ran.
        kernel = quiet("exec", pod, "--", "uname", "-r").strip()
        if not kernel.endswith(GVISOR_KERNEL_SUFFIX):
            kc("delete", "pod", pod, "--ignore-not-found", "--now", capture_output=True, stdin=subprocess.DEVNULL)
            log(f"refusing the review: the runner pod's kernel is {kernel!r}, not gVisor's")
            return 1
        log(f"fresh pod {ns}/{pod} (kernel {kernel})")
        return kc("exec", "-i", pod, "--", RUNNER_EXEC, *argv).returncode
    return kc("exec", pod, "--", RUNNER_EXEC, *argv, stdin=subprocess.DEVNULL).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
