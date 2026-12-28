"""`ergon setup serve`: the setup helper's page and MCP tools, everything under /work/setup.

Doors (bento routes /work/setup to this server, and /work too at a lower priority than ergon serve):

    GET  /work                       redirects to /work/setup
    GET  /work/setup                 what is installed, and the open plan
    GET  /work/setup/plans/<id>      one plan: what it does, the fields it left open, Approve
    POST /work/setup/plans/<id>/approve
    POST /work/setup/mcp             JSON-RPC: setup_status, propose_plan, plan_status
    GET  /work/setup/healthz
    GET  /work/setup/auth/{login,callback,logout}   with a sign-in

Who may do what:

- The MCP tools only read and propose. They take a bearer token: the helper's own
  (ERGON_SETUP_TOKEN, what Chat holds on a box with no sign-in) or a token the sign-in provider
  issued (Chat forwarding the person's own login). With neither configured, loopback only.
- Approving is the page's alone, so a model can't approve anything, whatever text it read. With a
  sign-in, the person must be signed in, and the form carries a token bound to their session and
  the plan. Without one, the form asks for the one-time code the helper prints in its log at start
  (and after each use), so another program, or a web page open in the same browser, can't approve.
  Either way the form must come from this origin.

The pages share kobo's origin, so everything shown is escaped and the CSP allows no script and
only the page's own stylesheet, by hash.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import secrets
import socket
import threading
import urllib.error
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .config import LOOPBACK_HOSTS, ServeConfig
from .setup import (
    ACTIONS,
    APPROVED,
    DONE,
    ENGINES,
    FAILED,
    MISSING,
    OPEN,
    RUNNING,
    UNREAD,
    Helper,
    SetupError,
    plan_text,
)
from .signin import ProviderError, SignIn, SignInError

log = logging.getLogger(__name__)

PREFIX = "/work/setup"
LOGIN_PATH, CALLBACK_PATH, LOGOUT_PATH = (f"{PREFIX}/auth/{x}" for x in ("login", "callback", "logout"))
AUTH_PATHS = frozenset({LOGIN_PATH, CALLBACK_PATH, LOGOUT_PATH})
TOKEN_ENV = "ERGON_SETUP_TOKEN"
DEFAULT_LISTEN = "127.0.0.1:8090"
BODY_MAX = 64 * 1024
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")

INSTRUCTIONS = """These tools set up ergon on this box: developers that write code on GitHub repos, and
reviewers that check pull requests. Call setup_status first; never guess what is installed. To set
up ergon, add developers or update ergon, call propose_plan. It changes nothing in the cluster (it only makes a push key when developers are asked
for): it returns a link where the person approves. Give them that exact link and say in a sentence what the plan does, then wait. Leave repos
out unless the person wrote one; they can pick it on the page. A couple means 2. You can't approve a
plan, and you never ask for or pass a token: tokens are entered on the plan's page only. When they
say they approved, call plan_status and report what it says. Once developers are installed, work is
given to them with ergon's own tools (list_workers, then start_work with a brief and a token budget),
not these; each task is held to its budget (on Claude Code, for the calls it sends through cabal's
meter), and a few run at once. The GitHub token entered on the page is for ergon itself and the
reviewers. The developers can clone and push, but never get that token: they can't
read a private repo's issues or open a pull request. Put the issue's text in the brief (ask the person
for it), and tell them to open the pull request from the branch the developer pushes."""


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOLS: list[dict[str, Any]] = [
    {"name": "setup_status", "description": "Whether ergon is installed on this box: its version and whether this box brings "
     "another, its repos, developers and engine, any open plan, what's missing, and the limits. Read only.",
     "inputSchema": _schema({}, [])},
    {"name": "propose_plan", "description": "Write a plan for a change to ergon. Changes nothing in the cluster until a "
     "person approves it on the page it links to. A new plan replaces the open one. "
     "update_ergon moves an installed ergon to the version this box brings and takes nothing else.",
     "inputSchema": _schema({
         "action": {"type": "string", "enum": list(ACTIONS)},
         "repos": {"type": "array", "items": {"type": "string"}, "description": "GitHub repos as owner/name, "
                   "copied from what the person wrote. Leave out if they wrote none: they pick on the page."},
         "developers": {"type": "integer", "description": "How many developers to add or remove. A couple is 2. "
                        "The box runs at most setup_status's most_developers in all, counting those already "
                        "installed. Leave out if the person didn't ask for developers."},
         "engine": {"type": "string", "enum": list(ENGINES), "description": "box: the box's own model. claude: "
                    "Claude Code on the person's own login. install_ergon sets it; any other plan "
                    "refuses one that ergon doesn't already run on. Leave out to pick on the page."}}, ["action"])},
    {"name": "plan_status", "description": "Whether a plan was approved, and how far it has got.",
     "inputSchema": _schema({"plan_id": {"type": "string"}}, ["plan_id"])},
]


def call_tool(helper: Helper, name: str, args: Any, by: str) -> tuple[str, bool]:
    if not isinstance(args, dict):
        return "arguments must be an object", True
    try:
        if name == "setup_status":
            out = helper.status()
        elif name == "propose_plan":
            extra = set(args) - {"action", "repos", "developers", "engine"}
            if extra:
                return f"propose_plan doesn't take {', '.join(sorted(extra))}", True
            out = helper.propose(args.get("action"), args.get("repos"), args.get("developers"),
                                 args.get("engine"), by=by)
        elif name == "plan_status":
            out = helper.plan_status(args.get("plan_id"))
        else:
            return f"unknown tool {name}", True
        return json.dumps(out), False
    except SetupError as e:
        return json.dumps({"error": str(e)}), True
    except Exception as e:  # noqa: BLE001 -- a tool never takes the server down
        log.exception("tool %s failed", name)
        return json.dumps({"error": f"{name} failed: {e.__class__.__name__}"}), True


def handle_rpc(helper: Helper, msg: Any, by: str) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or "method" not in msg:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = msg["method"], msg.get("id")
    if mid is None:
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        result: dict[str, Any] = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                                  "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                                  "serverInfo": {"name": "ergon-setup", "version": "0.1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
        text, is_error = call_tool(helper, str(params.get("name")), params.get("arguments") or {}, by)
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


# -- the pages -----------------------------------------------------------------------------

CSS = ("body{font:15px/1.5 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem;color:#222}"
       "h1{font-size:1.4rem}code,pre{background:#f3f3f3;padding:.1rem .3rem;border-radius:3px}"
       "pre{padding:.6rem;white-space:pre-wrap;word-break:break-all}"
       "label{display:block;margin:.8rem 0 .2rem;font-weight:600}input[type=text],input[type=password],"
       "input[type=number]{width:100%;padding:.4rem;box-sizing:border-box}"
       "input[type=radio]+label,input[type=checkbox]+label{display:inline}"
       "button{margin-top:1rem;padding:.5rem 1.2rem;font-size:1rem}"
       ".note{color:#555;font-size:.9rem}.bad{color:#a00}.ok{color:#060}")
CSS_HASH = base64.b64encode(hashlib.sha256(CSS.encode()).digest()).decode()
CSP = (f"default-src 'none'; style-src 'sha256-{CSS_HASH}'; form-action 'self'; frame-ancestors 'none'; "
       "base-uri 'none'")
E = html.escape


def page(title: str, body: str, reload: str = "") -> bytes:
    """`reload`: a path the browser opens every 5 seconds, for a plan still at work."""
    again = f"<meta http-equiv=refresh content='5;url={E(reload)}'>" if reload else ""
    return (f"<!doctype html><html><head><meta charset=utf-8>{again}<title>{E(title)}</title>"
            f"<meta name=viewport content='width=device-width'><style>{CSS}</style></head>"
            f"<body><h1>{E(title)}</h1>{body}</body></html>").encode()


def home_page(helper: Helper, who: str | None) -> bytes:
    st = helper.status()
    if st["ergon_installed"]:
        body = (f"<p>ergon is installed, reviewing {E(', '.join(st['repos']))}, with {st['developers']} "
                f"developer(s) running on {E("the box's own model" if st['engine'] == 'box' else 'Claude Code')}.</p>")
        if st["developers"]:
            sv = ServeConfig()
            body += ("<p>To give the developers work, ask in Chat, for example &ldquo;have a developer add a "
                     f"health check to {E(st['repos'][0] if st['repos'] else 'our repo')}&rdquo;. Each task gets a token budget, at most "
                     f"{sv.max_work_budget:,}, and cabal stops it when the budget is spent (on Claude Code, for the calls it sends through cabal's meter); "
                     f"at most {sv.max_open_work} tasks from Chat are open at once. Follow them on the "
                     "<a href='/work'>Work page</a>.</p>"
                     "<p>A developer pushes a branch; you open the pull request from it. It can't read a private "
                     "repo's issues, so paste the issue's text into your request.</p>")
    else:
        body = "<p>ergon is not installed. Ask in Chat, for example &ldquo;can we set up ergon?&rdquo;</p>"
    if st.get("update_available"):
        body += (f"<p>It runs {E(st['ergon_version'])}, and this box brings {E(st['this_box_brings'])}. To update, ask in "
                 "Chat: &ldquo;update ergon&rdquo;.</p>")
    elif st["ergon_installed"] and st["ergon_version"] == UNREAD:
        body += "<p>The version it runs couldn't be read just now, so this page can't say if there is an update.</p>"
    elif st["ergon_installed"] and st["ergon_version"] == MISSING and not st["open_plan"]:
        body += ("<p>ergon was installed, but its deployment isn't in the cluster. To apply it again, ask in Chat: "
                 "&ldquo;update ergon&rdquo;.</p>")
    if st["open_plan"]:
        pid = st["open_plan"]
        body += f"<p>A plan is waiting for you: <a href='{PREFIX}/plans/{E(pid)}'>plan {E(pid)}</a>.</p>"
    body += f"<p class=note>{E(who or 'Not signed in')}.</p>"
    return page("ergon setup", body)


#: Prints the newest one-time code. The log's start line says "one-time code" too, so match Code's own line.
KUBECTL_CODE_COMMAND = "kubectl -n ergon-setup logs deploy/ergon-setup | grep 'page is' | tail -1"
CODE_COMMAND = f"docker exec bento {KUBECTL_CODE_COMMAND}"


def plan_page(helper: Helper, plan_id: str, form_token: str | None, need_code: bool, error: str = "") -> bytes | None:
    data = helper.store.read()
    p = data["plans"].get(plan_id)
    if p is None:
        return None
    inst = data.get("installed")
    body = f"<p><strong>{E(plan_text(p, inst))}</strong></p><p class=note>State: {E(p['state'])}.</p>"
    if error:
        body += f"<p class=bad>{E(error)}</p>"
    if p.get("push_key"):
        body += ("<p>The developers push branches with this key. Add it to the repo on GitHub as a deploy key "
                 "with write access (Settings, Deploy keys), before or after approving:</p>"
                 f"<pre>{E(p['push_key'])}</pre>")
    for s in p["steps"]:
        body += f"<p class=note>{E(s['step'])}: {E(s['result'])}</p>"
        if s.get("detail"):
            body += f"<pre>{E(s['detail'])}</pre>"
    if p["state"] in (DONE, FAILED) and p.get("sign_in"):
        body += ("<p>Each Claude Code worker needs signing in once. On the machine that runs bento:</p><pre>"
                 + "\n".join(E(f"docker exec -it bento kubectl -n {helper.s.set_name} exec -it deploy/{n} -- claude auth login")
                             for n in p["sign_in"]) + "</pre>")
    if p["state"] == FAILED:
        body += "<p class=bad>This plan stopped. Ask in Chat for a new one.</p>"
    if p["state"] in (APPROVED, RUNNING):  # no form here, so a reload loses nothing typed
        return page(f"Plan {plan_id}", body + "<p>This page updates by itself.</p>", f"{PREFIX}/plans/{plan_id}")
    if p["state"] not in OPEN:
        return page(f"Plan {plan_id}", body)
    fields = ""
    if p["action"] in ("install_ergon", "change_repos") and not p["repos"]:
        fields += ("<label for=repos>GitHub repos, owner/name, comma-separated</label>"
                   "<input type=text id=repos name=repos required>")
    if p["action"] == "install_ergon":
        fields += (f"<label for=developers>Developers (0 to {helper.s.max_workers})</label>"
                   f"<input type=number id=developers name=developers min=0 max={helper.s.max_workers} "
                   f"value={int(p.get('developers') or 0)}>")
        if not p.get("engine"):
            box = helper.s.has_box_model
            state = helper.model_state() if box else ""
            if state == "no model yet":
                fields += ("<p class=bad>The room has no model yet. Give it one on kobo's first page, then reload "
                           "this page, or pick Claude Code.</p>")
            elif state == "not answering":
                fields += "<p class=bad>The box's model isn't answering right now.</p>"
            elif state == "key refused":
                fields += "<p class=bad>The box's model refused the helper's key. Pick Claude Code, or ask whoever runs the box.</p>"
            fields += ("<label>The workers run on</label>"
                       + (f"<p><input type=radio id=e-box name=engine value=box checked> <label for=e-box>the box's own "
                          f"model ({E(helper.s.model_id)})</label></p>" if box else "")
                       + f"<p><input type=radio id=e-claude name=engine value=claude{'' if box else ' checked'}> "
                         "<label for=e-claude>Claude Code, on your own Claude login (each worker signs in once)</label></p>")
    if p["action"] in ("install_ergon", "add_developers", "change_repos"):
        req = " required" if p["action"] == "install_ergon" else ""
        fields += ("<label for=token>GitHub token of the account the reviewers post as: classic with repo scope "
                   "(fine-grained works only for an organization's repos the account is a member of)"
                   + ("" if req else ", if it changed") + "</label>"
                   f"<input type=password id=token name=github_token autocomplete=off{req}>"
                   "<p class=note>ergon and its reviewers use this token; developers never get it. Its account posts the reviews. GitHub lets nobody approve their own pull "
                   "request, so on ones that account opened, the verdict is a comment. For real approvals, use a "
                   "second account's token.</p>"
                   "<p class=note>Entered here only, never in chat. It goes to the set's Secret" + (" through sero" if helper.s.sero_url else "") + ", and is never written to disk.</p>")
    if p["action"] == "remove_ergon":
        fields += ("<p><input type=checkbox id=del name=delete_data value=1> <label for=del>Also delete ergon's data: "
                   "its volume and the Secrets it made, including the GitHub token and the push key, "
                   "and the helper's own copies, so the next install makes a new push key"
                   + (", and their values in sero" if helper.s.sero_url else "") + "</label></p>")
    if need_code:
        fields += ("<label for=code>One-time code, from the helper's log</label>"
                   "<input type=text id=code name=code autocomplete=off required>"
                   "<p class=note>To read it, run this on the machine that runs bento:</p>"
                   f"<pre>{E(CODE_COMMAND)}</pre>"
                   "<p class=note>If the helper runs in a cluster of your own, not in bento:</p>"
                   f"<pre>{E(KUBECTL_CODE_COMMAND)}</pre>")
    body += (f"<form method=post action='{PREFIX}/plans/{E(plan_id)}/approve'>{fields}"
             + (f"<input type=hidden name=form_token value='{E(form_token)}'>" if form_token else "")
             + "<button type=submit>Approve</button></form>")
    return page(f"Plan {plan_id}", body)


# -- the HTTP server -----------------------------------------------------------------------

def parse_listen(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise ValueError(f"--listen wants HOST:PORT, not {value!r}")
    return host.strip("[]"), int(port)


class Code:
    """The one-time approval code on a box with no sign-in. A new one is logged after each use and
    after MAX_WRONG wrong tries, so guessing gets a handful of tries per code."""

    MAX_WRONG = 5

    def __init__(self) -> None:
        self.value = ""
        self.wrong = 0
        self.lock = threading.Lock()
        self.rotate()

    def rotate(self) -> None:
        self.value = "-".join(secrets.token_hex(2) for _ in range(3))
        self.wrong = 0
        # The operator reads it from the log; it's useless once used.
        log.warning("ergon setup: the one-time code to approve a plan on the page is %s", self.value)

    def take(self, given: str) -> bool:
        with self.lock:
            ok = bool(given) and hmac.compare_digest(given.strip().encode(), self.value.encode())
            if ok:
                self.rotate()
            else:
                self.wrong += 1
                if self.wrong >= self.MAX_WRONG:
                    log.warning("ergon setup: %d wrong codes; the old one no longer works", self.wrong)
                    self.rotate()
            return ok


def make_server(helper: Helper, host: str, port: int, token: str | None,
                signin: SignIn | None = None) -> ThreadingHTTPServer:
    if host not in LOOPBACK_HOSTS and not token and signin is None:
        raise ValueError(f"ergon setup serve listens on {host}, off loopback, so it needs a token in {TOKEN_ENV} "
                         "or a sign-in (ERGON_SETUP_OIDC_ISSUER)")
    code = Code() if signin is None else None
    form_key = secrets.token_bytes(32)
    origin = urllib.parse.urlsplit(helper.s.public_url)
    own_origin = f"{origin.scheme}://{origin.netloc}"

    def form_token(who: str, plan_id: str) -> str:
        return hmac.new(form_key, f"{who}\0{plan_id}".encode(), hashlib.sha256).hexdigest()

    class H(BaseHTTPRequestHandler):
        server_version = "ergon-setup"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log.debug("%s %s", self.address_string(), format % args)

        def _send(self, status: int, body: Any = None, headers: tuple | list = (),
                  html_body: bytes | None = None) -> None:
            if html_body is not None:
                data, ctype = html_body, "text/html; charset=utf-8"
            else:
                data, ctype = (b"" if body is None else json.dumps(body).encode()), "application/json"
            self.send_response(status)
            if data:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            # same-origin, not no-referrer: under no-referrer a browser sends "Origin: null" on the
            # approve form's POST (Fetch spec), and the origin check below would refuse every person.
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where: str, cookies: tuple | list = ()) -> None:
            self._send(302, None, [("Location", where), *(("Set-Cookie", c) for c in cookies)])

        def _person(self) -> str | None:
            """The signed-in person on the page, or "operator" on a box with no sign-in."""
            if signin is None:
                return "operator"
            return signin.session_email(self.headers.get("Cookie"))

        def _bearer(self) -> str | None:
            """Who calls the MCP tools; None once a refusal is sent."""
            got = self.headers.get("Authorization", "")
            if token and got and hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                return "chat"
            scheme, _, value = got.partition(" ")
            if signin is not None and scheme.lower() == "bearer" and value:
                try:
                    return signin.check_bearer(value.strip())
                except SignInError as e:
                    log.info("refused a bearer token: %s", e)
                except (ProviderError, urllib.error.URLError, OSError, ValueError, KeyError) as e:
                    log.warning("can't check a bearer token: %s", e)
                    self._send(503, {"error": "the sign-in provider can't be reached"})
                    return None
            if not token and signin is None:
                # The peer address as well as the Host header: a port-forward or proxy can bring a
                # far caller to a loopback listener, but not from a loopback address.
                host_header = self.headers.get("Host") or ""
                peer = ipaddress.ip_address(self.client_address[0].removeprefix("::ffff:"))
                if peer.is_loopback and \
                        (urllib.parse.urlsplit("//" + host_header).hostname or "") in LOOPBACK_HOSTS \
                        and not self.headers.get("Origin"):
                    return "operator"
            self._send(401, {"error": "a valid bearer token is required"}, [("WWW-Authenticate", "Bearer")])
            return None

        def _auth(self, path: str, query: str) -> None:
            assert signin is not None
            try:
                if path == LOGIN_PATH:
                    nxt = urllib.parse.parse_qs(query).get("next", [PREFIX])[0]
                    if not nxt.startswith(PREFIX):
                        nxt = PREFIX
                    where, cookie = signin.login(nxt)
                    return self._redirect(where, [cookie])
                if path == CALLBACK_PATH:
                    _, nxt, cookies = signin.callback(urllib.parse.parse_qs(query), self.headers.get("Cookie"))
                    return self._redirect(nxt if nxt.startswith(PREFIX) else PREFIX, cookies)
                where, cookie = signin.logout()
                return self._redirect(where, [cookie])
            except SignInError as e:
                log.info("sign-in refused: %s", e)
                return self._send(400, html_body=page("Sign-in failed", f"<p>{E(str(e))}</p>"))
            except (ProviderError, urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.warning("sign-in: the provider didn't answer: %s", e)
                return self._send(503, html_body=page("Sign-in", "<p>The sign-in provider can't be reached.</p>"))

        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlsplit(self.path)
            path = url.path.rstrip("/") or "/"
            if path == f"{PREFIX}/healthz":
                return self._send(200, {"ok": True})
            if path == "/work":
                return self._redirect(PREFIX)
            if signin is not None and path in AUTH_PATHS:
                return self._auth(path, url.query)
            if path == f"{PREFIX}/mcp":
                return self._send(405, {"error": "POST JSON-RPC to /work/setup/mcp"})
            if path != PREFIX and not path.startswith(f"{PREFIX}/plans/"):
                return self._send(404, {"error": "not found"})
            who = self._person()
            if who is None:
                return self._redirect(f"{LOGIN_PATH}?{urllib.parse.urlencode({'next': path})}")
            if path == PREFIX:
                return self._send(200, html_body=home_page(helper, who))
            pid = path.removeprefix(f"{PREFIX}/plans/")
            body = plan_page(helper, pid, form_token(who, pid) if signin else None, code is not None)
            return self._send(200, html_body=body) if body else self._send(404, html_body=page("No such plan", ""))

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path.rstrip("/")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > BODY_MAX:
                return self._send(413 if n > BODY_MAX else 400, {"error": "a body is required"})
            if path == f"{PREFIX}/mcp":
                by = self._bearer()
                if by is None:
                    return None
                try:
                    msg = json.loads(self.rfile.read(n))
                except ValueError:
                    return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                if isinstance(msg, list):
                    replies = [r for r in (handle_rpc(helper, m, by) for m in msg) if r is not None]
                    return self._send(200, replies) if replies else self._send(202)
                reply = handle_rpc(helper, msg, by)
                return self._send(202) if reply is None else self._send(200, reply)
            if not (path.startswith(f"{PREFIX}/plans/") and path.endswith("/approve")):
                return self._send(404, {"error": "not found"})
            pid = path.removeprefix(f"{PREFIX}/plans/").removesuffix("/approve")
            # A form from this origin only. A browser sends Origin or Sec-Fetch-Site on every form POST,
            # so a request with neither isn't a browser on this page.
            origin_h, site = self.headers.get("Origin"), self.headers.get("Sec-Fetch-Site")
            if not (origin_h == own_origin or (origin_h is None and site == "same-origin")):
                return self._send(403, html_body=page("Refused", "<p>That form didn't come from this page.</p>"))
            form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode(errors="replace")).items()}
            who = self._person()
            if who is None:
                return self._send(401, html_body=page("Sign in first", f"<p><a href='{LOGIN_PATH}'>Sign in</a>.</p>"))
            if signin is not None and not hmac.compare_digest(form.get("form_token", ""), form_token(who, pid)):
                return self._send(403, html_body=page("Refused", "<p>That form is stale; open the plan again.</p>"))
            if code is not None and not code.take(form.get("code", "")):
                body = plan_page(helper, pid, None, True, "That one-time code is wrong or used; the log shows a new one.")
                return self._send(403, html_body=body or page("No such plan", ""))
            try:
                helper.approve(pid, who, repos=form.get("repos"), developers=form.get("developers"),
                               engine=form.get("engine"), github_token=form.get("github_token", ""),
                               delete_data=form.get("delete_data") == "1")
            except SetupError as e:
                used = ". Your one-time code is used up; the log shows a new one" if code is not None else ""
                body = plan_page(helper, pid, form_token(who, pid) if signin else None, code is not None, f"{e}{used}.")
                return self._send(400, html_body=body or page("No such plan", ""))
            return self._redirect(f"{PREFIX}/plans/{pid}")

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    return Server((host, port), H)


def signin_from(env: Mapping[str, str] | None = None) -> SignIn | None:
    """The page's sign-in, from ERGON_SETUP_OIDC_* (the same Dex client as ergon serve)."""
    import os

    from .signin import DEFAULT_CLIENT_ID

    e = os.environ if env is None else env
    issuer = e.get("ERGON_SETUP_OIDC_ISSUER")
    if not issuer:
        return None
    secret_file = e.get("ERGON_SETUP_OIDC_SECRET_FILE") or ""
    session_key = e.get("ERGON_SETUP_SESSION_KEY") or ""
    public = e.get("ERGON_SETUP_PUBLIC_URL") or ""
    if not (secret_file and session_key and public):
        raise ValueError("ERGON_SETUP_OIDC_ISSUER is set, so ergon setup serve also needs ERGON_SETUP_OIDC_SECRET_FILE, "
                         "ERGON_SETUP_SESSION_KEY and ERGON_SETUP_PUBLIC_URL")
    from pathlib import Path

    client_id = e.get("ERGON_SETUP_OIDC_CLIENT_ID") or DEFAULT_CLIENT_ID
    audiences = tuple(a.strip() for a in (e.get("ERGON_SETUP_OIDC_AUDIENCES") or client_id).split(",") if a.strip())
    return SignIn(issuer=issuer, client_id=client_id, client_secret=Path(secret_file).read_text().strip(),
                  session_key=session_key.encode(), public_url=public, audiences=audiences,
                  internal_url=e.get("ERGON_SETUP_OIDC_INTERNAL_URL") or None, callback_path=CALLBACK_PATH,
                  cookie_part="ergon-setup", session_aud="ergon-setup")
