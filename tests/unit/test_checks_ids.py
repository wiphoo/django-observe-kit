"""System check ids must be unique and listed in the ``observe_kit.checks`` docstring."""

from __future__ import annotations

import re
from pathlib import Path

from observe_kit import checks

_IDS = re.compile(r'id="observe_kit\.([EW]\d{3})"')
_DOC_IDS = re.compile(r"^- ([EW]\d{3}):", re.M)


def _source_ids() -> list[str]:
    return _IDS.findall(Path(checks.__file__).read_text())


def test_check_ids_are_unique() -> None:
    ids = _source_ids()
    assert ids, "no check ids found: did the id format change?"
    assert len(ids) == len(set(ids))


def test_check_ids_are_documented() -> None:
    documented = _DOC_IDS.findall(checks.__doc__ or "")
    assert sorted(documented) == sorted(set(_source_ids()))
