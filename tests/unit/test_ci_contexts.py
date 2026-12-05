"""Branch-protection contexts in settings.yml must name real workflow jobs.

PyYAML is not a dev dependency, so the YAML subset these files use is read with regexes.
Anything the helpers cannot parse fails loudly instead of being skipped.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_SETTINGS = _ROOT / ".github" / "settings.yml"

_ITEM = re.compile(r"""^\s*-\s*(?:"([^"]*)"|'([^']*)'|([^#'"\s][^#]*?))\s*(?:#.*)?$""")
_EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def _unquote(raw: str) -> str:
    raw = re.sub(r"\s+#.*$", "", raw.strip())
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def _list_items(lines: list[str]) -> list[str]:
    items: list[str] = []
    for line in lines:
        match = _ITEM.match(line)
        assert match, f"unparseable list item: {line!r}"
        items.append(next(g for g in match.groups() if g is not None))
    return items


def parse_required_contexts(text: str) -> set[str]:
    """Return the entries of ``required_status_checks: contexts:``."""
    lines = text.splitlines()
    start = next(
        (i for i, ln in enumerate(lines) if re.match(r"^\s*required_status_checks:\s*(#.*)?$", ln)),
        None,
    )
    assert start is not None, "required_status_checks: not found"
    key = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"^\s*contexts:\s*(#.*)?$", lines[i])),
        None,
    )
    assert key is not None, "contexts: not found under required_status_checks"
    items: list[str] = []
    for line in lines[key + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.lstrip().startswith("-"):
            break
        items.append(line)
    return set(_list_items(items))


def _matrix_values(chunk: str, var: str) -> list[str]:
    lines = chunk.splitlines()
    for i, line in enumerate(lines):
        inline = re.match(rf"^\s+{re.escape(var)}:\s*\[(.*)\]\s*(#.*)?$", line)
        if inline:
            return [_unquote(v) for v in inline.group(1).split(",") if v.strip()]
        if re.match(rf"^\s+{re.escape(var)}:\s*(#.*)?$", line):
            block: list[str] = []
            for nxt in lines[i + 1 :]:
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                if not nxt.lstrip().startswith("-"):
                    break
                block.append(nxt)
            if block:
                return _list_items(block)
    raise AssertionError(f"matrix variable {var!r} not found")


def parse_job_names(text: str) -> set[str]:
    """Return check names of every job: its ``name:`` (matrix expanded) or its id."""
    if not re.search(r"^jobs:\s*$", text, re.M):
        return set()
    jobs = re.split(r"^jobs:\s*$", text, maxsplit=1, flags=re.M)[1]
    jobs = re.split(r"^\S", jobs, maxsplit=1, flags=re.M)[0]  # until the next top-level key
    names: set[str] = set()
    parts = re.split(r"^  ([\w-]+):\s*(?:#.*)?$", jobs, flags=re.M)
    for job_id, chunk in zip(parts[1::2], parts[2::2]):
        match = re.search(r"^    name:\s*(.+?)\s*$", chunk, re.M)
        name = _unquote(match.group(1)) if match else job_id
        variables = [e for e in _EXPR.findall(name)]
        assert all(v.startswith("matrix.") for v in variables), f"unsupported expression: {name}"
        axes = [_matrix_values(chunk, v.removeprefix("matrix.")) for v in variables]
        for combo in itertools.product(*axes):
            values = iter(combo)
            names.add(_EXPR.sub(lambda _m: next(values), name))
    return names


def test_parse_required_contexts_handles_quote_styles_and_comments() -> None:
    text = (
        "other:\n  contexts:\n    - 'wrong'\n"
        "branches:\n  protection:\n    required_status_checks:\n      contexts:\n"
        "        - \"Double (x)\"\n        - 'Single (y)'  # note\n        - Plain name # c\n"
        '        # a comment line\n        - "Quoted # not comment"\n      strict: true\n'
    )
    assert parse_required_contexts(text) == {
        "Double (x)",
        "Single (y)",
        "Plain name",
        "Quoted # not comment",
    }


def test_parse_required_contexts_fails_loudly_without_key() -> None:
    with pytest.raises(AssertionError):
        parse_required_contexts("contexts:\n  - a\n")


def test_parse_job_names_name_id_and_matrix() -> None:
    text = (
        "name: CI\non: push\njobs:\n"
        "  lint:\n    runs-on: x\n"
        "  unit:\n    name: 'Unit (${{ matrix.py }} / ${{ matrix.dj }})'  # c\n"
        "    strategy:\n      matrix:\n        py: [\"3.10\", '3.11']\n"
        '        dj:\n          - "4.2"\n          - 5.2\n'
        "  named:\n    name: Build & Smoke\n"
        "permissions: {}\n"
    )
    assert parse_job_names(text) == {
        "lint",
        "Unit (3.10 / 4.2)",
        "Unit (3.10 / 5.2)",
        "Unit (3.11 / 4.2)",
        "Unit (3.11 / 5.2)",
        "Build & Smoke",
    }


def test_parse_job_names_skips_file_without_jobs_and_rejects_unknown_expression() -> None:
    assert parse_job_names("on: push\n") == set()
    with pytest.raises(AssertionError):
        parse_job_names("jobs:\n  a:\n    name: ${{ env.X }}\n")


@pytest.mark.skipif(not (_WORKFLOWS.exists() and _SETTINGS.exists()), reason="no .github/ (sdist)")
def test_required_contexts_match_ci_jobs() -> None:
    contexts = parse_required_contexts(_SETTINGS.read_text())
    jobs: set[str] = set()
    for workflow in _WORKFLOWS.glob("*.yml"):
        jobs |= parse_job_names(workflow.read_text())
    assert len(contexts) >= 10
    assert contexts <= jobs, contexts - jobs
    assert "Unit Tests (Python 3.13)" in contexts
