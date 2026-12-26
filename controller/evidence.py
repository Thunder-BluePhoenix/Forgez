"""Recognize the same CI failure when it comes back."""

from __future__ import annotations

import hashlib
import re

# These differ between two runs of the same failing code. Other numbers may be the evidence.
VOLATILE = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?Z?"  # a time
    r"|\b\d+(?:\.\d+)?\s?(?:ms|s|seconds)\b"  # a duration
    r"|0x[0-9a-f]+"  # an address
    r"|\b(?=[a-f]*\d)[0-9a-f]{7,64}\b"  # a commit or container ID
    r"|\b(?:job|task):? \d+|\b(?:runs|jobs)/\d+",  # numbers Gitea and its runner give out
    re.IGNORECASE,
)
KEPT_LINES = 80  # The log is cut at its start, so only its end compares well.


def failure_mark(log: str) -> str:
    """A short mark that is equal for equal failures, or "" when there is no log to compare."""
    lines = [VOLATILE.sub("#", line).strip() for line in log.splitlines()]
    lines = [line for line in lines if line and not line.startswith("--- ")]
    if not lines or lines == ["(log not available)"]:
        return ""
    return hashlib.sha256("\n".join(lines[-KEPT_LINES:]).encode()).hexdigest()
