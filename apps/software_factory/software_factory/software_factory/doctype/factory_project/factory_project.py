from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

from software_factory.client import Controller, ControllerError, check_url
from software_factory.sync import enqueue

# Only a sync writes these.
REPORTED = (
    "state",
    "stop_reason",
    "repo",
    "month_spent_usd",
    "month_budget_usd",
    "last_synced_at",
    "last_error",
    "version",
)


class FactoryProject(Document):
    def validate(self) -> None:
        old = None if self.is_new() else frappe.db.get_value(self.doctype, self.name, "*")
        for field in REPORTED:
            self.set(field, old[field] if old else None)
        try:
            self.controller_url = check_url(self.controller_url)
        except ValueError as error:
            frappe.throw(_("Controller address: {0}").format(error))
        if self.following:
            self._check_connection()

    def _check_connection(self) -> None:
        token = self.reader_token
        if self.is_dummy_password(token):
            token = self.get_password("reader_token")
        try:
            me = Controller(self.controller_url, token).get("/me")
        except ControllerError as error:
            message = frappe.utils.escape_html(str(error))
            frappe.throw(_("ForgeZ: {0}").format(message), title=_("Not connected"))
        if me["project"] != self.project_id:
            frappe.throw(_("That controller runs another project."))
        if me["access"] != "read":
            # This site needs no more, and whoever runs its server can read the token.
            frappe.throw(_("Use the token of an operator with read access only."))

    def on_update(self) -> None:
        if self.following:
            enqueue(self.name)

    def onload(self) -> None:
        from software_factory.access import signed_in

        self.set_onload("signed_in", signed_in(self.name))
