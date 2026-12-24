"""signin.py and serve's sign-in doors, against a fake OIDC provider with its own RSA key."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from ergon import serve
from ergon.signin import CALLBACK_PATH, LOGIN_PATH, ProviderError, SignIn, SignInError, safe_next, signin_from

ISSUER = "https://box.example/dex"
NOW = 1_800_000_000
SESSION_KEY = b"k" * 32


class FakeDex:
    """Discovery, a JWKS and a token endpoint, through SignIn's `fetch`."""

    def __init__(self) -> None:
        self.key = RSAKey.generate_key(2048, parameters={"kid": "one"})
        self.fetched: list[str] = []
        self.exchanged: list[dict[str, str]] = []
        self.id_claims: dict = {}

    def jwks(self) -> dict:
        return KeySet([self.key]).as_dict(private=False)

    def token(self, key: RSAKey | None = None, alg: str = "RS256", **claims) -> str:
        base = {"iss": ISSUER, "aud": "open-webui", "sub": "s1", "email": "Admin@Example.com",
                "email_verified": True, "iat": NOW, "exp": NOW + 3600}
        k = key or self.key
        return jwt.encode({"alg": alg, "kid": k.kid}, {**base, **claims}, k, algorithms=[alg])

    def fetch(self, url: str, body: bytes | None, headers: dict) -> dict:
        self.fetched.append(url)
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": ISSUER, "jwks_uri": ISSUER + "/keys", "authorization_endpoint": ISSUER + "/auth",
                    "token_endpoint": ISSUER + "/token", "end_session_endpoint": ISSUER + "/logout"}
        if url.endswith("/keys"):
            return self.jwks()
        if url.endswith("/token"):
            self.exchanged.append(dict(urllib.parse.parse_qsl(body.decode())) | {"auth": headers.get("Authorization", "")})
            return {"id_token": self.token(**self.id_claims), "access_token": "x"}
        raise AssertionError(url)


@pytest.fixture
def dex():
    return FakeDex()


def make(dex, **kw) -> SignIn:
    args = dict(issuer=ISSUER, client_id="ergon", client_secret="not-a-real-secret", session_key=SESSION_KEY,
                public_url="https://box.example/work", audiences=("ergon", "open-webui"), fetch=dex.fetch,
                clock=lambda: NOW)
    return SignIn(**(args | kw))


# -- bearer tokens ---------------------------------------------------------------------------

def test_a_provider_token_for_an_accepted_audience_names_its_person(dex):
    assert make(dex).check_bearer(dex.token()) == "admin@example.com"


@pytest.mark.parametrize("claims, why", [
    ({"aud": "kobo"}, "claims"),
    ({"iss": "https://other.example/dex"}, "claims"),
    ({"exp": NOW - 120}, "claims"),
    ({"email": None}, "no email"),
    ({"email_verified": False}, "isn't verified"),
    ({"email_verified": "false"}, "isn't verified"),
    ({"email_verified": "true"}, "isn't verified"),
    ({"email_verified": 0}, "isn't verified"),
])
def test_a_provider_token_with_the_wrong_claims_is_refused(dex, claims, why):
    with pytest.raises(SignInError, match=why):
        make(dex).check_bearer(dex.token(**claims))


def test_a_token_signed_by_another_key_or_with_a_shared_secret_is_refused(dex):
    stranger = RSAKey.generate_key(2048, parameters={"kid": "one"})
    s = make(dex)
    with pytest.raises(SignInError, match="signature"):
        s.check_bearer(dex.token(key=stranger))
    from joserfc.jwk import OctKey
    hs = jwt.encode({"alg": "HS256"}, {"iss": ISSUER, "aud": "ergon", "email": "a@b.c", "exp": NOW + 60},
                    OctKey.import_key(b"x" * 32), algorithms=["HS256"])
    with pytest.raises(SignInError, match="signature"):
        s.check_bearer(hs)
    with pytest.raises(SignInError):
        s.check_bearer("not.a.jwt")


def test_a_new_signing_key_is_fetched_once_and_a_stranger_cant_force_refetches(dex):
    s = make(dex)
    s.check_bearer(dex.token())
    n = dex.fetched.count(ISSUER + "/keys")
    dex.key = RSAKey.generate_key(2048, parameters={"kid": "two"})  # the provider rotates
    s._keys_at = NOW - 3600  # the cache is old enough to refresh
    assert s.check_bearer(dex.token()) == "admin@example.com"
    assert dex.fetched.count(ISSUER + "/keys") == n + 1
    stranger = RSAKey.generate_key(2048, parameters={"kid": "three"})
    for _ in range(3):
        with pytest.raises(SignInError):
            s.check_bearer(dex.token(key=stranger))
    assert dex.fetched.count(ISSUER + "/keys") == n + 1  # refetched at most once a minute


def test_the_internal_url_is_used_for_fetches_and_the_issuer_for_the_check(dex):
    s = make(dex, internal_url="http://dex.bento.svc:5556/dex")
    seen: list[str] = []
    s.fetch = lambda url, body, headers: (seen.append(url), dex.fetch(url.replace("http://dex.bento.svc:5556/dex", ISSUER), body, headers))[1]
    assert s.check_bearer(dex.token()) == "admin@example.com"
    assert seen and all(u.startswith("http://dex.bento.svc:5556/dex/") for u in seen)


def test_a_provider_whose_keys_cant_be_read_is_a_provider_error_not_a_bad_token(dex):
    from ergon.signin import ProviderError
    s = make(dex)
    good = dex.fetch
    s.fetch = lambda url, body, headers: {"keys": "not a list"} if url.endswith("/keys") else good(url, body, headers)
    with pytest.raises(ProviderError):
        s.check_bearer(dex.token())


def test_a_provider_naming_another_issuer_is_a_provider_error(dex):
    from ergon.signin import ProviderError
    s = make(dex, issuer="https://elsewhere.example/dex")
    with pytest.raises(ProviderError, match="issuer"):
        s.discovery()


# -- the page's sign-in ----------------------------------------------------------------------

def cookies_of(set_cookies: list[str]) -> str:
    return "; ".join(c.split(";")[0] for c in set_cookies)


def test_the_page_sign_in_round_trip_sets_a_session(dex):
    s = make(dex)
    where, memo = s.login("/work?set=fates")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))
    assert where.startswith(ISSUER + "/auth?")
    assert q["client_id"] == "ergon" and q["redirect_uri"] == "https://box.example" + CALLBACK_PATH
    assert q["code_challenge_method"] == "S256"
    assert memo.startswith("__Host-ergon-signin=") and "Secure" in memo and "HttpOnly" in memo
    dex.id_claims = {"aud": "ergon", "nonce": q["nonce"]}
    email, nxt, set_cookies = s.callback({"code": ["c1"], "state": [q["state"]]}, cookies_of([memo]))
    assert (email, nxt) == ("admin@example.com", "/work?set=fates")
    sent = dex.exchanged[-1]
    verifier = sent["code_verifier"]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == q["code_challenge"]
    assert sent["auth"].startswith("Basic ") and "not-a-real-secret" not in sent["auth"]
    assert s.session_email(cookies_of(set_cookies)) == "admin@example.com"


@pytest.mark.parametrize("bad", ["state", "nonce", "aud", "no-memo"])
def test_a_callback_that_doesnt_match_its_sign_in_is_refused(dex, bad):
    s = make(dex)
    where, memo = s.login("/work")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))
    dex.id_claims = {"aud": "open-webui" if bad == "aud" else "ergon",
                     "nonce": "other" if bad == "nonce" else q["nonce"]}
    state = "other" if bad == "state" else q["state"]
    with pytest.raises(SignInError):
        s.callback({"code": ["c1"], "state": [state]}, None if bad == "no-memo" else cookies_of([memo]))


def test_a_login_never_sends_the_browser_off_the_page(dex):
    s = make(dex)
    for nxt in ("https://evil.example/", "//evil.example/work", "/elsewhere", "/workshop", "/work-other"):
        where, memo = s.login(nxt)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))
        dex.id_claims = {"aud": "ergon", "nonce": q["nonce"]}
        _, back, _ = s.callback({"code": ["c"], "state": [q["state"]]}, cookies_of([memo]))
        assert back == "/work"


@pytest.mark.parametrize("nxt", [
    "/work/../x", "/work/%2e%2e/x", "/work/%2E%2E", "/work/./x", "/work/..",
    "/work?\r\nSet-Cookie: x=y", "/work/\nX: y", "/work?a b", "/work/\\evil.example", "/work?\u20ac", "/work\x00",
    "/work/..#a", "/work/%2e%2e#x", "/work#frag", "/work?x=1#y",
])
def test_a_next_that_could_leave_the_page_or_add_a_header_is_the_work_page(dex, nxt):
    s = make(dex)
    where, memo = s.login(nxt)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))
    dex.id_claims = {"aud": "ergon", "nonce": q["nonce"]}
    _, back, _ = s.callback({"code": ["c"], "state": [q["state"]]}, cookies_of([memo]))
    assert back == "/work"


def test_a_next_under_the_work_page_is_kept():
    for nxt in ("/work", "/work/", "/work/runs", "/work?set=fates&q=a%20b", "/work/runs?x=1"):
        assert safe_next(nxt) == nxt
    assert safe_next(None) == "/work"


@pytest.mark.parametrize("where", ["state", "nonce"])
def test_a_non_ascii_state_or_nonce_is_a_refusal_not_a_crash(dex, where):
    s = make(dex)
    url, memo = s.login("/work")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    dex.id_claims = {"aud": "ergon", "nonce": "\u00e9" if where == "nonce" else q["nonce"]}
    with pytest.raises(SignInError):
        s.callback({"code": ["c"], "state": ["\u00e9" if where == "state" else q["state"]]}, cookies_of([memo]))


@pytest.mark.parametrize("meta", [
    {"issuer": None}, {"issuer": 5}, {"jwks_uri": None}, {"token_endpoint": 7},
    {"authorization_endpoint": ["x"]}, {"end_session_endpoint": 1},
])
def test_a_discovery_document_of_the_wrong_shape_is_a_provider_error(dex, meta):
    s = make(dex)
    good = dex.fetch

    def fetch(url, body, headers):
        got = good(url, body, headers)
        return got | meta if url.endswith("/openid-configuration") else got
    s.fetch = fetch
    with pytest.raises(ProviderError):
        s.discovery()


@pytest.mark.parametrize("claims", [
    {"exp": "9999999999"}, {"aud": [1]}, {"iss": ["x"]}, {"exp": None}, {"aud": None}, {"nbf": 10**10},
])
def test_a_claim_of_the_wrong_type_is_a_refusal_not_a_crash(dex, claims):
    with pytest.raises(SignInError):
        make(dex).check_bearer(dex.token(**claims))


def _raw(header, payload):
    b = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{b(header)}.{b(payload)}.AAAA"


@pytest.mark.parametrize("token", [_raw({"alg": 1}, {}), _raw({"alg": "none"}, {}), "..", "abc",
                                   "eyJhbGciOiJSUzI1NiJ9.bm90anNvbg.AAAA"])
def test_a_malformed_token_is_a_refusal_not_a_crash(dex, token):
    with pytest.raises(SignInError):
        make(dex).check_bearer(token)


def test_a_provider_with_no_keys_is_a_provider_error(dex):
    s = make(dex)
    good = dex.fetch
    s.fetch = lambda url, body, headers: {"keys": []} if url.endswith("/keys") else good(url, body, headers)
    with pytest.raises(ProviderError):
        s.check_bearer(dex.token())


@pytest.mark.parametrize("fault, raises", [
    (urllib.error.HTTPError("u", 400, "invalid_grant", {}, None), SignInError),
    (urllib.error.HTTPError("u", 502, "bad gateway", {}, None), ProviderError),
    (urllib.error.URLError("refused"), ProviderError),
    (TimeoutError("timed out"), ProviderError),
    (ValueError("not json"), ProviderError),
])
def test_a_refused_code_is_a_sign_in_error_and_a_provider_fault_is_a_provider_error(dex, fault, raises):
    s = make(dex)
    good = dex.fetch

    def fetch(url, body, headers):
        if url.endswith("/token"):
            raise fault
        return good(url, body, headers)
    s.fetch = fetch
    url, memo = s.login("/work")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    with pytest.raises(raises):
        s.callback({"code": ["c"], "state": [q["state"]]}, cookies_of([memo]))


def test_a_session_cookie_is_ergons_own_and_runs_out(dex):
    s = make(dex)
    where, memo = s.login("/work")
    # the sign-in memo is signed with the same key, but isn't a session
    assert s.session_email(cookies_of([memo]).replace("signin", "session")) is None
    # a provider token in the cookie isn't a session either
    assert s.session_email(f"__Host-ergon-session={dex.token()}") is None
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))
    dex.id_claims = {"aud": "ergon", "nonce": q["nonce"]}
    _, _, set_cookies = s.callback({"code": ["c"], "state": [q["state"]]}, cookies_of([memo]))
    later = make(dex, clock=lambda: NOW + 8 * 3600 + 1)
    assert later.session_email(cookies_of(set_cookies)) is None
    assert make(dex, session_key=b"z" * 32).session_email(cookies_of(set_cookies)) is None


def test_over_plain_http_the_cookies_drop_the_host_prefix(dex):
    _, memo = make(dex, public_url="http://127.0.0.1:8787/work").login("/work")
    assert memo.startswith("ergon-signin=") and "Secure" not in memo


def test_the_environment_names_the_sign_in():
    assert signin_from({}) is None
    with pytest.raises(ValueError, match="ERGON_SERVE_SESSION_KEY"):
        signin_from({"ERGON_SERVE_OIDC_ISSUER": ISSUER, "ERGON_SERVE_OIDC_CLIENT_SECRET": "x",
                     "ERGON_SERVE_PUBLIC_URL": "https://box.example/work"})
    s = signin_from({"ERGON_SERVE_OIDC_ISSUER": ISSUER + "/", "ERGON_SERVE_OIDC_CLIENT_SECRET": "x",
                     "ERGON_SERVE_PUBLIC_URL": "https://box.example/work", "ERGON_SERVE_SESSION_KEY": "k" * 32,
                     "ERGON_SERVE_OIDC_AUDIENCES": "ergon, open-webui"})
    assert (s.issuer, s.client_id, s.audiences) == (ISSUER, "ergon", ("ergon", "open-webui"))
    with pytest.raises(ValueError, match="32 bytes"):
        signin_from({"ERGON_SERVE_OIDC_ISSUER": ISSUER, "ERGON_SERVE_OIDC_CLIENT_SECRET": "x",
                     "ERGON_SERVE_PUBLIC_URL": "https://box.example/work", "ERGON_SERVE_SESSION_KEY": "short"})


# -- serve's doors ---------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None, r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None, e.headers


@pytest.fixture
def served(tmp_path, dex, monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(serve, "build", lambda housed, github, only: {"sets": [], "only": only})

    def handle(housed, github, msg, by="operator"):
        seen.append((msg.get("method"), by))
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
    monkeypatch.setattr(serve, "handle_rpc", handle)
    srv = serve.make_server([], None, "127.0.0.1", 0, "op-token", make(dex))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    srv.shutdown()
    srv.server_close()


def test_chat_with_a_provider_token_is_recorded_as_its_person(served, dex):
    base, seen = served
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for path in ("/mcp", "/work/mcp"):
        assert http(base + path, ping, {"Authorization": f"Bearer {dex.token()}"})[0] == 200
    assert http(base + "/work/mcp", ping, {"Authorization": "Bearer op-token"})[0] == 200
    assert seen == [("ping", "admin@example.com")] * 2 + [("ping", "operator")]
    code, _, headers = http(base + "/work/mcp", ping, {"Authorization": f"Bearer {dex.token(aud='kobo')}"})
    assert code == 401 and "invalid_token" in headers["WWW-Authenticate"]
    assert http(base + "/work/mcp", ping)[0] == 401


def test_a_browser_without_a_session_is_sent_to_sign_in_and_a_session_reads(served, dex):
    base, _ = served
    code, _, headers = http(base + "/work?set=fates", headers={"Accept": "text/html"})
    assert code == 302 and headers["Location"] == LOGIN_PATH + "?next=%2Fwork%3Fset%3Dfates"
    assert headers["Content-Security-Policy"].startswith("default-src 'none'") and headers["Cache-Control"] == "no-store"
    for accept in ({}, {"Accept": "text/html"}):  # the JSON door never redirects, a browser included
        code, body, headers = http(base + "/work/api", headers=accept)
        assert code == 401 and headers["Content-Type"] == "application/json" and "error" in body
    code, _, headers = http(base + LOGIN_PATH + "?next=/work")
    assert code == 302 and headers["Location"].startswith(ISSUER + "/auth?")
    memo = headers["Set-Cookie"]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(headers["Location"]).query))
    dex.id_claims = {"aud": "ergon", "nonce": q["nonce"]}
    code, _, headers = http(f"{base}{CALLBACK_PATH}?code=c&state={q['state']}", headers={"Cookie": cookies_of([memo])})
    assert code == 302 and headers["Location"] == "/work"
    session = cookies_of(headers.get_all("Set-Cookie"))
    code, body, _ = http(base + "/work/api?set=fates", headers={"Cookie": session})
    assert code == 200 and body["only"] == "fates"


def test_a_session_cookie_cant_post_to_mcp(served, dex):
    base, seen = served
    s = make(dex)
    session = "__Host-ergon-session=" + s._sign({"aud": "ergon-serve", "typ": "session", "sub": "a@b.c"}, 600)
    assert http(base + "/work/api", headers={"Cookie": session})[0] == 200
    assert http(base + "/work/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Cookie": session})[0] == 401
    assert seen == []


@pytest.mark.parametrize("bad", ["key set", "not an object", "another issuer"])
def test_a_provider_that_cant_be_read_is_a_503_not_a_401(tmp_path, dex, monkeypatch, bad):
    from ergon import signin as signin_mod
    s = make(dex, **({"issuer": "https://elsewhere.example/dex"} if bad == "another issuer" else {}))
    good = dex.fetch

    def fetch(url, body, headers):
        if url.endswith("/keys") and bad == "key set":
            return {"keys": "not a list"}
        if url.endswith("/keys") and bad == "not an object":
            raise signin_mod.ProviderError(f"{url} didn't answer with a JSON object")  # as _fetch_json does
        return good(url.replace("https://elsewhere.example/dex", ISSUER), body, headers)
    s.fetch = fetch
    srv = serve.make_server([], None, "127.0.0.1", 0, None, s)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, _, _ = http(f"http://127.0.0.1:{srv.server_address[1]}/work/api", headers={"Authorization": f"Bearer {dex.token()}"})
        assert code == 503
    finally:
        srv.shutdown()
        srv.server_close()


def test_fetch_json_calls_a_non_object_a_provider_error(monkeypatch):
    from ergon import signin as signin_mod

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"[1, 2]"
    monkeypatch.setattr(signin_mod.urllib.request, "urlopen", lambda *a, **k: R())
    with pytest.raises(signin_mod.ProviderError, match="JSON object"):
        signin_mod._fetch_json("https://box.example/dex/keys", None, {})


def test_a_header_value_holding_cr_or_lf_is_never_sent(served, monkeypatch):
    base, _ = served
    monkeypatch.setattr(SignIn, "login", lambda self, nxt: ("/work\r\nSet-Cookie: x=y", "c=1"))
    code, body, headers = http(base + LOGIN_PATH)
    assert code == 500 and headers.get("Set-Cookie") is None and headers.get("Location") is None


def test_plain_loopback_ignores_an_authorization_header(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "build", lambda housed, github, only: {"sets": [], "only": only})
    srv = serve.make_server([], None, "127.0.0.1", 0, None, None)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, _, _ = http(f"http://127.0.0.1:{srv.server_address[1]}/work", headers={"Authorization": "Bearer x"})
        assert code == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_failed_callback_is_a_400_that_names_no_token(served):
    base, _ = served
    code, body, _ = http(f"{base}{CALLBACK_PATH}?code=c&state=s")
    assert code == 400 and "sign-in failed" in body["error"]


def test_off_loopback_a_sign_in_alone_is_enough(dex):
    serve.check_listen("0.0.0.0", None, make(dex))
    with pytest.raises(ValueError, match="sign-in"):
        serve.check_listen("0.0.0.0", None, None)


def test_a_write_is_told_who_asked(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setitem(serve._FUNCS, "cancel", lambda housed, github, key, by="operator": calls.append(by) or {})
    monkeypatch.setitem(serve._FUNCS, "list_work", lambda housed, github, **kw: calls.append(kw) or {})
    serve.call_tool([], None, "cancel", {"key": "t1"}, by="admin@example.com")
    serve.call_tool([], None, "list_work", {}, by="admin@example.com")
    assert calls == ["admin@example.com", {}]


@pytest.mark.parametrize("jwks", [ISSUER + "ter/keys", "https://elsewhere.example/keys"])
def test_with_an_internal_url_an_endpoint_outside_the_issuer_is_refused(dex, jwks):
    from ergon.signin import ProviderError
    s = make(dex, internal_url="http://dex.bento.svc:5556/dex")
    seen: list[str] = []

    def fetch(url, body, headers):
        seen.append(url)
        got = dex.fetch(url.replace("http://dex.bento.svc:5556/dex", ISSUER), body, headers)
        return dict(got, jwks_uri=jwks) if url.endswith("/openid-configuration") else got
    s.fetch = fetch
    with pytest.raises(ProviderError, match="outside its issuer"):
        s.check_bearer(dex.token())
    assert not any("elsewhere" in u or "dexter" in u for u in seen)
