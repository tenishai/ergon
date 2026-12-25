"""Take token- and key-shaped text out of what ergon shows a person or a model."""
from __future__ import annotations

import re

_SECRETISH = re.compile(
    r"(gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?|(?<=://)[^/\s@]+(?=@)|(?i:bearer)\s+\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$))", re.S)


def scrub(text: str, known: tuple[str, ...] = ()) -> str:
    """`text` with anything token- or key-shaped, and any value in `known`, replaced by "[hidden]"."""
    for v in known:
        if v and len(v) >= 6:
            text = text.replace(v, "[hidden]")
    return _SECRETISH.sub("[hidden]", text)
