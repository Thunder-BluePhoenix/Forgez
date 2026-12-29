"""Recognize the same CI failure when it comes back."""

from __future__ import annotations

import hashlib
import re

# These differ between two runs of the same failing code. Other numbers may be the evidence.
VOLATILE = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?Z?"  # a time
    r"|\b\d+(?:\.\d+)?\s?(?:ms|s|seconds)\b"  # a duration
    r"|0x[0-9a-f]+"  # an address
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\btmp\.\w{6,}"  # a temporary file
    r"|\bforge-\d+-\d+-[0-9a-f]+\.test\b"  # the Bench job's site
    r"|\b(?=[a-f]*\d)[0-9a-f]{7,64}\b"  # a commit or container ID
    # Numbers that Gitea and its runner give out.
    r"|\b(?:job|task):? \d+|\bTASK-\d+|\b(?:runs|jobs)/\d+|\"run_(?:id|attempt)\": \"\d+\"",
    re.IGNORECASE,
)
JOB = re.compile(r"^--- job \d+ ---$", re.MULTILINE)
KEPT_LINES = 80  # Each log is cut at its start, so only its end compares well.
# After this line the runner only cleans up. That would push the failure out of the kept lines.
STEP_FAILED = "##[error]Process completed with exit code"


def failure_mark(log: str) -> str:
    """A short mark that is equal for equal failures, or "" when there is no log to compare."""
    kept: list[str] = []
    for part in JOB.split(log):
        end = part.rfind(STEP_FAILED)
        lines = [
            VOLATILE.sub("#", line).strip()
            for line in part[: end if end > 0 else None].splitlines()
        ]
        kept += [line for line in lines if line and line != "(log not available)"][-KEPT_LINES:]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest() if kept else ""
