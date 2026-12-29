from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document

from software_factory import mirror
from software_factory.access import signed_in

# What the controller accepts. See NewTask in controller/api.py.
MAX_DETAILS = 20_000
MAX_CRITERIA = 50


class FactoryRequirement(Document):
    def validate(self) -> None:
        self.details = self.details.strip()
        for row in self.criteria:
            row.criterion = row.criterion.strip()
        criteria = [row.criterion for row in self.criteria]
        if len(set(criteria)) != len(criteria):
            frappe.throw(_("Two acceptance criteria are the same."))
        if len(self.details) > MAX_DETAILS or len(criteria) > MAX_CRITERIA:
            frappe.throw(
                _("Use at most {0} characters and {1} criteria.").format(MAX_DETAILS, MAX_CRITERIA)
            )
        orders = self.work_orders()
        self._keep_what_agents_work_on(orders)
        self.status = mirror.requirement_status(criteria, orders, bool(self.dropped))

    def _keep_what_agents_work_on(self, orders: list[dict[str, Any]]) -> None:
        open_orders = [o.name for o in orders if o.state not in mirror.FINISHED]
        old = self.get_doc_before_save()
        if old and open_orders and _scope(old) != _scope(self):
            frappe.throw(
                _("Finish or cancel {0} first. It works with the text it was given.").format(
                    ", ".join(open_orders)
                )
            )

    def work_orders(self) -> list[dict[str, Any]]:
        if self.is_new():
            return []
        return frappe.get_all(
            "Factory Work Order",
            filters={"requirement": self.name},
            fields=["name", "task_id", "title", "state", "acceptance", "pr_url"],
            order_by="task_id",
        )

    def refresh_status(self) -> None:
        criteria = [row.criterion for row in self.criteria]
        status = mirror.requirement_status(criteria, self.work_orders(), bool(self.dropped))
        if status != self.status:
            self.db_set("status", status, update_modified=False)

    def onload(self) -> None:
        orders = self.work_orders()
        covered = mirror.coverage([row.criterion for row in self.criteria], orders)
        self.set_onload(
            "coverage",
            [order and {k: order[k] for k in ("name", "state", "pr_url")} for order in covered],
        )
        self.set_onload("signed_in", signed_in(self.project))


def _scope(doc: Document) -> tuple[Any, ...]:
    return doc.project, doc.details, [row.criterion for row in doc.criteria]
