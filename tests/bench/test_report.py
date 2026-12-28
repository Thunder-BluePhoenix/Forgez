import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "infra/bench/ci/report.py"
spec = importlib.util.spec_from_file_location("bench_report", SCRIPT)
assert spec and spec.loader
report = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = report
spec.loader.exec_module(report)

HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'
CASE = '<testcase classname="a.T" name="ok"/>'
GOOD = f"{HEAD}<testsuites><testsuite>{CASE}</testsuite></testsuites>\n"
BAD = GOOD.replace('name="ok"/>', 'name="bad"><failure message="1 != 2"/></testcase>')
ERROR = GOOD.replace('name="ok"/>', 'name="err"><error message="boom"/></testcase>')
SKIPPED = GOOD.replace('name="ok"/>', 'name="later"><skipped/></testcase>')


def missing(module: str) -> str:
    return f"Traceback\nModuleNotFoundError: No module named '{module}'\n\nThe above exception"


@pytest.mark.parametrize(
    ("status", "junit", "log", "exit_code", "reason"),
    [
        (0, GOOD + GOOD.replace("ok", "ok2"), "", report.PASSED, "2 passed"),
        (0, GOOD + SKIPPED, "", report.PASSED, "1 passed"),
        (1, GOOD + BAD + ERROR, "", report.TESTS_FAILED, "2 failures in 3 tests"),
        (0, BAD, "", report.TESTS_FAILED, "1 failures in 1 tests"),
        (0, "", "", report.TESTS_FAILED, "no test was executed"),
        (5, "", "", report.TESTS_FAILED, "no test was executed"),
        (0, SKIPPED, "", report.TESTS_FAILED, "no test was executed"),
        (0, GOOD[:-20], "", report.TESTS_FAILED, "incomplete result file"),
        (1, GOOD, "", report.TESTS_FAILED, "exited with 1"),
        (124, "", "", report.TESTS_FAILED, "out of time"),
        (137, GOOD, "", report.TESTS_FAILED, "out of time"),
        (1, "", missing("pilot.normalize"), report.TESTS_FAILED, "no module pilot.normalize"),
        (1, "", missing("pandas"), report.SETUP_FAILED, "no Python module pandas"),
        (1, "", missing("pilot_other"), report.SETUP_FAILED, "no Python module pilot_other"),
        # The tests ran, so a missing package in their output is a code failure.
        (1, BAD, missing("pandas"), report.TESTS_FAILED, "1 failures in 1 tests"),
    ],
)
def test_judge(status: int, junit: str, log: str, exit_code: int, reason: str) -> None:
    outcome, _ = report.judge("pilot", status, junit, log)
    assert outcome.exit_code == exit_code
    assert reason in outcome.reason


def test_migration_tests_are_optional_but_count_when_there() -> None:
    none, _ = report.judge_migration("pilot", 0, 0, "", "")
    empty, _ = report.judge_migration("pilot", 1, 0, "", "")
    failed, _ = report.judge_migration("pilot", 1, 1, BAD, "")
    codes = [outcome.exit_code for outcome in (none, empty, failed)]
    assert codes == [report.PASSED, report.TESTS_FAILED, report.TESTS_FAILED]


def test_counts_and_names() -> None:
    results = report.read_junit(GOOD + BAD + SKIPPED)
    assert (results.total, results.executed, results.skipped) == (3, 2, 1)
    assert results.failed == ["a.T.bad"]


def test_failed_subtests_belong_to_one_test() -> None:
    results = report.read_junit(
        BAD.replace('"bad"', '"bad (x=1)"') + BAD.replace('"bad"', '"bad (x=2)"')
    )
    assert results.total == 1
    assert results.failed == ["a.T.bad (x=1)", "a.T.bad (x=2)"]
