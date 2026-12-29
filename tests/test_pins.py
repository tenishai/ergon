import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pins(lines):
    out = {}
    for line in lines:
        line = line.split("#")[0].strip()
        if line:
            m = re.fullmatch(r"([a-z0-9-]+)(\[[a-z0-9,-]+\])?==([^\s;]+)(?:; (.+))?", line)
            assert m, f"not an exact pin: {line!r}"
            out[m[1], m[4] or ""] = (m[2] or "", m[3])
    return out


def test_package_pins_are_the_smoke_set():
    pkg = _pins(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"])
    smoke = _pins((ROOT / "smoke" / "requirements.txt").read_text().splitlines())
    assert pkg == smoke
