from __future__ import annotations

import frappe
from frappe.utils import add_to_date, now_datetime

from software_factory.access import signed_in
from software_factory.copies import Copy

STALE_MINUTES = 5


class FactoryWorkOrder(Copy):
    def onload(self) -> None:
        synced = frappe.db.get_value("Factory Project", self.project, "last_synced_at")
        limit = add_to_date(now_datetime(), minutes=-STALE_MINUTES)
        self.set_onload("stale", not synced or synced < limit)
        self.set_onload("signed_in", signed_in(self.project))
