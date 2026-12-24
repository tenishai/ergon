"""Signing in to `ergon serve` through an OpenID Connect provider: bento's Dex (ergon issues 48
and 51; the sign-in design of 2026-12-23).

Two ways in. A provider token is checked against the provider's own keys (its JWKS), never a
shared secret; the page's session cookie is ergon's own, signed with ERGON_SERVE_SESSION_KEY:

- **A bearer token** the provider issued, on any request. Open WebUI forwards the signed-in
  person's Dex access token to an MCP server (its `system_oauth` connection), so chat arrives as
  `Authorization: Bearer <Dex token>` made out to Open WebUI's client. ergon accepts a token whose
  `aud` is one of `audiences`, and no other.
- **The Work page's own sign-in.** ergon is a client of the provider: a browser without a session
  is sent to the provider (authorization code with PKCE, a state and a nonce), comes back to
  `/work/auth/callback`, and gets ergon's own session cookie holding only the email. The provider
  keeps one session for all its clients, so someone signed in to kobo isn't asked again.

What is checked on every provider token: the signature (RS256 only) against a key in the JWKS,
`iss`, `aud`, `exp` (60 s of leeway), an `email`, and `email_verified`, true if present. The JWKS is cached and fetched again when a
token names a key it doesn't hold, at most once a minute.

In a cluster the provider's issuer is the box's outside address, which a pod may not reach (the
egress proxy refuses private addresses). `internal_url` then names the same provider as the pod
reaches it: discovery, the JWKS and the token exchange go there, while the browser's redirects
and the `iss` check keep the outside address. Every endpoint must then sit under the issuer: one
elsewhere is refused (ProviderError), since the pod can't reach it.

Nothing here decides what a signed-in person may do: for now anyone the provider signs in may do
anything (Rich, 2026-12-23), and `serve` records who asked.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Any

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet, OctKey

log = logging.getLogger(__name__)

LEEWAY_S = 60
JWKS_REFETCH_S = 60.0
SESSION_S = 8 * 3600
SIGNIN_S = 600  # from the redirect to the provider to its callback
FETCH_TIMEOUT_S = 10.0
LOGIN_PATH = "/work/auth/login"
CALLBACK_PATH = "/work/auth/callback"
LOGOUT_PATH = "/work/auth/logout"
AUTH_PATHS = frozenset({LOGIN_PATH, CALLBACK_PATH, LOGOUT_PATH})
# The audience and type of the two tokens ergon signs itself, so neither passes for the other.
SESSION_AUD, SESSION_TYP = "ergon-serve", "session"
SIGNIN_TYP = "signin"

ENV_ISSUER = "ERGON_SERVE_OIDC_ISSUER"
ENV_INTERNAL = "ERGON_SERVE_OIDC_INTERNAL_URL"
ENV_CLIENT_ID = "ERGON_SERVE_OIDC_CLIENT_ID"
ENV_CLIENT_SECRET = "ERGON_SERVE_OIDC_CLIENT_SECRET"
ENV_AUDIENCES = "ERGON_SERVE_OIDC_AUDIENCES"
ENV_PUBLIC_URL = "ERGON_SERVE_PUBLIC_URL"
ENV_SESSION_KEY = "ERGON_SERVE_SESSION_KEY"
DEFAULT_CLIENT_ID = "ergon"


class SignInError(Exception):
    """A token or a sign-in that doesn't check out. The message never holds a token."""


class ProviderError(Exception):
    """The provider answered with something that isn't discovery or a key set."""


Fetch = Callable[[str, "bytes | None", "dict[str, str]"], dict]


def _fetch_json(url: str, body: bytes | None, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **headers})
    # The default context reads SSL_CERT_FILE, which is how a pod trusts bento's private CA.
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S, context=ssl.create_default_context()) as r:
        got = json.loads(r.read() or b"{}")
    if not isinstance(got, dict):
        raise ProviderError(f"{url} didn't answer with a JSON object")
    return got


def safe_next(path: object) -> str:
    """`path` if it is the Work page or a path under it, else "/work". Printable ASCII only (no
    space, CR, LF, backslash or "#", so it can't add a header, be read as another host or hide a
    segment behind a fragment), and no dot segment in the path, encoded or not, so a browser can't
    resolve it out of /work."""
    if not isinstance(path, str) or not all("!" <= c <= "~" and c not in "\\#" for c in path):
        return "/work"
    p, _, _ = path.partition("?")
    segments = urllib.parse.unquote(p).split("/")
    if p != "/work" and not p.startswith("/work/") or "%" in p or any(s in (".", "..") for s in segments):
        return "/work"
    return path


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@dataclass
class SignIn:
    issuer: str
    client_id: str
    client_secret: str
    session_key: bytes
    public_url: str  # the Work page as a browser reaches it, e.g. https://box:8443/work
    audiences: tuple[str, ...]
    internal_url: str | None = None
    # Where on public_url's host the provider sends the browser back, the cookies' name part and
    # the audience of ergon's own session: `ergon setup serve` (/work/setup) differs from the
    # Work page in all three, so the two never take each other's sign-in or cookie.
    callback_path: str = CALLBACK_PATH
    cookie_part: str = "ergon"
    session_aud: str = SESSION_AUD
    fetch: Fetch = _fetch_json
    clock: Callable[[], float] = time.time
    _meta: dict[str, Any] | None = field(default=None, repr=False)
    _keys: KeySet | None = field(default=None, repr=False)
    _keys_at: float = field(default=float("-inf"), repr=False)

    def __post_init__(self) -> None:
        self.issuer = self.issuer.rstrip("/")
        self.public_url = self.public_url.rstrip("/")
        if self.internal_url:
            self.internal_url = self.internal_url.rstrip("/")
        if len(self.session_key) < 32:
            raise ValueError(f"{ENV_SESSION_KEY} must be at least 32 bytes")
        self._session = OctKey.import_key(self.session_key)

    # -- the provider ---------------------------------------------------------------------
    def _inside(self, url: str) -> str:
        """The provider's URL as this server reaches it. With an internal URL, every endpoint must
        sit under the issuer (the issuer itself, or the issuer and a "/"): one elsewhere can't be
        reached through it, and the pod has no other way to the provider."""
        if not self.internal_url:
            return url
        if url == self.issuer or url.startswith(self.issuer + "/"):
            return self.internal_url + url[len(self.issuer):]
        raise ProviderError("the provider names an endpoint outside its issuer, which "
                            "ERGON_SERVE_OIDC_INTERNAL_URL can't reach")

    def discovery(self) -> dict[str, Any]:
        if self._meta is None:
            meta = self.fetch(self._inside(self.issuer + "/.well-known/openid-configuration"), None, {})
            issuer = meta.get("issuer")
            if not isinstance(issuer, str) or issuer.rstrip("/") != self.issuer:
                raise ProviderError(f"the provider says its issuer is {issuer!r}, not {self.issuer!r}")
            for field in ("jwks_uri", "authorization_endpoint", "token_endpoint"):
                if not isinstance(meta.get(field), str):
                    raise ProviderError(f"the provider's discovery has no {field}")
            if not isinstance(meta.get("end_session_endpoint", ""), str):
                raise ProviderError("the provider's end_session_endpoint isn't a URL")
            self._meta = meta
        return self._meta

    def keys(self, refresh: bool = False) -> KeySet:
        now = self.clock()
        if self._keys is None or (refresh and now - self._keys_at >= JWKS_REFETCH_S):
            jwks = self.fetch(self._inside(self.discovery()["jwks_uri"]), None, {})
            try:
                self._keys, self._keys_at = KeySet.import_key_set(jwks), now
            except (JoseError, ValueError, KeyError, TypeError) as e:
                raise ProviderError(f"the provider's keys can't be read: {e.__class__.__name__}") from e
        return self._keys

    def _decode(self, token: str) -> dict[str, Any]:
        """The verified claims of a provider token, refetching the JWKS once for a new key. A
        provider that can't be read or answers with something that isn't discovery or a key set
        raises ProviderError from keys(), outside this check, so the caller can tell it from a
        bad token."""
        for refresh in (False, True):
            keys = self.keys(refresh)
            try:
                return dict(jwt.decode(token, keys, algorithms=["RS256"]).claims)
            except (JoseError, ValueError, KeyError) as e:
                if refresh:
                    raise SignInError(f"the token's signature doesn't check: {e.__class__.__name__}") from e
        raise AssertionError("unreachable")

    def _claims(self, claims: dict[str, Any], audiences: tuple[str, ...]) -> str:
        try:
            jwt.JWTClaimsRegistry(now=int(self.clock()), leeway=LEEWAY_S,
                                  iss={"essential": True, "value": self.issuer},
                                  aud={"essential": True, "values": list(audiences)},
                                  exp={"essential": True}).validate(claims)
        except JoseError as e:
            raise SignInError(f"the token's claims don't check: {e.__class__.__name__}: {e}") from e
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise SignInError("the token carries no email")
        if "email_verified" in claims and claims["email_verified"] is not True:
            raise SignInError("the token's email isn't verified")
        return email.lower()

    def check_bearer(self, token: str) -> str:
        """The email of the person a provider-issued bearer token was made out for."""
        return self._claims(self._decode(token), self.audiences)

    # -- ergon's own tokens ----------------------------------------------------------------
    def _sign(self, claims: dict[str, Any], ttl: int) -> str:
        now = int(self.clock())
        return jwt.encode({"alg": "HS256"}, {**claims, "iat": now, "exp": now + ttl}, self._session,
                          algorithms=["HS256"])

    def _own(self, value: str, typ: str) -> dict[str, Any] | None:
        try:
            claims = dict(jwt.decode(value, self._session, algorithms=["HS256"]).claims)
            jwt.JWTClaimsRegistry(now=int(self.clock()), exp={"essential": True},
                                  aud={"essential": True, "value": self.session_aud},
                                  typ={"essential": True, "value": typ}).validate(claims)
        except (JoseError, ValueError):
            return None
        return claims

    @property
    def secure(self) -> bool:
        return self.public_url.startswith("https://")

    def _cookie_name(self, what: str) -> str:
        # __Host- pins the cookie to this host and path /, and needs Secure, so only over https.
        return f"__Host-{self.cookie_part}-{what}" if self.secure else f"{self.cookie_part}-{what}"

    def _set_cookie(self, what: str, value: str, max_age: int) -> str:
        return (f"{self._cookie_name(what)}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
                + ("; Secure" if self.secure else ""))

    def _cookie(self, header: str | None, what: str) -> str | None:
        if not header:
            return None
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(header)
        except CookieError:
            return None
        got = jar.get(self._cookie_name(what))
        return got.value if got else None

    def session_email(self, cookie_header: str | None) -> str | None:
        value = self._cookie(cookie_header, "session")
        claims = self._own(value, SESSION_TYP) if value else None
        return str(claims["sub"]) if claims and claims.get("sub") else None

    # -- the page's sign-in ----------------------------------------------------------------
    def login(self, next_path: str) -> tuple[str, str]:
        """(where to send the browser, the Set-Cookie that remembers this sign-in)."""
        next_path = safe_next(next_path)
        state, nonce, verifier = (secrets.token_urlsafe(24) for _ in range(3))
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "scope": "openid email profile", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        memo = self._sign({"aud": self.session_aud, "typ": SIGNIN_TYP, "state": state, "nonce": nonce,
                           "verifier": verifier, "next": next_path}, SIGNIN_S)
        return f"{self.discovery()['authorization_endpoint']}?{query}", self._set_cookie("signin", memo, SIGNIN_S)

    @property
    def redirect_uri(self) -> str:
        # public_url with its own root ("/work", or "/work/setup") swapped for the callback, so a
        # proxy prefix in front of it is kept.
        root = self.callback_path.removesuffix("/auth/callback")
        return self.public_url.rstrip("/").removesuffix(root) + self.callback_path

    def callback(self, query: Mapping[str, list[str]], cookie_header: str | None) -> tuple[str, str, list[str]]:
        """(the email, where to send the browser next, the Set-Cookie headers) after the provider
        sends the browser back. Raises SignInError for anything that doesn't match."""
        if query.get("error"):
            raise SignInError(f"the provider refused the sign-in: {query['error'][0]}")
        memo_value = self._cookie(cookie_header, "signin")
        memo = self._own(memo_value, SIGNIN_TYP) if memo_value else None
        if memo is None:
            raise SignInError("no sign-in in progress in this browser, or it took too long; start again")
        if not secrets.compare_digest(str(memo["state"]).encode(), (query.get("state") or [""])[0].encode()):
            raise SignInError("the sign-in's state doesn't match")
        code = (query.get("code") or [""])[0]
        if not code:
            raise SignInError("the provider sent no code")
        body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code,
                                       "redirect_uri": self.redirect_uri, "code_verifier": memo["verifier"]}).encode()
        basic = base64.b64encode(f"{urllib.parse.quote(self.client_id)}:{urllib.parse.quote(self.client_secret)}"
                                 .encode()).decode()
        try:
            got = self.fetch(self._inside(self.discovery()["token_endpoint"]), body,
                             {"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"})
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:  # the provider refused the code: the person starts again
                raise SignInError(f"the provider refused the code: HTTP {e.code}") from e
            raise ProviderError(f"the code exchange failed: HTTP {e.code}") from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ProviderError(f"the code exchange failed: {e.__class__.__name__}") from e
        id_token = got.get("id_token")
        if not isinstance(id_token, str):
            raise SignInError("the provider returned no ID token")
        claims = self._decode(id_token)
        email = self._claims(claims, (self.client_id,))
        if not secrets.compare_digest(str(claims.get("nonce", "")).encode(), str(memo["nonce"]).encode()):
            raise SignInError("the ID token's nonce doesn't match this sign-in")
        session = self._sign({"aud": self.session_aud, "typ": SESSION_TYP, "sub": email}, SESSION_S)
        log.info("signed in %s at %s", email, self.public_url)
        return email, safe_next(memo.get("next")), [self._set_cookie("session", session, SESSION_S),
                                          self._set_cookie("signin", "", 0)]

    def logout(self) -> tuple[str, str]:
        """(where to send the browser, the Set-Cookie that ends ergon's session)."""
        end = self.discovery().get("end_session_endpoint")
        where = (f"{end}?{urllib.parse.urlencode({'post_logout_redirect_uri': self.public_url})}"
                 if end else self.public_url)
        return where, self._set_cookie("session", "", 0)


def signin_from(env: Mapping[str, str] | None = None, fetch: Fetch | None = None) -> SignIn | None:
    """The sign-in the environment names, or None when ERGON_SERVE_OIDC_ISSUER is unset."""
    e = os.environ if env is None else env
    issuer = e.get(ENV_ISSUER)
    if not issuer:
        return None
    missing = [n for n in (ENV_CLIENT_SECRET, ENV_PUBLIC_URL, ENV_SESSION_KEY) if not e.get(n)]
    if missing:
        raise ValueError(f"{ENV_ISSUER} is set, so ergon serve also needs {', '.join(missing)}")
    client_id = e.get(ENV_CLIENT_ID) or DEFAULT_CLIENT_ID
    audiences = tuple(a.strip() for a in (e.get(ENV_AUDIENCES) or client_id).split(",") if a.strip())
    kw: dict[str, Any] = {"fetch": fetch} if fetch else {}
    return SignIn(issuer=issuer, client_id=client_id, client_secret=e[ENV_CLIENT_SECRET],
                  session_key=e[ENV_SESSION_KEY].encode(), public_url=e[ENV_PUBLIC_URL],
                  audiences=audiences, internal_url=e.get(ENV_INTERNAL) or None, **kw)
