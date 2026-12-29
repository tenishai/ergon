"""The Work page: `GET /work` for a browser (issue 48). It renders what serve.build() returns, on the
server, for a reader who has never heard of ergon, cabal or the Fates.

In a bento box the page shares an origin with kobo, so a script slipped in through a PR title or an
agent's question could act in kobo as the reader. Three things stop that:
- every value goes through `_t`, which escapes it, and no value is ever put in a tag name, a style or
  a URL, except a PR link built here from a key that matches `PR_KEY`;
- the page has no script at all: a meta refresh keeps it current;
- `HEADERS` carries a Content-Security-Policy that allows nothing but this file's own stylesheet, by
  its hash, so a script that got past the escaping still wouldn't run.
"""
from __future__ import annotations

import base64
import hashlib
import html
import re
from datetime import UTC, datetime
from typing import Any

REFRESH_S = 15
LOGOUT = "/work/auth/logout"
PR_KEY = re.compile(r"([A-Za-z0-9-]+/(?!\.\.?#)[A-Za-z0-9._-]+)#([0-9]+)")
NOT_READY_S = 120  # how long an agent may take to come up before "Starting" stops being true

STYLE = """
:root{color-scheme:light dark;--bg:#fafaf8;--card:#fff;--ink:#1d1f21;--dim:#5f656b;--line:#dcdcd6;--ask:#9a4b00;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#16181a;--card:#1f2225;--ink:#e9e9e6;--dim:#a3a9af;--line:#363a3e;--ask:#f0a860;--bad:#ff9a90}}
*{box-sizing:border-box}
body{margin:0 auto;padding:1.5rem 1rem 3rem;max-width:60rem;background:var(--bg);color:var(--ink);font:1rem/1.5 system-ui,sans-serif}
h1{font-size:1.5rem;margin:0}
h2{font-size:1.2rem;margin:2.5rem 0 0;overflow-wrap:anywhere}
h3{font-size:1rem;margin:1.5rem 0 .5rem}
p{margin:.25rem 0}
a{color:inherit}
ul{list-style:none;margin:0;padding:0}
li{background:var(--card);border:1px solid var(--line);border-radius:.4rem;padding:.7rem .9rem;margin:0 0 .5rem;overflow-wrap:anywhere}
.ask li{border-left:.25rem solid var(--ask)}
.title{font-weight:600}
.dim{color:var(--dim);font-size:.9rem}
.bad{color:var(--bad)}
.wait{color:var(--ask);font-weight:600}
blockquote{margin:.5rem 0;padding-left:.75rem;border-left:.15rem solid var(--line);white-space:pre-wrap}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:.4rem .9rem .4rem 0;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:.9rem}
"""
_STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
# On every response, page or not: the JSON holds the same outside text, at the same address.
COMMON_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
    ("Vary", "Accept"),
]
HEADERS = [
    ("Content-Type", "text/html; charset=utf-8"),
    ("Content-Security-Policy", f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; "
                                "form-action 'none'; frame-ancestors 'none'"),
    *COMMON_HEADERS,
]
OTHER_HEADERS = [("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"), *COMMON_HEADERS]

GROUPS = (("needs_you", "Needs you", "Nothing needs you right now."),
          ("in_progress", "In progress", "Nothing is in progress."),
          ("done_today", "Done today", "Nothing finished yet today."))
SOURCES = {"cabal": "the list of work", "github": "pull request details from GitHub", "seats": "the agents' status",
           "plans": "the plans"}
SEAT_STATUS = {"Gone": "Stopped", "Pending": "Starting", "ContainerCreating": "Starting",
               "CrashLoopBackOff": "Keeps crashing", "ImagePullBackOff": "Can't download its image",
               "ErrImagePull": "Can't download its image"}
STEP_STATE = {"running": "reading now", "passed": "done", "pending": "not started", "queued": "not started"}

# Control characters, the ones that reorder the text around them, and the ones that show nothing
# (soft hyphen, zero-width characters, byte order mark, tags), which can hide words in a title.
# Dropping the zero-width joiner splits some emoji into their parts.
_UNSEEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
                     "\U000e0000-\U000e007f]")


def _t(value: Any) -> str:
    """`value` as text that is safe in an element or a quoted attribute."""
    return html.escape(_UNSEEN.sub("", "" if value is None else str(value)), quote=True)


def wants_page(accept: str | None) -> bool:
    """Whether this is a browser opening the page, rather than a program reading the JSON: the
    header names text/html, and doesn't rank JSON above it."""
    q: dict[str, float] = {}
    for part in (accept or "").lower().split(","):
        kind, *params = (x.strip() for x in part.split(";"))
        weight = 1.0
        for name, _, value in (x.partition("=") for x in params):
            if name.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        q[kind] = weight
    json_q = next((q[k] for k in ("application/json", "application/*", "*/*") if k in q), 0.0)
    page_q = q.get("text/html", 0.0)
    return page_q > 0 and page_q >= json_q


def _span(seconds: float) -> str:
    s = max(0, int(seconds))
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= size:
            n = s // size
            return f"{n} {unit}{'' if n == 1 else 's'}"
    return "under a minute"


def _since(value: Any, now: datetime) -> str:
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return _span((now - (d if d.tzinfo else d.replace(tzinfo=UTC))).total_seconds())


def _key(key: Any) -> str:
    """A PR as a link to GitHub, a task as the start of its id."""
    m = PR_KEY.fullmatch(str(key or ""))
    if m:
        return (f'<a href="https://github.com/{m[1]}/pull/{m[2]}" target="_blank" rel="noopener noreferrer">'
                f"{_t(key)}</a>")
    if "#" in str(key or ""):
        return _t(key)
    return f'<span title="{_t(key)}">task {_t(str(key or "")[:8])}</span>'


def _reviewers(review: dict[str, Any]) -> str:
    said = []
    for seat, line in (review.get("seats") or {}).items():
        state = str(line.get("state") or "")
        # "risky" is the reviewers' word for a claim they couldn't confirm, not for a danger.
        found = [f"{line[k]} {word}" for k, word in (("wrong", "wrong"), ("risky", "to check"))
                 if line.get(k) is not None]
        if line.get("verdict"):
            what = str(line["verdict"]).replace("_", " ").lower()
        else:
            what = ", ".join(found) or STEP_STATE.get(state, state)
        said.append(f"{_t(seat)}: {_t(what)}")
    return " · ".join(said)


def _checks(checks: dict[str, Any]) -> str:
    said = [f"{checks[k]} {word}" for k, word in (("failed", "failed"), ("pending", "still running"),
                                                 ("passed", "passed")) if checks.get(k)]
    return ", ".join(said)


def _item(item: dict[str, Any], now: datetime, done: bool = False) -> str:
    state, waiting = item.get("state"), item.get("waiting_on")
    if done:  # merged on GitHub since its last review: the review's state and what it waited on are over
        ended = (item.get("github") or {}).get("state")
        state, waiting = ended if ended in ("merged", "closed") else state, None
    title = item.get("title") or ("A question for you" if item.get("state") == "question" else "")
    out = ["<li>"]
    if title:
        out.append(f'<p class="title"><bdi>{_t(title)}</bdi></p>')
    ago = "" if done else _since(item.get("since"), now)
    facts = [_key(item.get("key")), _t(state), _t(item.get("who")), f"for {ago}" if ago else ""]
    out.append(f'<p class="dim">{" · ".join(f for f in facts if f)}</p>')
    if item.get("question"):
        out.append(f'<blockquote dir="auto">{_t(item["question"])}</blockquote>')
    if waiting:
        out.append(f'<p class="wait">Waiting on {_t(", ".join(map(str, waiting)))}</p>')
    reviewers = _reviewers(item.get("review") or {})
    if reviewers:
        out.append(f'<p class="dim">Reviewers: {reviewers}</p>')
    checks = _checks((item.get("github") or {}).get("checks") or {})
    if checks:
        out.append(f'<p class="dim">Checks: {_t(checks)}</p>')
    return "".join(out) + "</li>"


def _seats(seats: list[dict[str, Any]], now: datetime) -> str:
    rows = []
    for s in seats:
        raw = str(s.get("status") or "")
        status = SEAT_STATUS.get(raw, raw)
        if raw == "Running" and not s.get("ready"):
            status = "Starting" if (s.get("age_s") or 0) < NOT_READY_S else "Not answering"
        doing = "nothing right now"
        if s.get("working_on"):
            ago = _since(s.get("since"), now)
            doing = _key(s["working_on"]) + (f' <span class="dim">for {ago}</span>' if ago else "")
        age = s.get("age_s")
        restarts = s.get("restarts")
        cls = "" if status in ("Running", "Starting", "Succeeded") else ' class="bad"'
        rows.append(f'<tr><td>{_t(s.get("seat"))}</td><td{cls} title="{_t(raw)}">{_t(status)}</td><td>{doing}</td>'
                    f'<td>{_t("" if restarts is None else restarts)}</td>'
                    f'<td>{"" if age is None else _span(age) + " ago"}</td></tr>')
    return ('<div class="scroll"><table><thead><tr><th>Agent</th><th>Status</th><th>Working on</th>'
            f'<th>Restarts</th><th>Started</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def _step(issue: dict[str, Any]) -> tuple[int, str, str]:
    """(where the issue goes in the list, its class, what happens next in plain words)."""
    state, who, why = issue.get("state"), issue.get("who"), _t(issue.get("why"))
    if state == "done":
        return 5, "dim", "Done"
    if state == "dropped":
        return 5, "dim", "Dropped"
    if state == "blocked":
        return 0, "wait", f"Waiting on {'you' if who == 'operator' else _t(who)}: {why}"
    if who == "review":
        return 1, "wait", "Waiting on its pull request: a review, or your merge"
    if state == "claimed":
        return 2, "dim", f"{_t(who)} is working on it" if str(issue.get("why")).startswith("working on it") else f"{_t(who)}: {why}"
    if who == "nobody":
        return 4, "dim", f"Not started: {why}"
    return 3, "dim", f"Next for the lead agent: {why}"


def _plan(plan: dict[str, Any]) -> str:
    issues = plan.get("issues") or []
    ended = sum(i.get("state") in ("done", "dropped") for i in issues)
    out = [f'<li><p class="title"><bdi>{_t(plan.get("title"))}</bdi></p>'
           f'<p class="dim">plan {_t(plan.get("id"))} · {ended} of {len(issues)} issues finished</p>']
    waits_for_approval = plan.get("state") == "proposed"
    if waits_for_approval:
        out.append('<p class="wait">Waiting on your approval. Nothing starts before it.</p>')
    elif plan.get("paused"):
        out.append(f'<p class="wait">Paused, and waiting on you: {_t(plan["paused"])}</p>')
    rows = []
    for i in issues:
        order, cls, what = (4, "dim", "") if waits_for_approval else _step(i)
        tries = f' · {_t(i["failed_tries"])} failed so far' if i.get("failed_tries") and order < 5 else ""
        pr = f' · {_key(i["pr"])}' if i.get("pr") else ""
        rows.append((order, f'<tr><td>{_t(i.get("position"))}</td><td><bdi>{_t(i.get("title"))}</bdi></td>'
                            f'<td><span class="{cls}">{what}</span>{tries}{pr}</td></tr>'))
    rows.sort(key=lambda r: r[0])  # what needs you first; the plan's own order within each kind
    out.append('<div class="scroll"><table><thead><tr><th>Issue</th><th>What</th><th>Next</th></tr></thead>'
               f'<tbody>{"".join(r for _, r in rows)}</tbody></table></div>')
    return "".join(out) + "</li>"


def _waits_on_you(plan: dict[str, Any]) -> bool:
    return plan.get("state") != "done" and bool(plan.get("state") == "proposed" or plan.get("paused") or any(
        i.get("state") == "blocked" and i.get("who") == "operator" for i in plan.get("issues") or []))


def _plans(plans: list[dict[str, Any]]) -> str:
    def order(plan: dict[str, Any]) -> int:
        return 0 if _waits_on_you(plan) else 2 if plan.get("state") == "done" else 1

    return f'<h3>Plans ({len(plans)})</h3><ul>{"".join(_plan(p) for p in sorted(plans, key=order))}</ul>'


def _set(block: dict[str, Any], now: datetime) -> str:
    out = [f'<section><h2>{_t(block.get("set"))}</h2>']
    failed = {e.get("source") for e in block.get("errors") or []}
    for e in block.get("errors") or []:
        source = e.get("source")
        out.append(f'<p class="bad">Couldn\'t read {_t(SOURCES.get(str(source), source))}, so some of this is '
                   f'missing. <span class="dim">({_t(e.get("detail"))})</span></p>')
    if block.get("plans"):
        out.append(_plans(block["plans"]))
    for group, name, empty in GROUPS:
        items = (block.get("items") or {}).get(group) or []
        cls = ' class="ask"' if group == "needs_you" else ""
        out.append(f"<h3>{name}{f' ({len(items)})' if items else ''}</h3>")
        if items:
            out.append(f'<ul{cls}>{"".join(_item(i, now, group == "done_today") for i in items)}</ul>')
        else:  # an empty list means nothing when the source of it failed
            if group == "needs_you" and any(_waits_on_you(p) for p in block.get("plans") or []):
                empty = "Nothing apart from the plans above."
            out.append(f'<p class="dim">{"Not known right now." if "cabal" in failed else empty}</p>')
    out.append("<h3>Agents</h3>")
    if block.get("seats"):
        out.append(_seats(block["seats"], now))
    else:
        out.append(f'<p class="dim">{"Not known right now." if "seats" in failed else "No agents are running."}</p>')
    return "".join(out) + "</section>"


def _document(body: str, refresh: bool) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{REFRESH_S}">' if refresh else ""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f"<title>Work</title><style>{STYLE}</style></head><body>{body}</body></html>").encode()


def render(data: dict[str, Any], email: str | None = None) -> bytes:
    """The page for what serve.build() returned; `email` is who signed in, if anyone did."""
    now = datetime.fromisoformat(data["generated_at"])
    who = f' · Signed in as {_t(email)} · <a href="{LOGOUT}">Sign out</a>' if email else ""
    sets = "".join(_set(b, now) for b in data["sets"]) or '<p>There is no team of agents by that name here.</p>'
    return _document(
        "<header><h1>Work</h1><p>What your agents are doing, and what is waiting on you.</p>"
        f'<p class="dim">Updated {now.astimezone(UTC):%H:%M:%S} UTC, every {REFRESH_S} seconds. '
        f"Days start at midnight UTC.{who}</p></header><main>{sets}</main>", refresh=True)


def no_sign_in() -> bytes:
    """For a browser at a server that takes only a bearer token, which a browser can't send."""
    return _document("<main><h1>Work</h1><p>This page needs a sign-in, and none is set up here.</p>"
                     "<p>Whoever runs this server can turn one on. Until then, programs that hold its access "
                     "token can still read the work.</p></main>", refresh=False)
