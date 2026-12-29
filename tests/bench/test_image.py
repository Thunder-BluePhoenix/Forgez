"""Run the real job script in the real image. Each case creates and destroys a Frappe site.

Build the images first, then:
FORGE_BENCH_IMAGE=forge-bench:dev FORGE_BENCH_ERPNEXT_IMAGE=forge-bench-erpnext:dev \\
  pytest -n 2 tests/bench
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
ERPNEXT_IMAGE = os.environ.get("FORGE_BENCH_ERPNEXT_IMAGE", "")
TEMPLATES = Path(__file__).parents[2] / "templates"
pytestmark = pytest.mark.skipif(not IMAGE, reason="set FORGE_BENCH_IMAGE to a built image")
needs_erpnext = pytest.mark.skipif(
    not ERPNEXT_IMAGE, reason="set FORGE_BENCH_ERPNEXT_IMAGE to a built image"
)

LIMITS = ["--memory=4g", "--cpus=2", "--pids-limit=1024"]  # as in runner-config.yaml

LEDGER_CONTROLLER = """
from frappe.model.document import Document


class ForgeLedger(Document):
    pass
"""

MIGRATION_TEST = """
import unittest

import frappe


def before_migrate():
    frappe.get_doc({"doctype": "Forge Ledger", "title": "  Acme   Ltd "}).insert()


class TestCleanTitle(unittest.TestCase):
    def test_old_ledgers_get_a_clean_title(self):
        self.assertEqual(frappe.get_all("Forge Ledger", pluck="clean_title"), ["Acme Ltd"])
"""

DATA_PATCH = """
import frappe


def execute():
    for ledger in frappe.get_all("Forge Ledger", fields=["name", "title"]):
        clean = " ".join(ledger.title.split())
        frappe.db.set_value("Forge Ledger", ledger.name, "clean_title", clean)
"""

ERPNEXT_HOOKS = (TEMPLATES / "forge-pilot/forge_pilot/hooks.py").read_text() + (
    'required_apps = ["frappe/erpnext"]\n'
)

ERPNEXT_TEST = """
import frappe
from frappe.tests import IntegrationTestCase


class TestJournal(IntegrationTestCase):
    def test_a_journal_entry_reaches_the_ledger(self):
        company = "Forge Test Company"
        accounts = frappe.get_all(
            "Account",
            {"company": company, "root_type": "Expense", "is_group": 0, "account_type": ""},
            pluck="name",
            order_by="name",
            limit=2,
        )
        center = frappe.db.get_value("Company", company, "cost_center")
        entry = frappe.get_doc(
            {
                "doctype": "Journal Entry",
                "company": company,
                "posting_date": frappe.utils.today(),
                "accounts": [
                    {"account": accounts[0], "cost_center": center,
                     "debit_in_account_currency": 10},
                    {"account": accounts[1], "cost_center": center,
                     "credit_in_account_currency": 10},
                ],
            }
        ).submit()
        self.assertEqual(frappe.db.count("GL Entry", {"voucher_no": entry.name}), 2)
"""

JOB_API = """
import frappe


@frappe.whitelist()
def start():
    frappe.enqueue("forge_pilot.api.work", user=frappe.session.user)


def work(user):
    frappe.publish_realtime("forge_done", {"ok": 1}, user=user)
"""

JOB_TEST = """
def test_a_background_job_reports_back(desk):
    desk.wait_for_function("frappe.realtime.socket?.connected")
    desk.evaluate(
        "() => { frappe.realtime.on('forge_done', () => { window.done = true; });"
        " frappe.call('forge_pilot.api.start'); }"
    )
    desk.wait_for_function("window.done")
"""

PAGE_TESTS = """
def test_script_error(page):
    page.goto("/broken")
    assert page.inner_text("h1") == "Page"


def test_server_error(page):
    page.goto("/crash")
"""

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
        self.base = self.commit()

    def write(self, name: str, text: str) -> None:
        (self.repo / "forge_pilot" / name).write_text(text)

    def ledger(self, name: str) -> None:
        self.write(name, (TEMPLATES / "ledger-name" / name).read_text())

    def doctype(self, *extra_fields: str) -> None:
        folder = self.repo / "forge_pilot/forge_pilot/doctype/forge_ledger"
        folder.mkdir(parents=True, exist_ok=True)
        (folder.parent / "__init__.py").touch()
        (folder / "__init__.py").touch()
        (folder / "forge_ledger.py").write_text(LEDGER_CONTROLLER)
        fields = ["title", *extra_fields]
        doctype = {
            "doctype": "DocType",
            "name": "Forge Ledger",
            "module": "Forge Pilot",
            "engine": "InnoDB",
            "autoname": "hash",
            "creation": "2026-01-01 00:00:00.000000",
            "modified": f"2026-01-0{len(fields)} 00:00:00.000000",
            "field_order": fields,
            "fields": [
                {"fieldname": f, "fieldtype": "Data", "label": f.title(), "in_list_view": 1}
                for f in fields
            ],
            "permissions": [{"role": "System Manager", "read": 1, "write": 1, "create": 1}],
        }
        (folder / "forge_ledger.json").write_text(json.dumps(doctype, indent=1))

    def migration_test(self) -> None:
        (self.repo / "migration_tests").mkdir()
        (self.repo / "migration_tests/test_clean_title.py").write_text(MIGRATION_TEST)

    def data_patch(self, text: str) -> None:
        patches = self.repo / "forge_pilot/patches"
        patches.mkdir()
        (patches / "__init__.py").touch()
        (patches / "clean_title.py").write_text(text)
        with (self.repo / "forge_pilot/patches.txt").open("a") as listed:
            listed.write("\nforge_pilot.patches.clean_title\n")

    def commit_file(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text)
        return self.commit()

    def commit(self) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "step")
        return git(self.repo, "rev-parse", "HEAD")

    def run(self, sha: str, gate: str = "bench", image: str = IMAGE, **env: str) -> Run:
        settings = {
            "FORGEZ_APP": "forge_pilot",
            "FORGEZ_SOURCE": "/checkout",
            "FORGEZ_SHA": sha,
            "FORGEZ_REPORT_DIR": "/out",
            "GITHUB_OUTPUT": "/out/github_output",
            "FORGEZ_BASE_SHA": self.base,
            "JOB_SECRET": "not-for-the-app",
            **env,
        }
        flags = [f"--env={key}={value}" for key, value in settings.items()]
        done = subprocess.run(
            ["docker", "run", "--rm", "--network=none", *LIMITS, *flags]
            + [f"--volume={self.repo}:/checkout:ro", f"--volume={self.out}:/out", image]
            + [f"/opt/forgez/ci/run_{gate}_tests.sh"],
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


def test_migration_with_a_data_patch(pilot: Pilot) -> None:
    pilot.doctype()
    pilot.base = pilot.commit()
    pilot.migration_test()
    red = pilot.run(pilot.commit(), "migration")
    assert (red.exit_code, red.environment) == (1, "environment=ok")
    assert red.report["migration"] == {"from": pilot.base, "patches": []}
    assert red.report["tests"]["total"] == 1

    pilot.doctype("clean_title")
    pilot.data_patch(DATA_PATCH)
    green = pilot.run(pilot.commit(), "migration")
    assert green.exit_code == 0
    assert green.report["migration"] == {
        "from": pilot.base,
        "patches": ["forge_pilot.patches.clean_title"],
    }
    assert green.report["tests"]["executed"] == 1

    # Later changes start from the new version, where that test no longer applies.
    pilot.base = git(pilot.repo, "rev-parse", "HEAD")
    later = pilot.run(pilot.commit_file("forge_pilot/later.py", ""), "migration")
    assert later.exit_code == 0
    assert later.report["tests"]["total"] == 0


def test_migration_that_raises_is_a_failure(pilot: Pilot) -> None:
    pilot.data_patch("def execute():\n    raise RuntimeError('broken patch')\n")
    run = pilot.run(pilot.commit(), "migration")
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert "broken patch" in run.output
    assert "bench migrate failed" in run.output


def test_migration_starts_where_the_branch_did(pilot: Pilot) -> None:
    """Work that reached the target branch later is not undone by the migration."""
    git(pilot.repo, "switch", "-qc", "feature")
    sha = pilot.commit_file("forge_pilot/normalize.py", "")
    git(pilot.repo, "switch", "-q", "main")
    started, pilot.base = pilot.base, pilot.commit_file("forge_pilot/later.py", "")
    git(pilot.repo, "switch", "-q", "feature")
    run = pilot.run(sha, "migration")
    assert run.exit_code == 0
    assert run.report["migration"]["from"] == started
    assert run.report["reason"] == "migrated twice; no new migration_tests check the data"


def test_migration_without_history_is_a_setup_failure(pilot: Pilot) -> None:
    pilot.base = "1" * 40
    run = pilot.run(git(pilot.repo, "rev-parse", "HEAD"), "migration")
    assert (run.exit_code, run.environment) == (2, "")


def test_first_push_to_a_new_repository_only_has_to_migrate(pilot: Pilot) -> None:
    """Gitea names the commit before a first push with zeros."""
    first, pilot.base = pilot.base, "0" * 40
    run = pilot.run(first, "migration")
    assert run.exit_code == 0
    assert run.report["migration"]["from"] == first


def test_browser_template_passes(pilot: Pilot) -> None:
    run = pilot.run(git(pilot.repo, "rev-parse", "HEAD"), "browser")
    assert (run.exit_code, run.environment) == (0, "environment=ok")
    assert run.report["tests"]["executed"] == 2


def test_browser_gate_runs_background_jobs(pilot: Pilot) -> None:
    pilot.write("api.py", JOB_API)
    (pilot.repo / "browser_tests/test_job.py").write_text(JOB_TEST)
    run = pilot.run(pilot.commit(), "browser")
    assert run.exit_code == 0
    assert run.report["tests"]["executed"] == 3


def test_browser_failures_are_reported(pilot: Pilot) -> None:
    (pilot.repo / "forge_pilot/www").mkdir()
    pilot.write("www/broken.html", "<h1>Page</h1><script>undefinedFunction()</script>")
    pilot.write("www/crash.py", "def get_context(context):\n    raise RuntimeError('page crash')\n")
    pilot.write("www/crash.html", "<h1>Never shown</h1>")
    (pilot.repo / "browser_tests/test_pages.py").write_text(PAGE_TESTS)
    run = pilot.run(pilot.commit(), "browser")
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert run.report["tests"]["total"] == 4
    assert len(run.report["tests"]["failed"]) == 2
    assert "undefinedFunction is not defined" in run.output
    assert "page crash" in run.output


def test_browser_gate_needs_tests(pilot: Pilot) -> None:
    shutil.rmtree(pilot.repo / "browser_tests")
    run = pilot.run(pilot.commit(), "browser")
    assert (run.exit_code, run.environment) == (1, "environment=ok")
    assert "no browser_tests directory" in run.output


def test_required_app_missing_from_the_image_is_a_setup_failure(pilot: Pilot) -> None:
    pilot.write("hooks.py", ERPNEXT_HOOKS)
    run = pilot.run(pilot.commit())
    assert (run.exit_code, run.environment) == (2, "")
    assert "the app requires erpnext" in run.output


@needs_erpnext
@pytest.mark.parametrize(
    ("gate", "executed"),
    [("bench", 1), ("migration", 0), ("browser", 2)],
)
def test_app_on_erpnext(pilot: Pilot, gate: str, executed: int) -> None:
    pilot.write("hooks.py", ERPNEXT_HOOKS)
    pilot.base = pilot.commit()
    pilot.write("test_journal.py", ERPNEXT_TEST)
    run = pilot.run(pilot.commit(), gate, ERPNEXT_IMAGE)
    assert (run.exit_code, run.environment) == (0, "environment=ok")
    assert run.report["tests"]["executed"] == executed
    assert [line.split()[0] for line in run.report["installed_apps"]] == [
        "frappe",
        "erpnext",
        "forge_pilot",
    ]
