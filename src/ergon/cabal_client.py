"""A small HTTP client for cabal, shared by the primus's ledger and `ergon serve` (ergon issue 49).

Stdlib only, because ergon's unit CI installs no dependencies and ergon takes no `mcp` or `httpx`
dependency of its own (issue 4). The token is sent as a bearer and never appears in a log line or
an error message, and no path is logged here: the ledger's paths carry the run's root task id,
which it keeps out of every log (tests/test_ledger_mcp.py).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

#: The most of one cabal answer that is read; a reply past it fails as not JSON.
MAX_BODY = 8_000_000


class CabalError(Exception):
    """cabal refused, was unreachable, or answered something that isn't JSON. `status` is the HTTP
    status of a refusal, None otherwise."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Cabal:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def call(self, method: str, path: str, *, body: Any = None, headers: dict[str, str] | None = None,
             params: dict[str, Any] | None = None) -> Any:
        """One call; the decoded JSON. Raises CabalError carrying the status on a refusal."""
        if params:
            path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 -- the configured cabal URL
                return json.loads(resp.read(MAX_BODY))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = str(json.loads(exc.read(MAX_BODY)).get("detail", ""))
            except (ValueError, AttributeError):
                pass
            raise CabalError(f"cabal {method} {path}: HTTP {exc.code} {detail}".strip(), exc.code) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise CabalError(f"cabal unreachable: {exc.__class__.__name__}") from exc
        except ValueError as exc:
            raise CabalError("cabal answered something that is not JSON") from exc

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """A GET whose answer should be an object; anything else comes back as {}."""
        out = self.call("GET", path, params=params or None)
        return out if isinstance(out, dict) else {}
