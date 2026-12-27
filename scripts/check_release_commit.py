"""Refuse a release tag whose commit is not releasable.

usage: check_release_commit.py SHA [CHANGELOG]

Run from the repository root with ``origin/*`` refs fetched (publish.yml checks out
with ``fetch-depth: 0``). Exits 1, with one line per problem, unless

* SHA is reachable from ``origin/main`` or from ``origin/release/X.Y.x``, and
* ``## [Unreleased]`` in CHANGELOG at SHA has no entries.

A missing ``origin/main`` (a shallow or partial fetch) fails closed.
"""

import re
import subprocess
import sys
from typing import List

RELEASE_REF = re.compile(r"refs/remotes/origin/release/[0-9]+\.[0-9]+\.x")
SECTION_END = re.compile(r"## |\[[^\]]+\]:\s")


def git(*args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def unreleased_entries(changelog: str) -> List[str]:
    """Return the entry lines under ``## [Unreleased]``; raise ValueError if no heading."""
    entries: List[str] = []
    collecting = found = False
    for line in changelog.splitlines():
        if SECTION_END.match(line):
            collecting = line.rstrip() == "## [Unreleased]"
            found = found or collecting
        elif collecting and line.strip() and not line.startswith("#"):
            entries.append(line)
    if not found:
        raise ValueError("CHANGELOG has no '## [Unreleased]' heading")
    return entries


def problems(sha: str, changelog_path: str) -> List[str]:
    if git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").returncode != 0:
        return [f"commit {sha} does not exist in this checkout"]
    if git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main").returncode != 0:
        return ["origin/main not found: the checkout is shallow or did not fetch branches"]
    refs = git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/release/").stdout
    allowed = ["refs/remotes/origin/main"] + [r for r in refs.split() if RELEASE_REF.fullmatch(r)]
    found: List[str] = []
    if not any(git("merge-base", "--is-ancestor", sha, ref).returncode == 0 for ref in allowed):
        found.append(f"commit {sha} is not on main or a release/X.Y.x branch")
    shown = git("show", f"{sha}:./{changelog_path}")
    if shown.returncode != 0:
        found.append(f"cannot read {changelog_path} at {sha}")
        return found
    try:
        entries = unreleased_entries(shown.stdout)
    except ValueError as exc:
        found.append(str(exc))
    else:
        if entries:
            found.append(f"{changelog_path} has {len(entries)} line(s) under '## [Unreleased]'")
    return found


def main(argv: List[str]) -> int:
    if len(argv) not in (1, 2):
        print("usage: check_release_commit.py SHA [CHANGELOG]", file=sys.stderr)
        return 2
    found = problems(argv[0], argv[1] if len(argv) == 2 else "CHANGELOG.md")
    for message in found:
        print(f"::error::{message}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
