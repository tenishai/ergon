"""6a check: import each suite package, check it is the pinned release, print the resolved set.

    python check.py <requirements.txt>

Exit 0 only if every suite package imports, each is installed at exactly the
version requirements.txt pins and from an index (not a URL, VCS or local
path), and `pip check` finds no broken requirements.
"""

from __future__ import annotations

import importlib
import importlib.metadata as md
import re
import subprocess
import sys
import time

# Imported to prove an extra the set pins resolved beside the rest (issue 34: daedalus's
# claude-code extra with kobo's mcp<2). Not version-pinned here; pip check covers its range.
EXTRAS = {"claude-agent-sdk": "claude_agent_sdk"}

# distribution name -> import name
SUITE = {
    "tenish-techne": "techne",
    "tenish-cabal": "cabal",
    "tenish-liminal": "liminal",
    "tenish-daedalus": "daedalus",
    "tenish-kobo": "kobo_api",
}

# "tenish-techne[vectors]==0.19.0" -> {"tenish-techne": "0.19.0"}
PIN = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;#]+)")
pins = {}
with open(sys.argv[1]) as fh:
    for line in fh:
        m = PIN.match(line.strip())
        if m:
            pins[m.group(1).lower()] = m.group(2)

failures: list[str] = []
for dist in SUITE:
    if dist not in pins:
        failures.append(f"{dist}: no == pin in {sys.argv[1]}")

print("== suite packages")
for dist, mod in SUITE.items():
    try:
        d = md.distribution(dist)
    except md.PackageNotFoundError:
        failures.append(f"{dist}: not installed")
        print(f"  {dist:28} NOT INSTALLED")
        continue
    # An index install leaves no direct_url.json; a URL, VCS or path install does.
    if d.read_text("direct_url.json"):
        failures.append(f"{dist}: installed from a direct URL or path, not an index")
    if d.version != pins.get(dist):
        failures.append(f"{dist}: installed {d.version}, pinned {pins.get(dist)}")
    t0 = time.perf_counter()
    try:
        importlib.import_module(mod)
        took = f"{time.perf_counter() - t0:.2f}s"
    except Exception as exc:  # report every import failure, not just the first
        failures.append(f"{dist}: import {mod} failed: {exc!r}")
        took = "FAILED"
    print(f"  {dist:28} {d.version:10} pinned {pins.get(dist, '-'):10} import {mod:21} {took:>7}")

print("\n== extras")
for dist, mod in EXTRAS.items():
    try:
        importlib.import_module(mod)
        print(f"  {dist:28} {md.version(dist):10} import {mod}")
    except Exception as exc:
        failures.append(f"{dist}: import {mod} failed: {exc!r}")
        print(f"  {dist:28} FAILED {exc!r}")

print("\n== pip check")
chk = subprocess.run([sys.executable, "-m", "pip", "check"], capture_output=True, text=True)
print("  " + (chk.stdout.strip() or chk.stderr.strip()).replace("\n", "\n  "))
if chk.returncode != 0:
    failures.append("pip check reported broken requirements")

print("\n== resolved set (pip freeze)")
freeze = subprocess.run([sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True)
print(freeze.stdout.strip())

print("\n== verdict")
if failures:
    for f in failures:
        print(f"  FAIL  {f}")
    sys.exit(1)
print(f"  PASS  all {len(SUITE)} co-install and import, each at its pinned release, installed from an index")
