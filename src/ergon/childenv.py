"""Each child's environment is built from an allowlist, never inherited and then scrubbed.

A model API key in the operator's shell must not reach an agent unless the set gives that
agent a model, so the default is to pass nothing a child didn't ask for by prefix.
"""
from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

# What every child needs to run at all.
BASE = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ", "SSL_CERT_FILE")
PROXY = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
# Never passed through by prefix, even if a child's prefix matches; ergon sets them deliberately.
NEVER = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY")


def child_env(prefixes: Iterable[str], extra: Mapping[str, str] | None = None,
              parent: Mapping[str, str] | None = None) -> dict[str, str]:
    parent = os.environ if parent is None else parent
    prefixes = tuple(prefixes)
    env = {k: v for k, v in parent.items()
           if (k in BASE or k in PROXY or k.startswith(prefixes)) and k not in NEVER}
    env.update(extra or {})
    return env
