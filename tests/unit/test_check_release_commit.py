"""``scripts/check_release_commit.py`` refuses a bad release tag in publish.yml."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "check_release_commit", ROOT / "scripts" / "check_release_commit.py"
)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

EMPTY = "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2026-01-01\n\n- Old.\n"
WITH_ENTRIES = (
    "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- A fix.\n\n## [1.0.0] - 2026-01-01\n"
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(repo: Path, changelog: str = EMPTY) -> str:
    # newline="" keeps CRLF text as written.
    with (repo / "CHANGELOG.md").open("w", encoding="utf-8", newline="") as fh:
        fh.write(changelog)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git(tmp_path, "init", "-q", "-b", "work")
    commit(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(sha: str, capsys: pytest.CaptureFixture[str]) -> "tuple[int, str]":
    code = check.main([sha, "CHANGELOG.md"])
    return code, capsys.readouterr().err


def test_empty_unreleased_is_accepted(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, err = run("HEAD", capsys)
    assert (code, err) == (0, "")


def test_unreleased_with_entries_is_rejected(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = commit(repo, WITH_ENTRIES)
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    code, err = run(sha, capsys)
    assert code == 1
    assert "Unreleased" in err


def test_empty_subheadings_and_blank_lines_count_as_empty(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = commit(repo, "## [Unreleased]\n\n### Added\n\n\n### Fixed\n\n## [1.0.0]\n")
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    assert run(sha, capsys)[0] == 0


@pytest.mark.parametrize("ref", ["main", "release/0.7.x", "release/10.12.x"])
def test_commit_on_main_or_release_branch_is_accepted(
    repo: Path, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    sha = commit(repo)
    git(repo, "update-ref", f"refs/remotes/origin/{ref}", sha)
    assert run(sha, capsys) == (0, "")


def test_commit_only_on_a_feature_branch_is_rejected(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = commit(repo)
    git(repo, "update-ref", "refs/remotes/origin/feature/x", sha)
    code, err = run(sha, capsys)
    assert code == 1
    assert "main" in err


@pytest.mark.parametrize("ref", ["release/0.7.x-extra", "release/x.y.z", "releases/0.7.x"])
def test_lookalike_release_branch_is_rejected(
    repo: Path, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    sha = commit(repo)
    git(repo, "update-ref", f"refs/remotes/origin/{ref}", sha)
    assert run(sha, capsys)[0] == 1


def test_missing_unreleased_heading_is_rejected(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = commit(repo, "# Changelog\n\n## [1.0.0] - 2026-01-01\n")
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    code, err = run(sha, capsys)
    assert code == 1
    assert "Unreleased" in err


@pytest.mark.parametrize(
    ("changelog", "expected"),
    [
        ("# Changelog\n\n## [Unreleased]\n", 0),
        ("# Changelog\n\n## [Unreleased]\n- Entry.\n", 1),
        ("# Changelog\n\n## [Unreleased]\n\n[Unreleased]: https://example.invalid\n", 0),
    ],
)
def test_unreleased_as_last_section(
    repo: Path, capsys: pytest.CaptureFixture[str], changelog: str, expected: int
) -> None:
    sha = commit(repo, changelog)
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    assert run(sha, capsys)[0] == expected


@pytest.mark.parametrize(("body", "expected"), [("", 0), ("- Entry.\n", 1)])
def test_crlf_line_endings(
    repo: Path, capsys: pytest.CaptureFixture[str], body: str, expected: int
) -> None:
    text = f"# Changelog\n\n## [Unreleased]\n\n{body}\n## [1.0.0] - 2026-01-01\n"
    sha = commit(repo, text.replace("\n", "\r\n"))
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    assert run(sha, capsys)[0] == expected


def test_unknown_sha_is_rejected(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, err = run("0" * 40, capsys)
    assert code == 1
    assert err


def test_missing_origin_main_fails_closed(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    code, err = run("HEAD", capsys)
    assert code == 1
    assert "origin/main" in err


def test_shallow_clone_without_origin_main_fails_closed(
    repo: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A real depth-1 clone of a single feature branch, as a bare checkout would be.
    git(repo, "checkout", "-q", "-b", "feature/y")
    sha = commit(repo)
    dest = tmp_path_factory.mktemp("shallow")
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "--branch", "feature/y", f"file://{repo}", "."],
        cwd=dest,
        check=True,
    )
    monkeypatch.chdir(dest)
    code, err = run(sha, capsys)
    assert code == 1
    assert "origin/main" in err


def test_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main([]) == 2
