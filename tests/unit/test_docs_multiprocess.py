"""The multiprocess docs ship a gunicorn snippet that must actually work (#294)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

_DOCS = Path(__file__).resolve().parents[2] / "docs"


def test_gunicorn_snippet_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = (_DOCS / "metrics-multiprocess.md").read_text()
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    assert len(blocks) == 1
    ns: dict[str, Any] = {}
    exec(compile(blocks[0], "gunicorn.conf.py", "exec"), ns)  # noqa: S102

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    stale = tmp_path / "counter_1.db"
    stale.write_bytes(b"x")
    ns["on_starting"](None)
    assert not stale.exists()

    with patch("prometheus_client.multiprocess.mark_process_dead") as dead:
        ns["child_exit"](None, SimpleNamespace(pid=42))
    dead.assert_called_once_with(42)


def test_on_starting_creates_missing_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = (_DOCS / "metrics-multiprocess.md").read_text()
    block = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)[0]
    ns: dict[str, Any] = {}
    exec(compile(block, "gunicorn.conf.py", "exec"), ns)  # noqa: S102
    target = tmp_path / "new"
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(target))
    ns["on_starting"](None)
    assert target.is_dir()


def test_configuration_doc_states_activation_rule() -> None:
    text = (_DOCS / "configuration.md").read_text()
    assert "PROMETHEUS_MULTIPROC_DIR" in text
    assert "metrics-multiprocess.md" in text
    assert "disabled by default" in text
