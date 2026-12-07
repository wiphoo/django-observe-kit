"""The release build's pinned backend must satisfy ``[build-system] requires``."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_CONSTRAINTS = _ROOT / ".github" / "build-constraints.txt"


@pytest.mark.skipif(not _CONSTRAINTS.parent.exists(), reason="no .github/ (sdist)")
def test_pinned_setuptools_meets_build_requirement() -> None:
    required = re.search(r'"setuptools>=([\d.]+)"', (_ROOT / "pyproject.toml").read_text())
    pinned = re.search(r"^setuptools==([\d.]+)", _CONSTRAINTS.read_text(), re.M)
    assert required and pinned

    def parts(version: str) -> tuple[int, ...]:
        return tuple(int(p) for p in version.split("."))

    assert parts(pinned[1]) >= parts(required[1])
