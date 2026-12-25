"""bento's setup helper: install and change ergon by asking (`ergon setup serve`; see
docs/setup-helper.md).

Someone asks in Chat (or Claude Code) for ergon, or for a couple of developers. The model calls
`propose_plan`, which changes nothing in the cluster: it writes a plan (and a push key, when
developers are asked for) and returns a link to the plan's page.
Only a person, on that page, approves it, and enters the GitHub token there, never in chat. The
helper then carries the plan out with ergon's own render and apply, holding rights in ergon's two
namespaces only (`ergon apply --namespaced-only`; bento made the namespaces and the admission
policy from `ergon render --cluster-scoped`). Without ERGON_SETUP_API_SERVER it also reads the
API server's EndpointSlices in namespace default.

Five actions and no more: install ergon, remove it, add developers, remove developers, change
the repos. A new plan replaces the open one, so an old plan can't be approved by mistake, and a
plan expires after an hour.

What the helper keeps, in its state directory (ERGON_SETUP_STATE, on a volume):

- `setup.json`: what is installed (repos, developers, engine) and the plans, with who asked,
  who approved and each step's outcome. No secret value is ever in it: a command's raw output
  is scrubbed of token- and key-shaped text (`scrub`) before it's stored, logged or shown.
- the set file it renders from, `<set>.toml`, written fresh before each change;
- ergon's own state dir for the set (render's input), holding the developers' push key: its
  private half goes to a Secret through `ergon apply`, its public half is shown on the page.

The GitHub token goes straight from the page to the set's Secret (`<set>-github`, key `token`)
and is never written to disk here. bento may instead have External Secrets make that Secret
from sero; apply keeps a Secret that exists when the helper has no value for it. With a box
sign-in, the client secret read from ERGON_SETUP_OIDC_SECRET_FILE goes to `<set>-serve-oidc`
the same way, directly or through sero.
"""
from __future__ import annotations

import base64
import dataclasses
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from .k8s import SERVE, SET_LABEL, Render, cluster_scoped, secret_names, serve_secret
from .k8s_apply import (GENS_SUFFIX, ApplyError, bump_gens, exists, read_gens_cm, same_value, secret_value,
                        secret_version, still_awaited, wait_job)

log = logging.getLogger(__name__)

ACTIONS = ("install_ergon", "remove_ergon", "add_developers", "remove_developers", "change_repos",
           "update_ergon")
#: What a worker runs on. "box": the box's own model, through pi (developers) and litellm (the
#: Fates). "claude": Claude Code on the person's own login, signed in once per worker.
ENGINES = ("box", "claude")
PLAN_TTL_S = 3600
#: What status says for the running version when the cluster didn't give it.
UNREAD = "couldn't be read"
#: How long a plan that replaces the GitHub token lets running reviews finish before it restarts
#: what reads the token (`ergon apply --drain --timeout`).
DRAIN_S = 600
#: How long a plan waits for each of cabal and ergon serve to be ready, once applied.
READY_S = 600
#: The longest one command may take: `ergon apply` can wait for a drain, a cabal restart, a second
#: drain and the render Job in turn.
COMMAND_S = 3600
#: How long setup_status waits for the cluster to say which version runs.
STATUS_S = 10
#: External Secrets' refreshInterval for the ExternalSecrets sero makes (sero's default), and the
#: shorter one while a replaced value is on its way (sero's sync takes `refresh_interval`).
REFRESH, FAST_REFRESH = "1h", "1m"
DEFAULT_MAX_WORKERS = 4
DEFAULT_SET = "ergon"
STATE_FILE = "setup.json"
GITHUB_API = "https://api.github.com"
REVIEW_LABEL = "ready-for-review"
EX_BUSY = 75  # ergon apply: tasks are running and the change would restart something
DEPLOY_KEY = "deploy-key"  # the developers' push key, a file in the set's secrets dir
SERVE_TOKEN = "serve-token"  # [serve] token_secret; the Secret itself is bento's
SERVE_OIDC = "serve-oidc"  # [serve] oidc_secret; the helper stores the Secret from its own client secret
FATES = ("constance", "temperance", "prudence")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")  # used with fullmatch
_PLAN_ID = re.compile(r"p[a-z0-9]{8}")  # used with fullmatch

WAITING, REPLACED, EXPIRED, APPROVED, RUNNING, DONE, FAILED = (
    "waiting for approval", "replaced by a newer plan", "expired", "approved", "running", "done", "failed")
OPEN = (WAITING,)


class SetupError(Exception):
    """A refusal to say to the person (or the model) as it is. `detail` is raw command output: it goes
    to the page and the log only, never to the model."""

    def __init__(self, message: str, detail: str = "", code: int | None = None) -> None:
        super().__init__(message)
        self.detail = detail
        self.code = code
        self.output = ""  # a failed command's whole output, to tell its causes apart; never shown


@dataclasses.dataclass(frozen=True)
class Settings:
    """What bento tells the helper about the box, from the environment."""
    state: Path
    public_url: str  # the setup page as a browser reaches it, ending in /work/setup
    set_name: str = DEFAULT_SET
    image: str = ""  # ergon's image, with a tag
    wright_image: str = ""  # default: image + "-dev"
    api_server: str = ""  # "<ip>:<port>"; without it each plan reads EndpointSlices in default
    max_workers: int = DEFAULT_MAX_WORKERS
    model_base: str = ""  # the box's own model, OpenAI-style, as pods reach it
    model_id: str = ""
    model_key_file: str = ""  # a file holding its key
    storage: str = "5Gi"
    # sero's service lane: secrets go page -> sero -> OpenBao -> External Secrets -> the Secret.
    # Empty sero_url: the helper writes the Secrets itself.
    sero_url: str = ""
    sero_token_file: str = ""  # an OIDC ID token, read fresh for each call (sero refuses old ones)
    sero_namespace: str = ""  # sero's namespace for the app's secrets
    sero_person: str = ""  # acting_email when the approver has no email (a box with no sign-in)
    # The box's sign-in, the same Dex client as the page's (ERGON_SETUP_OIDC_*): the set's ergon
    # serve gets it too, so Chat's tools and the Work page take a person's own token.
    oidc_issuer: str = ""
    oidc_internal_url: str = ""
    oidc_client_id: str = ""
    oidc_audiences: str = ""  # comma-separated
    oidc_secret_file: str = ""

    @property
    def runners(self) -> str:
        return f"{self.set_name}-runners"

    @property
    def work_url(self) -> str:
        """The Work page as a browser reaches it: the setup page's address without /setup."""
        return self.public_url.rstrip("/").removesuffix("/setup")

    @property
    def has_box_model(self) -> bool:
        return bool(self.model_base and self.model_id and self.model_key_file)


ENV = {"state": "ERGON_SETUP_STATE", "public_url": "ERGON_SETUP_PUBLIC_URL", "set_name": "ERGON_SETUP_SET",
       "image": "ERGON_SETUP_IMAGE", "wright_image": "ERGON_SETUP_WRIGHT_IMAGE",
       "api_server": "ERGON_SETUP_API_SERVER", "max_workers": "ERGON_SETUP_MAX_WORKERS",
       "model_base": "ERGON_SETUP_MODEL_BASE", "model_id": "ERGON_SETUP_MODEL_ID",
       "model_key_file": "ERGON_SETUP_MODEL_KEY_FILE", "storage": "ERGON_SETUP_STORAGE",
       "sero_url": "ERGON_SETUP_SERO_URL", "sero_token_file": "ERGON_SETUP_SERO_TOKEN_FILE",
       "sero_namespace": "ERGON_SETUP_SERO_NAMESPACE", "sero_person": "ERGON_SETUP_SERO_PERSON",
       "oidc_issuer": "ERGON_SETUP_OIDC_ISSUER", "oidc_internal_url": "ERGON_SETUP_OIDC_INTERNAL_URL",
       "oidc_client_id": "ERGON_SETUP_OIDC_CLIENT_ID", "oidc_audiences": "ERGON_SETUP_OIDC_AUDIENCES",
       "oidc_secret_file": "ERGON_SETUP_OIDC_SECRET_FILE"}


def settings_from(env: Mapping[str, str] | None = None) -> Settings:
    e = os.environ if env is None else env
    get = {k: (e.get(v) or "").strip() for k, v in ENV.items()}
    public = get["public_url"] or "http://127.0.0.1:8090/work/setup"
    if not public.rstrip("/").endswith("/work/setup"):
        raise ValueError(f"{ENV['public_url']} must end in /work/setup")
    name = get["set_name"] or DEFAULT_SET
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?", name):
        raise ValueError(f"{ENV['set_name']} must be lowercase letters, digits and '-'")
    if get["api_server"] and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}:\d{1,5}", get["api_server"]):
        raise ValueError(f"{ENV['api_server']} must be \"<ipv4>:<port>\"")
    try:
        most = int(get["max_workers"] or DEFAULT_MAX_WORKERS)
    except ValueError:
        raise ValueError(f"{ENV['max_workers']} must be a number") from None
    image = get["image"]
    if get["sero_url"] and not (get["sero_token_file"] and get["sero_namespace"]):
        raise ValueError(f"{ENV['sero_url']} is set, so {ENV['sero_token_file']} and {ENV['sero_namespace']} are needed too")
    if get["oidc_issuer"] and not get["oidc_secret_file"]:
        raise ValueError(f"{ENV['oidc_issuer']} is set, so {ENV['oidc_secret_file']} is needed too")
    return Settings(sero_url=get["sero_url"].rstrip("/"), sero_token_file=get["sero_token_file"],
                    sero_namespace=get["sero_namespace"], sero_person=get["sero_person"],
                    state=Path(get["state"] or "/data/setup"), public_url=public.rstrip("/"), set_name=name,
                    image=image, wright_image=get["wright_image"] or (f"{image}-dev" if image else ""),
                    api_server=get["api_server"], max_workers=max(0, most), model_base=get["model_base"],
                    model_id=get["model_id"], model_key_file=get["model_key_file"],
                    storage=get["storage"] or "5Gi", oidc_issuer=get["oidc_issuer"],
                    oidc_internal_url=get["oidc_internal_url"], oidc_client_id=get["oidc_client_id"] or "ergon",
                    oidc_audiences=get["oidc_audiences"], oidc_secret_file=get["oidc_secret_file"])


# -- the record ----------------------------------------------------------------------------

def _blank() -> dict[str, Any]:
    return {"installed": None, "plans": {}, "made": _no_made()}


_SECRETISH = re.compile(
    r"(gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|(?i:bearer)\s+\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$))", re.S)


def scrub(text: str, known: tuple[str, ...] = ()) -> str:
    """Raw command output with anything token- or key-shaped, and any value the helper is handling,
    replaced by "[hidden]". It goes on a page that, on a box with no sign-in, anyone on the machine
    can open."""
    for v in known:
        if v and len(v) >= 6:
            text = text.replace(v, "[hidden]")
    return _SECRETISH.sub("[hidden]", text)


def _no_made() -> dict[str, list]:
    """What the helper put in the cluster, by name, so removal deletes exactly that: objects from
    each render, Secrets ergon apply or the helper made directly, and Secrets synced through sero."""
    return {"objects": [], "secrets": [], "sero": [], "sero_paths": []}


def _made(data: dict[str, Any]) -> dict[str, list]:
    made = data.setdefault("made", _no_made())
    for k, v in _no_made().items():
        made.setdefault(k, v)
    return made


def _key(d: dict[str, Any]) -> tuple[str, str, str]:
    return (d["kind"], d["metadata"]["namespace"], d["metadata"]["name"])


class Store:
    """setup.json, read and written whole under one lock. Never holds a secret value (see scrub)."""

    def __init__(self, root: Path, clock: Callable[[], float] = time.time) -> None:
        self.root, self.clock = root, clock
        self.path = root / STATE_FILE
        self.lock = threading.RLock()

    def read(self) -> dict[str, Any]:
        with self.lock:
            try:
                data = json.loads(self.path.read_text())
            except FileNotFoundError:
                return _blank()
            now = self.clock()
            for p in data.get("plans", {}).values():
                if p["state"] in OPEN and now > p["expires"]:
                    p["state"] = EXPIRED
            return data

    def write(self, data: dict[str, Any]) -> None:
        with self.lock:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
            tmp.replace(self.path)


# -- what each plan does, in a sentence ----------------------------------------------------

def _repos_text(repos: list[str]) -> str:
    return ", ".join(repos) if repos else "a repo you pick on the page"


def _engine_text(engine: str | None) -> str:
    return {"box": "the box's own model", "claude": "Claude Code on your own login"}.get(engine or "", "a model you pick on the page")


def plan_text(plan: dict[str, Any], installed: dict[str, Any] | None) -> str:
    """The plan's sentence: as it was approved, or, while it waits, against what's installed now."""
    return plan.get("this_plan") or describe(plan, installed)


def version_of(image: str) -> str:
    """An image's tag, as people name a version; the whole reference when it has none."""
    ref = image.split("@", 1)[0]
    name, sep, tag = ref.rpartition(":")
    return tag if sep and name and "/" not in tag else image


def describe(plan: dict[str, Any], installed: dict[str, Any] | None) -> str:
    """The plan in one sentence: what will change."""
    a, n, repos = plan["action"], plan.get("developers") or 0, plan.get("repos") or []
    have = (installed or {}).get("developers", 0)
    if a == "install_ergon":
        who = f"{n} developer{'s' if n != 1 else ''}" if n else "no developers yet (ask for some later)"
        return (f"Installs ergon to review pull requests on {_repos_text(repos)}, with {who}, "
                f"running on {_engine_text(plan.get('engine'))}.")
    if a == "remove_ergon":
        keep = "Its data is deleted too." if plan.get("delete_data") else "Its data is kept."
        return f"Removes ergon and its {have} developer{'s' if have != 1 else ''}. {keep}"
    if a == "add_developers":
        return (f"Adds {n} developer{'s' if n != 1 else ''} on {_repos_text(repos or (installed or {}).get('repos', []))}, "
                f"making {have + n}.")
    if a == "remove_developers":
        return f"Removes {n} developer{'s' if n != 1 else ''}, leaving {max(0, have - n)}."
    if a == "update_ergon":
        was, to = plan.get("from_image"), version_of(plan.get("image") or "")
        keep = "Its repos, developers and data stay as they are."
        if was and was == plan.get("image"):
            return f"ergon is already at {to}; this puts the same version in again. {keep}"
        return f"Updates ergon{f' from {version_of(was)}' if was else ''} to {to}. {keep}"
    return f"ergon will work on {_repos_text(repos)}."


# -- the tools -----------------------------------------------------------------------------

class Helper:
    """The three tools Chat calls, and approving and carrying out a plan."""

    def __init__(self, settings: Settings, store: Store | None = None,
                 runner: Callable[..., subprocess.CompletedProcess] | None = None,
                 github: Callable[[str], dict[str, Any]] | None = None, background: bool = True,
                 http: Callable[[str, dict[str, Any], str, str], int] | None = None,
                 probe: Callable[[str], str] | None = None) -> None:
        self.s = settings
        self.store = store or Store(settings.state)
        self.run = runner or _run
        self.github_check = github or _github_check
        self.http = http or _post_json
        self.probe = probe or (lambda url: _probe(url, settings.model_key_file))
        self.background = background
        self.busy = threading.Lock()  # one change at a time
        self._applying = False
        self._api = ""
        self._handling: tuple[str, ...] = ()  # secret values in this plan, scrubbed from any output
        self._acting = ""  # acting_email for sero, for the plan being carried out
        self._interrupted()

    def _interrupted(self) -> None:
        """A plan left approved or running by a helper that stopped can't finish now. Mark it failed,
        or it would block every later plan."""
        with self.store.lock:
            data = self.store.read()
            stuck = [q for q in data["plans"].values() if q["state"] in (APPROVED, RUNNING)]
            for q in stuck:
                q["state"] = FAILED
                q["steps"].append({"step": "stopped", "result": "the helper restarted before this plan finished; "
                                   "check setup_status, then ask for a new plan", "at": self.store.clock()})
            if stuck:
                self.store.write(data)
                log.warning("marked %d interrupted plan(s) failed", len(stuck))

    def model_state(self) -> str:
        """Whether the box's own model answers, asked with the box's key: "ready", "no model yet"
        (bento's pass-through says 503 until the room has one), "key refused" (401 or 403: its
        door checks the key first), "not set up" or "not answering"."""
        if not self.s.has_box_model:
            return "not set up"
        return self.probe(f"{self.s.model_base.rstrip('/')}/models")

    def link(self, plan_id: str) -> str:
        return f"{self.s.public_url}/plans/{plan_id}"

    def installed_image(self) -> str | None:
        """The image ergon runs now, read from the cluster, so it's right after a failed plan too.
        None when it isn't there or can't be read."""
        try:
            # Not kubectl's --request-timeout: with it, kubectl in a pod doesn't use the pod's own login.
            r = self.run(["kubectl", "-n", self.s.set_name, "get", f"deploy/{SERVE}", "--ignore-not-found", "-o",
                          "jsonpath={.spec.template.spec.containers[0].image}"], None, None, STATUS_S)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("reading ergon's image failed: %s", e.__class__.__name__)
            return None
        if r.returncode != 0:
            log.warning("reading ergon's image failed: %s", (r.stderr or b"").decode(errors="replace")[-300:])
            return None
        return (r.stdout or b"").decode().strip() or None

    # setup_status
    def status(self) -> dict[str, Any]:
        data = self.store.read()
        inst = data.get("installed")
        open_plan = next((pid for pid, p in data["plans"].items() if p["state"] in OPEN), None)
        out: dict[str, Any] = {
            "ergon_installed": bool(inst),
            "repos": (inst or {}).get("repos", []),
            "developers": (inst or {}).get("developers", 0),
            "engine": (inst or {}).get("engine"),
            "most_developers": self.s.max_workers,
            "engines": {"box": self.s.has_box_model, "claude": True},
            "box_model": self.model_state(),
            "open_plan": open_plan,
        }
        runs = self.installed_image() if inst else None
        if inst:
            out["ergon_version"] = version_of(runs) if runs else UNREAD
            out["this_box_brings"] = version_of(self.s.image) if self.s.image else None
            out["update_available"] = bool(runs and self.s.image and runs != self.s.image)
        if open_plan:
            out["next"] = f"Plan {open_plan} is waiting for approval at {self.link(open_plan)}."
        elif out.get("update_available"):
            out["next"] = (f"ergon is installed at {out['ergon_version']} and this box brings {out['this_box_brings']}. "
                           "propose_plan with action update_ergon updates it.")
        elif inst:
            out["next"] = "ergon is installed. For developers or other repos, call propose_plan."
        else:
            out["next"] = "ergon is not installed. propose_plan with action install_ergon is the next step."
        if not self.s.image:
            out["next"] = "This box has no ergon image set (ERGON_SETUP_IMAGE), so nothing can be installed yet."
        return out

    # propose_plan
    def propose(self, action: Any, repos: Any = None, developers: Any = None, engine: Any = None,
                by: str = "operator") -> dict[str, Any]:
        if action not in ACTIONS:
            raise SetupError(f"action must be one of {', '.join(ACTIONS)}")
        repos = self._repos(repos)
        n = self._count(developers)
        if engine is not None and engine not in ENGINES:
            raise SetupError(f"engine must be one of {', '.join(ENGINES)}, or left out to pick on the page")
        if engine == "box" and not self.s.has_box_model:
            raise SetupError("this box has no model of its own set up; leave engine out, or use claude")
        if action == "update_ergon" and (repos or n):
            raise SetupError("update_ergon changes the version only; leave repos and developers out, and use "
                             "change_repos, add_developers or remove_developers for those")
        if action == "update_ergon" and not self.s.image:
            raise SetupError("this box has no ergon image set, so there is nothing to update to")
        runs = self.installed_image() if action == "update_ergon" else None  # before the lock: it asks the cluster
        with self.store.lock:
            data = self.store.read()
            inst = data.get("installed")
            if engine is not None and inst and action != "install_ergon" and engine != inst.get("engine"):
                raise SetupError(f"ergon runs on {_engine_text(inst.get('engine'))}, and {action} can't change that. "
                                 "To move it, remove ergon and install it again with the other engine")
            if action == "install_ergon" and inst:
                raise SetupError("ergon is already installed")
            made = _made(data)
            anything = bool(inst or made["objects"] or made["secrets"] or made["sero"] or self.set_file().exists())
            if action == "remove_ergon" and not anything:
                raise SetupError("ergon is not installed, and nothing of it is left to remove")
            if action not in ("install_ergon", "remove_ergon") and not inst:
                raise SetupError("ergon is not installed; use action install_ergon, with developers if wanted")
            if action in ("add_developers", "remove_developers") and n < 1:
                raise SetupError("developers is needed: how many to add or remove")
            have = (inst or {}).get("developers", 0)
            if action in ("install_ergon", "add_developers") and have + n > self.s.max_workers:
                raise SetupError(f"this box allows {self.s.max_workers} developers and has {have}, "
                                 f"so at most {self.s.max_workers - have} more")
            if action == "remove_developers" and n > have:
                raise SetupError(f"there are only {have} developers")
            if action == "change_repos" and not repos:
                raise SetupError("repos is needed: the repos ergon should work on, as owner/name")
            if any(q["state"] in (APPROVED, RUNNING) for q in data["plans"].values()):
                raise SetupError("a plan is being carried out now; propose again when plan_status says it's done")
            for p in data["plans"].values():
                if p["state"] in OPEN:
                    p["state"] = REPLACED
            pid = "p" + "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(8))
            now = self.store.clock()
            plan = {"id": pid, "action": action, "repos": repos, "developers": n,
                    "engine": engine if action == "install_ergon" else (inst or {}).get("engine"),
                    "state": WAITING, "created": now, "expires": now + PLAN_TTL_S, "by": by, "steps": []}
            if action == "update_ergon":
                plan.update(image=self.s.image, from_image=runs)
            if action in ("install_ergon", "add_developers") and (n or action == "add_developers"):
                plan["push_key"] = self._push_key()
            data["plans"][pid] = plan
            self.store.write(data)
        log.info("plan %s (%s) proposed by %s", pid, action, by)
        return {"plan_id": pid, "state": WAITING, "this_plan": describe(plan, inst),
                "approve_at": self.link(pid), "expires": "in 1 hour",
                "note": "Nothing in the cluster has changed yet. The person approves on that page, and "
                        "enters any token there, never in chat. A GitHub token entered there is for "
                        "ergon and its reviewers: developers don't get it, so they can't open pull requests."}

    # plan_status
    def plan_status(self, plan_id: Any) -> dict[str, Any]:
        data = self.store.read()
        p = data["plans"].get(plan_id) if isinstance(plan_id, str) and _PLAN_ID.fullmatch(plan_id) else None
        if p is None:
            raise SetupError(f"no such plan; the plans are: {', '.join(data['plans']) or 'none'}")
        out = {"plan_id": p["id"], "state": p["state"], "this_plan": plan_text(p, data.get("installed")),
               "approve_at": self.link(p["id"])}
        if p["steps"]:
            out["steps"] = [f"{s['step']}: {s['result']}" for s in p["steps"]]
        if p["state"] in (DONE, FAILED) and p.get("sign_in"):  # set once ergon was applied
            out["next"] = "Each Claude Code worker needs signing in once; the plan's page says how."
        return out

    # -- approving, on the page only -------------------------------------------------------
    def _token_repos(self, plan_id: str, repos: Any) -> list[str]:
        """The repos a token entered on this plan must work on: the plan's or the page's, and the
        installed ones too when developers are added, since those stay."""
        data = self.store.read()
        p = data["plans"].get(plan_id)
        if p is None or p["state"] not in OPEN:
            return []  # approve refuses it, with the reason
        out = p["repos"] or self._repos(repos) or []
        if p["action"] == "add_developers":
            out = sorted({*out, *(data.get("installed") or {}).get("repos", [])})
        return out

    def _added_repos(self, plan_id: str, repos: Any) -> list[str]:
        """The repos this plan adds to an installed ergon."""
        data = self.store.read()
        inst = data.get("installed")
        p = data["plans"].get(plan_id)
        if not inst or p is None or p["action"] not in ("add_developers", "change_repos"):
            return []
        return sorted(set(self._token_repos(plan_id, repos)) - set(inst["repos"]))

    def _check_stored_token(self, repos: list[str]) -> None:
        """Refuse repos the GitHub token already stored can't work on: the reviewers would fail on them."""
        try:
            stored = secret_value(self._kubectl(), self.s.set_name, f"{self.s.set_name}-github", "token")
        except ApplyError as e:
            raise SetupError("reading the set's GitHub token Secret failed", str(e)) from None
        if stored is None:
            raise SetupError("ergon has no GitHub token stored, so enter one for the reviewers")
        try:
            self.github_check(stored.decode().strip(), repos)
        except SetupError as e:
            raise SetupError(f"checking the GitHub token ergon already has: {e}. You can enter another on this "
                             "page") from None

    def approve(self, plan_id: str, by: str, *, repos: Any = None, developers: Any = None,
                engine: Any = None, github_token: str = "", delete_data: bool = False) -> dict[str, Any]:
        """A signed-in person approved the plan on its page, filling in what it left open."""
        token = (github_token or "").strip()
        # The API server's address, fresh for each plan (a box's address can change), found before
        # anything is stored, so a plan that can't render stops here.
        api_server = self.api_server()
        login = None
        if token:  # GitHub is asked before taking the lock, so reads don't wait on it
            if any(c.isspace() for c in token) or len(token) > 400:
                raise SetupError("that doesn't look like a GitHub token")
            # SetupError when GitHub refuses it, or it can't work on a repo of this plan
            login = self.github_check(token, self._token_repos(plan_id, repos)).get("login")
        elif added := self._added_repos(plan_id, repos):
            self._check_stored_token(added)
        with self.store.lock:
            data = self.store.read()
            p = data["plans"].get(plan_id)
            if p is None or p["state"] not in OPEN:
                raise SetupError(f"plan {plan_id} can't be approved: it is {p['state'] if p else 'unknown'}")
            if any(q["state"] in (APPROVED, RUNNING) for q in data["plans"].values()):
                raise SetupError("another plan is being carried out; approve this one when it's done")
            inst = data.get("installed")
            if p["action"] in ("install_ergon", "add_developers", "change_repos") and not p["repos"]:
                p["repos"] = self._repos(repos) or []
                if not p["repos"] and not (p["action"] == "add_developers" and inst and inst["repos"]):
                    raise SetupError("pick at least one repo, as owner/name")
            if p["action"] == "install_ergon":
                if developers not in (None, ""):
                    n = self._count(developers)
                    if n > self.s.max_workers:
                        raise SetupError(f"this box allows {self.s.max_workers} developers")
                    if n and "push_key" not in p:
                        p["push_key"] = self._push_key()
                    p["developers"] = n
                if not p.get("engine"):
                    if engine not in ENGINES:
                        raise SetupError("pick what the workers run on")
                    p["engine"] = engine
                if p["engine"] == "box" and not self.s.has_box_model:
                    raise SetupError("this box has no model of its own set up; pick Claude Code")
                if not self.s.image:
                    raise SetupError("this box has no ergon image set, so nothing can be installed")
            if p["action"] == "update_ergon" and p.get("image") != self.s.image:
                raise SetupError("this box brings another version of ergon than when this plan was made; ask for a "
                                 "new plan")
            if p["action"] == "remove_ergon":
                p["delete_data"] = bool(delete_data)
            if p["action"] == "install_ergon" and not token:
                raise SetupError("the GitHub token is needed: the Fates read pull requests and post their reviews with it")
            # The sentence as it stands now, kept: once carried out, the install it counts from moves on.
            p.update(state=APPROVED, approved_by=by, approved=self.store.clock(),
                     this_plan=describe(p, data.get("installed")))
            if login:
                p["github_login"] = login
            self.store.write(data)
        log.info("plan %s approved by %s", plan_id, by)
        job = threading.Thread(target=self.carry_out, args=(plan_id, token, api_server), daemon=True,
                               name=f"plan-{plan_id}")
        if self.background:
            job.start()
        else:
            job.run()
        return self.plan_status(plan_id)

    # -- carrying a plan out ---------------------------------------------------------------
    def _step(self, plan_id: str, step: str, result: str, detail: str = "") -> None:
        with self.store.lock:
            data = self.store.read()
            detail = scrub(detail, self._handling)
            entry = {"step": step, "result": result, "at": self.store.clock()}
            if detail:
                entry["detail"] = detail  # the page shows it; plan_status doesn't
            data["plans"][plan_id]["steps"].append(entry)
            self.store.write(data)
        log.info("plan %s: %s: %s%s", plan_id, step, result, f" ({detail})" if detail else "")

    def _finish(self, plan_id: str, state: str, installed: Any = ...) -> None:
        with self.store.lock:
            data = self.store.read()
            data["plans"][plan_id]["state"] = state
            if installed is not ...:
                data["installed"] = installed
            self.store.write(data)

    def api_server(self) -> str:
        """ERGON_SETUP_API_SERVER, or else read from the cluster as `ergon render` would."""
        if self.s.api_server:
            return self.s.api_server
        from .k8s_apply import cluster_api_server
        try:
            return cluster_api_server(self._kubectl())  # type: ignore[arg-type]
        except ApplyError as e:
            raise SetupError("the helper can't find the API server's address: bento sets "
                             "ERGON_SETUP_API_SERVER, or give the helper read on EndpointSlices in default",
                             str(e)) from None

    def _kubectl(self) -> Any:
        """A k8s_apply.Kubectl that runs through the helper's runner."""
        helper = self

        class _K:
            def run(self, *args: str, stdin: bytes | None = None, check: bool = False):
                r = helper.run(["kubectl", *args], stdin)
                if check and r.returncode != 0:
                    raise ApplyError(f"kubectl {' '.join(args[:3])} failed: "
                                     f"{(r.stderr or b'').decode(errors='replace')[-300:]}")
                return r
        return _K()

    def _gens(self) -> str:
        return f"{self.s.set_name}{GENS_SUFFIX}"

    def _owed(self, value: bool | None = None) -> bool:
        """Whether a replaced token's restart is still owed: set when its generation is raised,
        cleared once a plan's apply restarted cabal and ergon serve on the new value."""
        with self.store.lock:
            data = self.store.read()
            if value is not None and bool(data.get("token_restart_owed")) != value:
                data["token_restart_owed"] = value
                self.store.write(data)
            return bool(data.get("token_restart_owed"))

    def _awaited(self) -> bool:
        """Whether sero's External Secrets hasn't yet put a stored token into the cluster's Secret."""
        k = self._kubectl()
        try:
            return bool(still_awaited(k, self.s.set_name, read_gens_cm(k, self.s.set_name, self._gens())))
        except ApplyError as e:
            raise SetupError("reading whether the new GitHub token reached the cluster failed", str(e)) from None

    def _store_token(self, plan_id: str, token: str, acting: str) -> bool:
        """Store the GitHub token. True when it replaced a different one in a running set: cabal and
        ergon serve read it only when they start, so apply must restart them. The values are only
        compared in memory."""
        name, ns, k = f"{self.s.set_name}-github", self.s.set_name, self._kubectl()
        try:
            current = secret_value(k, ns, name, "token")
            running = exists(k, ns, "deploy/cabal")
        except ApplyError as e:
            raise SetupError("reading the set's GitHub token Secret failed", str(e)) from None
        if current is not None and same_value(current, token.encode()):
            self._step(plan_id, "GitHub token", "the same as the one stored, so nothing restarts for it")
            return False
        replaced = running and current is not None
        if replaced:  # raised before the new value goes in, so a stop in between leaves the restart owed
            try:
                # Through sero the Secret changes a moment later: until it has, apply stamps cabal
                # and ergon serve with the old value's generation, so they never restart on it.
                awaiting = {name: secret_version(k, ns, name)} if self.s.sero_url else None
                bump_gens(k, ns, self._gens(), [name], awaiting)
            except ApplyError as e:
                raise SetupError("recording that the GitHub token changed failed, so it wasn't stored",
                                 str(e)) from None
            self._owed(True)
        self._secret(name, "token", token, acting, expect=token.encode())
        self._step(plan_id, "GitHub token", "stored through sero" if self.s.sero_url else "stored in the set's Secret")
        return replaced

    def carry_out(self, plan_id: str, token: str = "", api_server: str = "") -> None:
        with self.busy:
            data = self.store.read()
            p = data["plans"][plan_id]
            inst = data.get("installed")
            self._finish(plan_id, RUNNING)
            self._applying = False
            self._handling = (token,) if token else ()
            self._api = api_server or self.s.api_server
            after = None
            try:
                by = str(p.get("approved_by") or "")
                self._acting = by if "@" in by else self.s.sero_person
                if self.s.sero_url and not self._acting:
                    raise SetupError("sero needs a person's email for each write, and this approver has none: "
                                     "set ERGON_SETUP_SERO_PERSON, or approve while signed in")
                made_any = any(_made(data).values())
                if p["action"] == "install_ergon" and inst:
                    raise SetupError("ergon was installed since this plan was made; ask for a new plan")
                if p["action"] not in ("install_ergon", "remove_ergon") and not inst:
                    raise SetupError("ergon isn't installed any more; ask for a new plan")
                if p["action"] == "remove_ergon" and not (inst or made_any or self.set_file().exists()):
                    raise SetupError("nothing of ergon is left to remove")
                after = self._target(p, inst)  # from the record now, not when the plan was proposed
                if not 0 <= after.get("developers", 0) <= self.s.max_workers:
                    raise SetupError(f"this box runs at most {self.s.max_workers} developers and has "
                                     f"{(inst or {}).get('developers', 0)}, so this plan no longer fits")
                if p["action"] == "remove_ergon":
                    self._remove(plan_id, bool(p.get("delete_data")))
                    self._finish(plan_id, DONE, None)
                    return
                acting = self._acting
                if self.s.sero_url:
                    self._sero_settle(acting)
                replaced = bool(token) and self._store_token(plan_id, token, acting)
                if self.s.oidc_issuer:
                    secret = Path(self.s.oidc_secret_file).read_text().strip()
                    self._secret(serve_oidc_secret_name(self.s), "client-secret", secret, acting)
                    self._step(plan_id, "sign-in", "the box's sign-in passed on to ergon serve")
                owed = replaced or self._owed()
                if owed and not replaced:  # an earlier plan stored a token and couldn't restart for it
                    self._wait_arrived(plan_id)
                if owed:
                    self._step(plan_id, "restart", "cabal and ergon serve read the GitHub token only when they "
                               "start, so they restart for the new one once running reviews finish (waiting "
                               f"up to {DRAIN_S // 60} minutes; none is cut off)")
                if self.s.sero_url and after.get("developers"):
                    self._push_key_through_sero(after["developers"], acting)
                    self._step(plan_id, "push key", "stored through sero, one Secret per developer")
                self._apply(plan_id, after, p.get("github_login") or (inst or {}).get("github_login"),
                            drain=owed)
                awaited = owed and self._awaited()
                if owed and not awaited:  # apply rolled them, so no later plan owes it
                    self._owed(False)
                after["github_login"] = p.get("github_login") or (inst or {}).get("github_login")
                if after["engine"] == "claude":
                    with self.store.lock:
                        d = self.store.read()
                        d["plans"][plan_id]["sign_in"] = self.seat_names(after)
                        self.store.write(d)
                self._ready(plan_id)
                if awaited:
                    self._step(plan_id, "restart", "the new GitHub token hasn't reached the cluster yet, so "
                               "cabal and ergon serve still use the old one; the next plan that installs or "
                               "changes ergon restarts them once it has")
                elif owed:
                    self._step(plan_id, "restart", "cabal and ergon serve were restarted, so they use the new "
                               "GitHub token")
                self._finish(plan_id, DONE, after)
            except Exception as e:  # noqa: BLE001 -- the page reports it; the helper stays up
                log.exception("plan %s failed", plan_id)
                if isinstance(e, SetupError):
                    self._step(plan_id, "stopped", str(e), e.detail)
                else:
                    self._step(plan_id, "stopped", "an unexpected error; the helper's log has it",
                               e.__class__.__name__)
                if self._applying and after is not None and p["action"] != "remove_ergon":
                    # The set file and part of the cluster already moved on: record that, so a
                    # retry, a removal or a status call sees what's there.
                    after["github_login"] = p.get("github_login") or (inst or {}).get("github_login")
                    self._finish(plan_id, FAILED, after)
                else:
                    self._finish(plan_id, FAILED)

    def _target(self, p: dict[str, Any], inst: dict[str, Any] | None) -> dict[str, Any]:
        """What is installed once the plan is done."""
        a = p["action"]
        if a == "install_ergon":
            return {"repos": p["repos"], "developers": p["developers"], "engine": p["engine"]}
        after = dict(inst or {})
        if a == "add_developers":
            after["developers"] += p["developers"]
            after["repos"] = sorted(set(after["repos"]) | set(p["repos"]))
        elif a == "remove_developers":
            after["developers"] -= p["developers"]
        elif a == "change_repos":
            after["repos"] = p["repos"]
        return after

    def seat_names(self, inst: dict[str, Any]) -> list[str]:
        return [*FATES, *(f"developer-{i + 1}" for i in range(inst.get("developers", 0)))]

    def set_file(self) -> Path:
        return self.s.state / f"{self.s.set_name}.toml"

    def _apply(self, plan_id: str, inst: dict[str, Any], login: str | None, drain: bool = False) -> None:
        path = self.set_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(set_text(dataclasses.replace(self.s, api_server=self._api or self.s.api_server), inst, login))
        self._step(plan_id, "set file", f"written ({inst['developers']} developers, {len(inst['repos'])} repos)")
        out = self.s.state / "rendered"
        self._ergon_step(plan_id, ["render", str(path), "--profile", "all", "-o", str(out)], "render")
        objects, wanted = self._rendered_docs(), self._apply_secrets(path)
        existing = self._existing_secrets()
        with self.store.lock:  # recorded before apply, so a failed apply still leaves them removable
            data = self.store.read()
            made = _made(data)
            old_objects = {_key(d): d for d in made["objects"]}
            made["objects"] = list({**old_objects, **{_key(d): d for d in objects}}.values())
            # Only Secrets apply is about to make: one that's already there (bento's, or made before
            # the helper) isn't the helper's to delete.
            made["secrets"] = sorted(set(made["secrets"]) | (wanted - existing))
            self.store.write(data)
        self._applying = True  # from here part of the cluster may have moved on
        try:
            self._ergon_step(plan_id, ["apply", str(path), str(out), "--profile", "all", "--namespaced-only",
                                       "--no-wait", *(["--drain", "--timeout", str(DRAIN_S)] if drain else [])],
                             "apply")
        except SetupError as e:
            # Exit 75 has other causes too (a kubectl read that failed): only these two mean reviews.
            if e.code == EX_BUSY and drain and "task(s) still running after" in e.output:
                self._applying = False  # the drain timed out before anything was applied
                raise SetupError(f"reviews were still running after {DRAIN_S // 60} minutes, so nothing was "
                                 "applied and cabal and ergon serve still use the old GitHub token. Ask for a "
                                 "plan again once they finish: the next plan that installs or changes ergon "
                                 "restarts them.", e.detail) from None
            if e.code == EX_BUSY and "task(s) running; applying would change" in e.output:
                self._applying = False  # refused before changing anything
                raise SetupError("cabal has tasks running, so nothing was changed. Ask for the plan again "
                                 "when they finish.", e.detail) from None
            raise
        self._prune(plan_id, old_objects, objects, wanted)

    def _ready(self, plan_id: str) -> None:
        """Wait until the set can be used: cabal is ready, the workers are registered in it, and ergon
        serve is ready. Apply runs with --no-wait and this comes after the cleanup, so a slow start
        never leaves a removed developer running."""
        from .config import load
        self._step(plan_id, "start", "waiting for cabal, the workers' registration and ergon serve")
        k, r = self._kubectl(), Render(load(self.set_file(), bind_all=True), "all")

        def rolled(name: str) -> None:
            k.run("-n", r.ns, "rollout", "status", f"deploy/{name}", f"--timeout={READY_S}s", check=True)
        for what, wait in (("cabal isn't ready", lambda: rolled("cabal")),
                           ("the workers aren't registered in cabal", lambda: wait_job(k, r, r.register)),
                           ("ergon serve isn't ready", lambda: rolled(SERVE))):
            try:
                wait()
            except ApplyError as e:
                raise SetupError(f"ergon was applied, but {what}.{self._starting(k, r)} It may still start by "
                                 "itself; to try again, ask to update ergon.", str(e)) from None
        self._step(plan_id, "start", f"cabal and ergon serve are ready.{self._starting(k, r)}")

    def _starting(self, k: Any, r: Render) -> str:
        """The set's pods that aren't ready, each with Kubernetes' reason, as a sentence; "" for none."""
        got = k.run("-n", r.ns, "get", "pods", "-l", f"{SET_LABEL}={self.s.set_name}", "-o", "json")
        try:
            pods = json.loads(got.stdout or b"{}").get("items") or [] if got.returncode == 0 else []
        except json.JSONDecodeError:
            pods = []
        out = []
        for pod in pods:
            meta, st = pod["metadata"], pod.get("status") or {}
            if meta.get("deletionTimestamp") or st.get("phase") == "Succeeded" or any(
                    c["type"] == "Ready" and c["status"] == "True" for c in st.get("conditions") or []):
                continue
            states = [c.get("state") or {} for c in (st.get("initContainerStatuses") or [])
                      + (st.get("containerStatuses") or [])]
            why = [s["waiting"]["reason"] for s in states if (s.get("waiting") or {}).get("reason")]
            # PodInitializing only says another container comes first; that one's reason is the news.
            why = [w for w in why if w != "PodInitializing"] or why or [st.get("phase") or "Unknown"]
            out.append(f"{meta['labels'].get('app', meta['name'])} ({why[0]})")
        return f" Not ready: {', '.join(sorted(set(out)))}." if out else ""

    def _ergon_step(self, plan_id: str, argv: list[str], what: str) -> None:
        r = self.run(_ergon(argv), None, {"ERGON_HOME": str(ergon_home(self.s))})
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or b"").decode(errors="replace").strip().splitlines()[-3:]
            e = SetupError(f"ergon {what} failed (exit {r.returncode})", " / ".join(tail), r.returncode)
            e.output = (r.stderr or b"").decode(errors="replace") + (r.stdout or b"").decode(errors="replace")
            raise e
        self._step(plan_id, what, "done")

    def _existing_secrets(self) -> set[str]:
        r = self.run(["kubectl", "-n", self.s.set_name, "get", "secrets", "-o", "name"], None)
        if r.returncode != 0:
            raise SetupError("listing the set's Secrets failed", (r.stderr or b"").decode(errors="replace")[-300:])
        return {line.split("/", 1)[-1] for line in (r.stdout or b"").decode().split()}

    def _apply_secrets(self, path: Path) -> set[str]:
        """The Secrets `ergon apply` makes for this set file (never <set>-serve, which is bento's)."""
        from .config import ConfigError, load
        try:
            s = load(path, bind_all=True)
            return set(secret_names(s, Render(s, "all").chosen)) - {serve_secret(s)}
        except ConfigError as e:
            raise SetupError("the set file the helper wrote doesn't render", str(e)) from None

    def _prune(self, plan_id: str, old: dict[tuple, dict], objects: list[dict], wanted: set[str]) -> None:
        """After an apply: delete what an earlier render made and this one doesn't (a dropped
        developer's Deployment, Service, policy and push-key Secret). Never the volume."""
        keep = {_key(d) for d in objects}
        stale = [d for k, d in old.items() if k not in keep and d["kind"] != "PersistentVolumeClaim"]
        with self.store.lock:
            data = self.store.read()
            made = _made(data)
            gone = sorted({n for n in made["secrets"] + made["sero"] if n not in wanted and n != f"{self.s.set_name}-github"})
        self._delete(stale, [n for n in gone if n not in made["sero"]], [n for n in gone if n in made["sero"]])
        with self.store.lock:
            data = self.store.read()
            made = _made(data)
            made["objects"] = [d for d in made["objects"] if _key(d) in keep or d["kind"] == "PersistentVolumeClaim"]
            made["secrets"] = [n for n in made["secrets"] if n not in gone]
            made["sero"] = [n for n in made["sero"] if n not in gone]
            self.store.write(data)
        if stale or gone:
            self._step(plan_id, "cleanup", f"removed {len(stale)} objects and {len(gone)} Secrets no longer used")

    def _delete(self, objects: list[dict], secret_names_: list[str], sero_names: list[str]) -> None:
        docs = list(objects) + [{"apiVersion": "v1", "kind": "Secret",
                                 "metadata": {"name": n, "namespace": self.s.set_name}} for n in secret_names_]
        if docs:
            body = "\n---\n".join(json.dumps(d) for d in docs).encode()
            r = self.run(["kubectl", "delete", "--ignore-not-found", "--wait=false", "-f", "-"], body)
            if r.returncode != 0:
                raise SetupError("deleting ergon's objects failed",
                                 (r.stderr or b"").decode(errors="replace").strip()[-300:])
        for n in sero_names:
            self._sero_unsync(n)

    def _remove(self, plan_id: str, delete_data: bool) -> None:
        """Delete what the helper recorded making, by name: never the namespaces (bento's), the
        helper's own Role and binding, or bento's serve Secret. The volume, the Secrets, and the
        helper's own copies (the set's state dir with its secrets, the set file, the rendered
        files) go only with delete_data."""
        with self.store.lock:
            made = _made(self.store.read())
        objects = made["objects"] or self._rendered_docs()
        if not delete_data:
            objects = [d for d in objects if d["kind"] != "PersistentVolumeClaim"]
        if delete_data:  # the Secrets' generations go with them; kept with the data otherwise
            objects = [*objects, {"apiVersion": "v1", "kind": "ConfigMap",
                                  "metadata": {"name": self._gens(), "namespace": self.s.set_name}}]
        direct = [n for n in made["secrets"] if n not in made["sero"]]  # sero's go with their ExternalSecret
        self._delete(objects, direct if delete_data else [], made["sero"] if delete_data else [])
        if delete_data:  # the values themselves, in sero (OpenBao), not only the Secrets made from them
            for path in made["sero_paths"]:
                self._sero_forget(path)
            # And the helper's own copies: a push key's public half left here would be reused by
            # the next install, whose private half sero no longer has.
            shutil.rmtree(set_secrets(self.s).parent, ignore_errors=True)
            shutil.rmtree(self.s.state / "rendered", ignore_errors=True)
            self.set_file().unlink(missing_ok=True)
        with self.store.lock:
            data = self.store.read()
            m = _made(data)
            m["objects"] = [] if delete_data else [d for d in m["objects"] if d["kind"] == "PersistentVolumeClaim"]
            if delete_data:
                m["secrets"], m["sero"], m["sero_paths"] = [], [], []
                data.pop("token_restart_owed", None)
                data.pop("sero_fast", None)  # their ExternalSecrets went with the data
            self.store.write(data)
        self._step(plan_id, "remove", "done" + (", data deleted" if delete_data else ", data kept"))

    def _rendered_docs(self) -> list[dict[str, Any]]:
        import yaml  # PyYAML comes with the suite

        out = []
        for f in sorted((self.s.state / "rendered").glob("*.yaml")):
            for d in yaml.safe_load_all(f.read_text()):
                if not d or cluster_scoped(d):
                    continue
                meta = d.get("metadata") or {}
                if meta.get("namespace") not in (self.s.set_name, self.s.runners):
                    continue
                out.append({"apiVersion": d["apiVersion"], "kind": d["kind"],
                            "metadata": {"name": meta["name"], "namespace": meta["namespace"]}})
        return out

    def _secret(self, name: str, key: str, value: str, acting: str, expect: bytes | None = None) -> None:
        """One Secret in the set's namespace: through sero when the box has it, else directly. With
        `expect`, sero's path waits until the cluster's Secret holds that value, not only exists."""
        if not self.s.sero_url:
            self._put_secret(name, key, value.encode())
            return self._record("secrets", name)
        path = f"apps/{self.s.set_name}/{name}"
        self._sero_put(path, {key: value}, acting)
        self._sero_deliver(name, path, acting, key, value.encode(), expect)

    def _record(self, kind: str, name: str) -> None:
        with self.store.lock:
            data = self.store.read()
            made = _made(data)
            if name not in made[kind]:
                made[kind].append(name)
            self.store.write(data)

    def _push_key_through_sero(self, developers: int, acting: str) -> None:
        """The push key is stored once in sero and synced into each developer's Secret, so the
        private half leaves the helper's disk the first time."""
        private = set_secrets(self.s) / DEPLOY_KEY
        path = f"apps/{self.s.set_name}/{DEPLOY_KEY}"
        new = None
        if private.is_file():
            new = (private.read_text().strip() + "\n").encode()
            self._sero_put(path, {"key": new.decode()}, acting)
            private.unlink()
        for i in range(developers):
            name = f"{self.s.set_name}-ssh-developer-{i + 1}"
            self._sero_deliver(name, path, acting, "key", new, new)

    def _sero_deliver(self, name: str, path: str, acting: str, key: str, value: bytes | None,
                      expect: bytes | None) -> None:
        """Sync sero's path into Secret `name` and wait for it. sero sends the same ExternalSecret
        again for a new value, so External Secrets would reread it only at its refreshInterval, an
        hour: a Secret that exists and is getting a new `value` is synced at a minute until it
        holds it, then back at an hour. A plan that stops in between leaves the minute recorded,
        and the next plan puts it back (_sero_settle)."""
        if value is not None and self._secret_exists(name):
            self._fast(name, path)
            self._sero_sync(name, path, acting, refresh=FAST_REFRESH)
            self._record("sero", name)
            self._wait_secret(name, key=key, expect=value)
        else:
            self._record("sero", name)
        self._sero_sync(name, path, acting)
        self._fast(name, None)
        if value is None or expect is None:
            self._wait_secret(name)
        else:
            self._wait_secret(name, key=key, expect=expect)

    def _fast(self, name: str, path: str | None) -> None:
        """Record (path) or forget (None) an ExternalSecret left at the minute's refresh."""
        with self.store.lock:
            data = self.store.read()
            fast = data.setdefault("sero_fast", {})
            if path is None:
                if fast.pop(name, None) is None:
                    return
            else:
                fast[name] = path
            self.store.write(data)

    def _sero_settle(self, acting: str) -> None:
        """Put back at an hour each ExternalSecret an earlier plan left at a minute."""
        with self.store.lock:
            fast = dict(self.store.read().get("sero_fast") or {})
        for name, path in fast.items():
            self._sero_sync(name, path, acting)
            self._fast(name, None)

    def _secret_exists(self, name: str) -> bool:
        r = self.run(["kubectl", "-n", self.s.set_name, "get", f"secret/{name}", "--ignore-not-found",
                      "-o", "name"], None)
        if r.returncode != 0:
            raise SetupError(f"reading whether the Secret {name} exists failed",
                             (r.stderr or b"").decode(errors="replace")[-300:])
        return bool((r.stdout or b"").strip())

    def _sero(self, route: str, body: dict[str, Any], method: str = "POST") -> None:
        token = Path(self.s.sero_token_file).read_text().strip()  # fresh each call
        status = self.http(f"{self.s.sero_url}/api/service/{route}", body, token, method)
        if not 200 <= status < 300:
            # Never the body: it holds the value.
            raise SetupError(f"sero refused the {method} {route} call (HTTP {status})")

    def _sero_unsync(self, name: str) -> None:
        """Remove the ExternalSecret sero made; its Secret goes with it (creationPolicy Owner)."""
        acting = self._acting
        self._sero("sync", {"acting_email": acting, "namespace": self.s.sero_namespace, "app": self.s.set_name,
                            "name": name, "apply": True}, "DELETE")

    def _sero_put(self, path: str, values: dict[str, str], acting: str) -> None:
        self._sero("secrets", {"acting_email": acting, "namespace": self.s.sero_namespace, "path": path,
                               "values": values, "apply": True})
        self._record("sero_paths", path)

    def _sero_forget(self, path: str) -> None:
        """Delete a path in sero outright, every version (DELETE /api/service/secrets)."""
        self._sero("secrets", {"acting_email": self._acting, "namespace": self.s.sero_namespace, "path": path,
                               "apply": True}, "DELETE")

    def _sero_sync(self, name: str, path: str, acting: str, refresh: str = REFRESH) -> None:
        self._sero("sync", {"acting_email": acting, "namespace": self.s.sero_namespace, "app": self.s.set_name,
                            "path": path, "name": name, "refresh_interval": refresh, "apply": True})

    def _wait_secret(self, name: str, timeout: float = 120.0, key: str = "", expect: bytes | None = None) -> None:
        """External Secrets makes or updates the Secret a moment after the sync; apply needs it
        there, and a restart needs the new value in it (compared in memory)."""
        end = time.monotonic() + timeout
        while True:
            if expect is not None:
                try:
                    if secret_value(self._kubectl(), self.s.set_name, name, key) == expect:
                        return
                except ApplyError:
                    pass
            else:
                r = self.run(["kubectl", "-n", self.s.set_name, "get", f"secret/{name}", "--ignore-not-found",
                              "-o", "name"], None)
                if r.returncode == 0 and (r.stdout or b"").strip():
                    return
            if time.monotonic() > end:
                if expect is not None:
                    raise SetupError(f"sero has the new value, but the Secret {name} didn't hold it within "
                                     f"{int(timeout)}s of the sync, so nothing restarted for it yet. The next "
                                     "plan that installs or changes ergon restarts cabal and ergon serve once "
                                     "it does.")
                raise SetupError(f"the Secret {name} didn't appear within {int(timeout)}s of sero's sync")
            time.sleep(2)

    def _wait_arrived(self, plan_id: str, timeout: float = 120.0) -> None:
        """Before restarting for a token stored through sero by an earlier plan: wait a while for
        External Secrets to put it in the Secret. If it still hasn't, apply holds the restart."""
        end = time.monotonic() + timeout
        while self._awaited():
            if time.monotonic() > end:
                self._step(plan_id, "GitHub token", f"still not in the cluster's Secret after {int(timeout)}s")
                return
            time.sleep(2)

    def _put_secret(self, name: str, key: str, value: bytes) -> None:
        doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": self.s.set_name},
               "type": "Opaque", "data": {key: base64.b64encode(value).decode()}}
        r = self.run(["kubectl", "apply", "-f", "-"], json.dumps(doc).encode())
        if r.returncode != 0:
            raise SetupError(f"storing {name} failed")

    # -- small parts -----------------------------------------------------------------------
    def _repos(self, repos: Any) -> list[str]:
        if repos in (None, "", []):
            return []
        if isinstance(repos, str):
            repos = [r for r in re.split(r"[\s,]+", repos) if r]
        if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
            raise SetupError("repos is a list of owner/name")
        bad = [r for r in repos if not _REPO.fullmatch(r) or r.split("/", 1)[1] in (".", "..")]
        if bad:
            raise SetupError(f"repos must look like owner/name; {len(bad)} don't")
        return sorted(dict.fromkeys(repos))

    @staticmethod
    def _count(developers: Any) -> int:
        if developers in (None, ""):
            return 0
        try:
            n = int(developers)
        except (TypeError, ValueError):
            raise SetupError("developers is a whole number") from None
        if n < 0:
            raise SetupError("developers can't be negative")
        return n

    def _push_key(self) -> str:
        """The developers' push key, made once: the private half in the set's secrets dir (which
        `ergon apply` puts in a Secret per developer), the public half returned for the page."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        secrets_dir = set_secrets(self.s)
        private, public = secrets_dir / DEPLOY_KEY, secrets_dir / f"{DEPLOY_KEY}.pub"
        # With sero the private half left this disk after the first approval; the key lives on in
        # sero, so the same public half stands (a new key would lock out the developers already there).
        if not (public.is_file() and (private.is_file() or self.s.sero_url)):
            secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            key = Ed25519PrivateKey.generate()
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                    serialization.NoEncryption())
            pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
            fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
            public.write_text(pub.decode() + f" ergon-{self.s.set_name}\n")
        return public.read_text().strip()


def set_secrets(s: Settings) -> Path:
    """The set's secrets dir as `ergon render` and `apply` read it (StateDir), under the helper's
    own state: the helper runs them with ERGON_HOME pointing there."""
    from .state import StateDir

    return StateDir(s.set_name, root=ergon_home(s)).secrets


def ergon_home(s: Settings) -> Path:
    """ERGON_HOME for the render and apply the helper runs."""
    return s.state / "ergon"


def _ergon(argv: list[str]) -> list[str]:
    return [sys.executable, "-c", "import sys; from ergon.cli import main; sys.exit(main(sys.argv[1:]))", *argv]


def _run(argv: list[str], stdin: bytes | None, env: Mapping[str, str] | None = None,
         timeout: float = COMMAND_S) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout,
                          env={**os.environ, **env} if env else None)


def _probe(url: str, key_file: str) -> str:
    try:
        key = Path(key_file).read_text().strip()
    except OSError:
        return "not answering"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:  # noqa: S310 -- bento's own model address
            return "ready" if r.status == 200 else "not answering"
    except urllib.error.HTTPError as e:
        return {503: "no model yet", 401: "key refused", 403: "key refused"}.get(e.code, "not answering")
    except (urllib.error.URLError, OSError, ValueError):
        return "not answering"


def _post_json(url: str, body: dict[str, Any], token: str, method: str = "POST") -> int:
    """Send a JSON body with a bearer token; the status. Nothing of the body is logged."""
    req = urllib.request.Request(url, json.dumps(body).encode(), method=method, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 -- bento's own sero address
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        raise SetupError("couldn't reach sero") from None


def _github_get(path: str, token: str) -> tuple[dict[str, Any], str | None]:
    """The JSON at `path`, and the token's scopes: None for a fine-grained token, which has none."""
    req = urllib.request.Request(f"{GITHUB_API}{path}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "ergon-setup"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 -- a fixed https URL
            return json.load(r), r.headers.get("X-OAuth-Scopes")
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError, ValueError):
        raise SetupError("couldn't reach GitHub to check the token") from None


def _github_check(token: str, repos: list[str]) -> dict[str, Any]:
    """The token's user, once GitHub accepts it and it can work on every repo. A classic token without
    the repo scope still reads public repos, so its scopes are checked, not only what it can see."""
    try:
        user, scopes = _github_get("/user", token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SetupError("GitHub refused that token; check it and enter it again") from None
        raise SetupError(f"GitHub answered {e.code} when checking the token") from None
    have = None if scopes is None else [x.strip() for x in scopes.split(",") if x.strip()]
    for repo in repos:
        try:
            found, _ = _github_get(f"/repos/{repo}", token)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise SetupError(f"GitHub answered {e.code} when checking that the token can see {repo}") from None
            found = None
        if found is None and have is not None and "repo" not in have and "public_repo" in have:
            raise SetupError(f"that token can't see {repo}. Either the repo is private, which needs a classic token "
                             "with the repo scope (this one has public_repo only), or its name is wrong or the "
                             "token's account has no access to it")
        if have is not None and "repo" not in have and not (
                "public_repo" in have and found is not None and not found.get("private")):
            raise SetupError(f"that token can't work on {repo}: it has no repo scope (it has: "
                             f"{', '.join(have) or 'none'}). Enter a classic token with the repo scope")
        if found is None:
            raise SetupError(f"that token can't see {repo}. Check the repo's name, and that the token's "
                             "account has access to it")
    return user


# -- the set file --------------------------------------------------------------------------

def _q(value: str) -> str:
    return json.dumps(value)


def serve_oidc_secret_name(s: Settings) -> str:
    """The Secret `ergon apply` reads [serve] oidc_secret into (k8s.serve_oidc_secret)."""
    return f"{s.set_name}-serve-oidc"


def set_text(s: Settings, inst: dict[str, Any], github_login: str | None) -> str:
    """The set file for what should be installed: the three Fates reviewing the repos, and the
    developers, all on the box's model or all on Claude Code. With developers also
    `[cabal] meter = true` and `[serve] work_targets`; with a box sign-in, the `[serve]`
    sign-in keys."""
    from .init import BUILTIN

    box = inst["engine"] == "box"
    root = f"/data/{s.set_name}"
    script = f"{root}/fates/agents-{BUILTIN}/scripts"
    ws = f"FATES_WORKSPACES={root}/workspaces"
    prepare = ["env", ws, f"{script}/fates-dispatch.sh", "--prepare-only", "--notes", "{notes}",
               "--prepass", "{prepass}", "--prepass-dir", "{prepass_dir}",
               "{seat}", "{repo}", "{pr}", "{sha}"]
    cleanup = ["env", ws, f"{script}/fates-cleanup.sh", "{workspace}"]
    post = bool(github_login)
    lines = ["# Written by `ergon setup serve` (bento's setup helper); it rewrites this file on every change.",
             "[set]", f"name = {_q(s.set_name)}", "",
             "[deploy]", f"image = {_q(s.image)}", f"storage = {_q(s.storage)}"]
    if inst["developers"]:
        lines.append(f"wright_image = {_q(s.wright_image or s.image + '-dev')}")
    if s.api_server:
        lines.append(f"api_server = {_q(s.api_server)}")
    lines.append("")
    if box:
        lines += ["[models.box]", f"api_base = {_q(s.model_base)}", f"key_file = {_q(s.model_key_file)}", ""]
    # Developers are given work from Chat (start_work), which needs the token meter to hold each
    # task to its budget, and the developers as its targets.
    lines += ["[cabal]", "port = 7400", 'github_token_secret = "gh-token"']
    lines += ["meter = true", ""] if inst["developers"] else [""]
    lines += [
              "[cabal.review]", "enabled = true", "max_running = 1", f"label = {_q(REVIEW_LABEL)}",
              "watch_poll_seconds = 60", 'github_token_env = "GH_TOKEN"',
              "seats_default = [" + ", ".join(_q(x) for x in FATES) + "]",
              'seat_kinds = { constance = "prepass", temperance = "prepass", prudence = '
              + ('"github_review" }' if post else '"reply_review" }')]
    if post:
        lines.append(f"review_logins = {{ prudence = {_q(github_login or '')} }}")
    lines += ["prepare_command = [" + ", ".join(_q(x) for x in prepare) + "]",
              "cleanup_command = [" + ", ".join(_q(x) for x in cleanup) + "]", ""]
    for repo in inst["repos"]:
        lines += [f"[cabal.review.repos.{_q(repo)}]", "merge = false", ""]
    lines += ["[fates]", f"post = {'true' if post else 'false'}", 'runner = "pod"']
    if box:
        # A Fate reads its model from here, not from its agent's `model`. Without it a seat on
        # litellm asks for its default Claude model, which goes to Anthropic with no key.
        lines.append("models = { " + ", ".join(f"{x} = {_q('openai/' + s.model_id)}" for x in FATES) + " }")
    lines.append("")
    # ergon serve beside the set: the Work page and the tools Chat uses to start and follow work.
    # Its bearer token is the Secret <set>-serve, which bento makes; apply keeps it. With a
    # sign-in, the client secret is <set>-serve-oidc, which the helper stores.
    lines += ["[serve]", f"token_secret = {_q(SERVE_TOKEN)}",
              "review_repos = [" + ", ".join(_q(r) for r in inst["repos"]) + "]"]
    if inst["developers"]:
        lines.append('work_targets = ["group:developers"]')
    if s.oidc_issuer:
        # The box's sign-in: bento sends a person's own token from Chat and routes /work with none.
        audiences = [a.strip() for a in (s.oidc_audiences or s.oidc_client_id).split(",") if a.strip()]
        lines += [f"oidc_issuer = {_q(s.oidc_issuer)}", f"oidc_client_id = {_q(s.oidc_client_id or 'ergon')}",
                  f"oidc_secret = {_q(SERVE_OIDC)}", "oidc_audiences = [" + ", ".join(_q(a) for a in audiences) + "]",
                  f"public_url = {_q(s.work_url)}"]
        if s.oidc_internal_url:
            lines.append(f"oidc_internal_url = {_q(s.oidc_internal_url)}")
    lines.append("")
    model = f"model = {_q('box/' + s.model_id)}" if box else None
    for i, seat in enumerate(FATES):
        lines += ["[[agent]]", f"name = {_q(seat)}", f"archetype = {_q(seat)}",
                  f"engine = {_q('litellm' if box else 'claude-code')}", f"port = {9201 + i}", 'group = "fates"']
        lines += [model, ""] if model else [""]
    for i in range(inst["developers"]):
        lines += ["[[agent]]", f"name = {_q(f'developer-{i + 1}')}", 'archetype = "wright"',
                  f"engine = {_q('pi' if box else 'claude-code')}", f"port = {9211 + i}", 'group = "developers"',
                  f"ssh_key = {_q(DEPLOY_KEY)}"]
        lines += [model, ""] if model else [""]
    return "\n".join(lines)
