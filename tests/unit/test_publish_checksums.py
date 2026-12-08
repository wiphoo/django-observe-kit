"""Every publish.yml job that sends out the built files checks their SHA-256 first."""

import re
from pathlib import Path

import pytest

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish.yml"
_VERIFY = """run: diff <(printf '%s\\n' "$DIST_SHA256") <(cd dist && sha256sum -- *)"""


def _job(name: str) -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", text, re.M | re.S)
    assert match, f"no job {name!r} in publish.yml"
    return match.group(1)


@pytest.mark.parametrize(
    ("name", "send"),
    [
        ("publish-testpypi", "pypa/gh-action-pypi-publish@"),
        ("publish", "pypa/gh-action-pypi-publish@"),
        ("github-release", "gh release "),
    ],
)
def test_dist_is_verified_before_it_is_sent(name: str, send: str) -> None:
    job = _job(name)
    assert re.search(r"needs: \[[^\]]*\bbuild\b", job), "needs.build.outputs is empty without it"
    assert "DIST_SHA256: ${{ needs.build.outputs.dist-sha256 }}" in job
    assert job.index("name: pypi-dist") < job.index(_VERIFY) < job.index(send)
