"""Run files from an app's migration_tests/. Runs with the Bench's Python, as the frappe user.

seed: on the old version, call before_migrate() of every file that has one.
check: on the migrated site, run the test cases.
"""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path

import frappe
import xmlrunner


def seed(modules: list[str]) -> None:
    for name in modules:
        before_migrate = getattr(importlib.import_module(name), "before_migrate", None)
        if before_migrate:
            print(f"{name}: before_migrate")
            before_migrate()
            frappe.db.commit()


def check(modules: list[str], junit: Path) -> int:
    frappe.flags.in_test = True
    suite = unittest.defaultTestLoader.loadTestsFromNames(modules)
    with junit.open("wb") as output:
        result = xmlrunner.XMLTestRunner(output=output, verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main(step: str, site: str, results: Path, files: list[str]) -> int:
    sys.path.insert(0, str(results / "migration_tests"))
    modules = [Path(file).stem for file in files]
    frappe.init(site)
    frappe.connect()
    try:
        if step == "seed":
            seed(modules)
            return 0
        return check(modules, results / "junit.xml")
    finally:
        frappe.destroy()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4:]))
