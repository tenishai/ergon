"""Every workflow file parses as YAML with jobs: GitHub runs nothing from a file it can't
parse, and says so only as a failed run with no jobs (image.yml on 2026-12-01: an unquoted
`: ` in a one-line `run:` value)."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.yml"))


def test_there_are_workflows():
    assert WORKFLOWS


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_parses_with_jobs(path):
    doc = yaml.safe_load(path.read_text())
    assert isinstance(doc, dict) and doc.get("jobs"), f"{path.name} has no jobs"
