"""Make a new site ready for an app. Runs with the Bench's Python, as the frappe user."""

from __future__ import annotations

import importlib
import sys

import frappe
from frappe.installer import parse_required_app_name
from frappe.utils import getdate


def required_apps(app: str) -> None:
    hooks = importlib.import_module(f"{app}.hooks")
    for requirement in getattr(hooks, "required_apps", []):
        print(parse_required_app_name(requirement))


def complete_setup(site: str) -> None:
    from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

    frappe.init(site)
    frappe.connect()
    if not frappe.is_setup_complete():
        year = getdate().year
        setup_complete(
            {
                "language": "English",
                "country": "United States",
                "timezone": "America/New_York",
                "currency": "USD",
                "full_name": "Forge Tester",
                "email": "tester@example.com",
                "password": frappe.generate_hash(),
                "enable_telemetry": 0,
                # ERPNext uses these, and Frappe alone ignores them.
                "company_name": "Forge Test Company",
                "company_abbr": "FTC",
                "chart_of_accounts": "Standard",
                "fy_start_date": f"{year}-01-01",
                "fy_end_date": f"{year}-12-31",
            }
        )
        frappe.db.commit()
        if not frappe.is_setup_complete():
            raise SystemExit(f"the setup wizard did not finish: {frappe.local.response}")
    frappe.destroy()


if __name__ == "__main__":
    {"required-apps": required_apps, "complete-setup": complete_setup}[sys.argv[1]](sys.argv[2])
