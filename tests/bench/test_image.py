"""Run the real job script in the real image. Each case creates and destroys a Frappe site.

Build the image first, then: FORGE_BENCH_IMAGE=forge-bench:dev pytest -n 4 tests/bench
"""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

IMAGE = os.environ.get("FORGE_BENCH_IMAGE", "")
TEMPLATES = Path(__file__).parents[2] / "templates"
pytestmark = pytest.mark.skipif(not IMAGE, reason="set FORGE_BENCH_IMAGE to a built image")

ISOLATION_TEST = """
import os
from pathlib import Path

import frappe
from frappe.tests import IntegrationTestCase


class TestIsolation(IntegrationTestCase):
    def test_site_is_a_synthetic_test_site(self):
        self.assertTrue(frappe.local.site.startswith("forge-"))
        self.assertEqual(frappe.db.count("User", {"user_type": "Website User", "name": "Guest"}), 1)
        self.assertTrue(frappe.conf.mute_emails)

    def test_job_secrets_are_out_of_reach(self):
        self.assertNotIn("JOB_SECRET", os.environ)
        self.assertNotEqual(os.getuid(), 0)
        for environ in Path("/proc").glob("[0-9]*/environ"):
            try:
                self.assertNotIn(b"JOB_SECRET", environ.read_bytes())
            except (PermissionError, FileNotFoundError, ProcessLookupError):
                pass
"""


def git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    command = ["git", "-C", str(repo), *identity, *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


@dataclass
class Run:
    exit_code: int
    output: str
    environment: str
    report: dict[str, Any]


class Pilot:
    def __init__(self, tmp: Path) -> None:
        self.repo = tmp / "repo"
        self.out = tmp / "out"
        self.out.mkdir()
        (self.out / "github_output").touch()
        shutil.copytree(TEMPLATES / "forge-pilot", self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.commit()

    def write(self, name: str, text: str) -> None:
        (self.repo / "forge_pilot" / name).write_text(text)

    def ledger(self, name: str) -> None:
        self.write(name, (TEMPLATES / "ledger-name" / name).read_text())

    def commit(self) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "step")
        return git(self.repo, "rev-parse", "HEAD")

    def run(self, sha: str, **env: str) -> Run:
        settings = {
            "FORGEZ_APP": "forge_pilot",
            "FORGEZ_SOURCE": "/checkout",
            "FORGEZ_SHA": sha,
            "FORGEZ_REPORT_DIR": "/out",
            "GITHUB_OUTPUT": "/out/github_output",
            "JOB_SECRET": "not-for-the-app",
            **env,
        }
        flags = [f"--env={key}={value}" for key, value in settings.items()]
        done = subprocess.run(
            ["docker", "run", "--rm", "--network=none", *flags]
            + [f"--volume={self.repo}:/checkout:ro", f"--volume={self.out}:/out", IMAGE]
            + ["/opt/forgez/ci/run_bench_tests.sh"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=600,
        )
        print(done.stdout)
        report = self.out / "report.json"
        return Run(
            exit_code=done.returncode,
            output=done.stdout,
            environment=(self.out / "github_output").read_text().strip(),
            report=json.loads(report.read_text()) if report.exists() else {},
        )


@pytest.fixture
def pilot(tmp_path: Path) -> Pilot:
    return Pilot(tmp_path)


def test_ledger_name_red(pilot: Pilot) -> None:
    pilot.ledger("test_normalize.py")
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert run.report["reason"] == "no test ran: the app has no module forge_pilot.normalize"


def test_ledger_name_wrong_fix(pilot: Pilot) -> None:
    pilot.ledger("test_normalize.py")
    pilot.write("normalize.py", "def normalize_name(value):\n    return ' '.join(value.split())\n")
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert run.report["tests"]["total"] == 3
    assert "ValueError not raised" in run.output


def test_ledger_name_green(pilot: Pilot) -> None:
    pilot.ledger("test_normalize.py")
    pilot.ledger("normalize.py")
    pilot.write("test_isolation.py", ISOLATION_TEST)
    sha = pilot.commit()
    # Not committed, so it must not be tested.
    pilot.write("test_stray.py", "raise RuntimeError('stray file was tested')\n")
    run = pilot.run(sha)
    assert (run.exit_code, run.environment) == (0, "environment=ok")
    assert run.report["tested_sha"] == sha
    assert run.report["tests"] == {"total": 5, "executed": 5, "skipped": 0, "failed": []}
    assert [line.split()[0] for line in run.report["installed_apps"]] == [
        "frappe",
        "forge_pilot",
    ]


def test_no_tests_is_a_failure(pilot: Pilot) -> None:
    run = pilot.run(git(pilot.repo, "rev-parse", "HEAD"))
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert run.report["reason"] == "no test was executed"


def test_early_exit_is_a_failure(pilot: Pilot) -> None:
    pilot.ledger("test_normalize.py")
    pilot.write("normalize.py", "import os\nos._exit(0)\n")
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (1, "environment=ok")


def test_hanging_test_is_stopped(pilot: Pilot) -> None:
    pilot.write("test_hang.py", "import time\ntime.sleep(600)\n")
    run = pilot.run(pilot.commit(), FORGEZ_TEST_SECONDS="10")
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert run.report["reason"] == "the tests ran out of time"


def test_app_that_does_not_install_is_a_failure(pilot: Pilot) -> None:
    pilot.write("hooks.py", "app_name = 'forge_pilot'\nraise RuntimeError('broken hooks')\n")
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert "broken hooks" in run.output


def test_missing_package_is_a_setup_failure(pilot: Pilot) -> None:
    pilot.write("test_other.py", "import package_not_in_image\n")
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (2, "")


def test_missing_declared_dependency_is_a_setup_failure(pilot: Pilot) -> None:
    pyproject = pilot.repo / "pyproject.toml"
    text = pyproject.read_text()
    pyproject.write_text(text.replace("dependencies = []", 'dependencies = ["six-not-real>=1"]'))
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (2, "")
    assert "six-not-real" in run.output


def test_wrong_commit_is_a_setup_failure(pilot: Pilot) -> None:
    old = git(pilot.repo, "rev-parse", "HEAD")
    pilot.ledger("test_normalize.py")
    pilot.commit()
    run = pilot.run(old)
    assert (run.exit_code, run.environment) == (2, "")
    assert "not at the commit to test" in run.output
