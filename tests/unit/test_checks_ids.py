"""System check ids must be unique and listed in the ``observe_kit.checks`` docstring."""

from __future__ import annotations

import re
from pathlib import Path

from observe_kit import checks

_IDS = re.compile(r'id="(observe_kit\.[EW]\d{3})"')


def _source_ids() -> list[str]:
    return _IDS.findall(Path(checks.__file__).read_text())


def test_check_ids_are_unique() -> None:
    ids = _source_ids()
    assert len(ids) >= 8  # a format change must fail loudly, not pass vacuously
    assert len(ids) == len(set(ids))


def test_check_ids_are_documented() -> None:
    doc = checks.__doc__ or ""
    assert all(i.removeprefix("observe_kit.") in doc for i in _source_ids())
