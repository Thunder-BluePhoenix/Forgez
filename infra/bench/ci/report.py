"""Decide what one Bench run proved, and write that down.

Uses only the standard library, because it runs inside the job image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PASSED, TESTS_FAILED, SETUP_FAILED = 0, 1, 2
MISSING_MODULE = re.compile(r"^ModuleNotFoundError: No module named '([\w.]+)'", re.MULTILINE)


@dataclass
class Results:
    total: int = 0
    skipped: int = 0
    failed: list[str] = field(default_factory=list)

    @property
    def executed(self) -> int:
        return self.total - self.skipped


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    reason: str


def read_junit(text: str) -> Results:
    """Count the test cases. Frappe writes one XML document per test category into the file."""
    results = Results()
    seen: dict[tuple[str | None, str], bool] = {}  # test -> skipped
    for document in re.split(r"(?=<\?xml )", text):
        if not document.strip():
            continue
        for case in ET.fromstring(document).iter("testcase"):
            name = case.get("name", "")
            # Each failed subTest is listed as its own case, "test_name (key=value)".
            seen[case.get("classname"), name.split(" ")[0]] = case.find("skipped") is not None
            if case.find("failure") is not None or case.find("error") is not None:
                results.failed.append(f"{case.get('classname')}.{name}")
    results.total = len(seen)
    results.skipped = sum(seen.values())
    return results


def judge(app: str, exit_status: int, junit: str, log: str) -> tuple[Outcome, Results]:
    """Turn a finished test command into an outcome. Only complete evidence passes."""
    try:
        results = read_junit(junit)
    except ET.ParseError:
        return Outcome(TESTS_FAILED, "the test process left an incomplete result file"), Results()
    if results.failed:
        reason = f"{len(results.failed)} failures in {results.total} tests"
        return Outcome(TESTS_FAILED, reason), results
    if exit_status in (124, 137):  # timeout, or killed after ignoring it
        return Outcome(TESTS_FAILED, "the tests ran out of time"), results
    # When there are no tests, Frappe exits with 0 and pytest with 5.
    if exit_status == 5 and results.total == 0:
        return Outcome(TESTS_FAILED, "no test was executed"), results
    if exit_status != 0:
        missing = MISSING_MODULE.findall(log)
        if results.total == 0 and missing:
            name = missing[-1]
            if name.split(".")[0] == app:
                return Outcome(TESTS_FAILED, f"no test ran: the app has no module {name}"), results
            # An agent cannot fix this one: packages come from the image.
            return Outcome(SETUP_FAILED, f"the image has no Python module {name}"), results
        return Outcome(TESTS_FAILED, f"the test command exited with {exit_status}"), results
    if results.executed == 0:
        return Outcome(TESTS_FAILED, "no test was executed"), results
    return Outcome(PASSED, f"{results.executed} passed"), results


def judge_migration(
    app: str, tests: int, exit_status: int, junit: str, log: str
) -> tuple[Outcome, Results]:
    """The migration itself already worked. Tests of its data are optional, but not empty."""
    if tests:
        return judge(app, exit_status, junit, log)
    return Outcome(PASSED, "migrated twice; no new migration_tests check the data"), Results()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--site", required=True)
    parser.add_argument("--exit-status", type=int, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--image-versions", type=Path, required=True)
    parser.add_argument("--migrated-from", help="the commit a migration started from")
    parser.add_argument("--tests", type=int, default=0, help="how many files test the migration")
    args = parser.parse_args()

    junit = (args.directory / "junit.xml").read_bytes()
    log = (args.directory / "tests.log").read_text(errors="replace")
    evidence = (args.exit_status, junit.decode(errors="replace"), log)
    if args.migrated_from:
        outcome, results = judge_migration(args.app, args.tests, *evidence)
    else:
        outcome, results = judge(args.app, *evidence)
    report: dict[str, Any] = {
        "result": {PASSED: "passed", TESTS_FAILED: "failed", SETUP_FAILED: "setup failed"}[
            outcome.exit_code
        ],
        "reason": outcome.reason,
        "app": args.app,
        "tested_sha": args.sha,
        "site": args.site,
        "check": os.environ.get("GITHUB_JOB", ""),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "image": os.environ.get("FORGEZ_IMAGE", "not recorded"),
        "tests": {
            "total": results.total,
            "executed": results.executed,
            "skipped": results.skipped,
            "failed": results.failed,
        },
        "junit_sha256": hashlib.sha256(junit).hexdigest(),
        "installed_apps": [
            " ".join(line.split())
            for line in (args.directory / "apps.txt").read_text().splitlines()
            if line.strip()
        ],
        "versions": json.loads(args.image_versions.read_text()),
    }
    if args.migrated_from:
        report["migration"] = {
            "from": args.migrated_from,
            "patches": (args.directory / "patches.txt").read_text().splitlines(),
        }
    text = json.dumps(report, indent=2)
    (args.directory / "report.json").write_text(text + "\n")
    print(text)
    print(f"Bench verification {report['result']}: {outcome.reason}")
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main())
