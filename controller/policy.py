"""What an agent's change may touch. Enforced here, not requested in a prompt."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

REGULAR_FILE_MODES = {"100644", "100755", "000000"}  # 000000 is a deletion


@dataclass(frozen=True)
class Change:
    mode: str
    status: str
    path: str


def matches(path: str, patterns: Iterable[str]) -> bool:
    pure = PurePosixPath(path)
    return any(pure.full_match(pattern) for pattern in patterns)


def overlap(path: str, other: str) -> bool:
    """Whether one of two files or directories is the other, or is inside it."""
    a, b = PurePosixPath(path), PurePosixPath(other)
    return a.is_relative_to(b) or b.is_relative_to(a)


def violations(
    changes: list[Change],
    *,
    writing_tests: bool,
    test_paths: Iterable[str],
    protected: Iterable[str],
    max_files: int,
) -> list[str]:
    """Return every reason to refuse the change; an empty list means it is allowed."""
    test_paths, protected = tuple(test_paths), tuple(protected)
    if not changes:
        return ["the attempt changed no files"]
    found = []
    if len(changes) > max_files:
        found.append(f"{len(changes)} files changed; the limit is {max_files}")
    for change in changes:
        if change.mode not in REGULAR_FILE_MODES:
            found.append(f"{change.path}: symlinks and submodules are not allowed")
        elif matches(change.path, protected):
            found.append(f"{change.path}: protected path")
        elif writing_tests and not matches(change.path, test_paths):
            found.append(f"{change.path}: only test files may change while writing tests")
        elif not writing_tests and matches(change.path, test_paths):
            found.append(f"{change.path}: test files are locked after the failing-test commit")
    return found
