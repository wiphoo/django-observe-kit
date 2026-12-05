"""Branch-protection contexts in settings.yml must name real workflow jobs (ci.yml, codeql.yml)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_SETTINGS = _ROOT / ".github" / "settings.yml"


def _settings_contexts() -> set[str]:
    block = _SETTINGS.read_text().split("contexts:", 1)[1].split("strict:", 1)[0]
    return set(re.findall(r'^\s*-\s*"(.+)"\s*$', block, re.M))


def _ci_job_names() -> set[str]:
    names: set[str] = set()
    for workflow in _WORKFLOWS.glob("*.yml"):
        names |= _workflow_job_names(workflow.read_text())
    return names


def _workflow_job_names(text: str) -> set[str]:
    names: set[str] = set()
    jobs = text.split("\njobs:", 1)[1]
    for chunk in re.split(r"\n  [\w-]+:\n", jobs)[1:]:
        match = re.search(r"^    name:\s*(.+)$", chunk, re.M)
        if not match:
            continue
        name = match.group(1).strip()
        var = re.search(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}", name)
        if not var:
            names.add(name)
            continue
        values = re.search(rf"^\s+{re.escape(var.group(1))}:\s*\[(.+)\]", chunk, re.M)
        assert values, name
        for value in re.findall(r'"([^"]+)"', values.group(1)):
            names.add(re.sub(r"\$\{\{.*?\}\}", value, name))
    return names


@pytest.mark.skipif(not (_WORKFLOWS.exists() and _SETTINGS.exists()), reason="no .github/ (sdist)")
def test_required_contexts_match_ci_jobs() -> None:
    contexts = _settings_contexts()
    assert len(contexts) >= 10
    assert contexts <= _ci_job_names(), contexts - _ci_job_names()
    assert "Unit Tests (Python 3.13)" in contexts
