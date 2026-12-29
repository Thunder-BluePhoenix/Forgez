"""What a site has installed. Runs with the Bench's Python, in its sites directory.

``python site_probe.py SITE APP OUTPUT``
"""

import json
import sys
from pathlib import Path

import frappe
from frappe.modules.patch_handler import executed, get_patches_from_app


def main(site: str, app: str, output: Path) -> None:
    frappe.init(site)
    frappe.connect()
    try:
        installed = app in frappe.get_installed_apps()
        pending = [p for p in get_patches_from_app(app) if not executed(p)] if installed else []
        found = {
            "is_staging": bool(frappe.conf.get("forgez_staging")),
            "installed": installed,
            "patches": frappe.get_all("Patch Log", {"skipped": 0}, pluck="patch", limit=0),
            "pending": pending,
        }
    finally:
        frappe.destroy()
    output.write_text(json.dumps(found))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
