"""The base of every record that the controller owns and this site only shows."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class Copy(Document):
    """Read-only, also for Administrator. Change it in ForgeZ; the next sync brings it here."""

    def _only_sync(self) -> None:
        if not frappe.flags.forgez_sync:
            frappe.throw(_("ForgeZ owns this record, so it cannot be changed here."))

    def validate(self) -> None:
        self._only_sync()

    def on_trash(self) -> None:
        self._only_sync()

    def before_rename(self, *_args: object, **_kwargs: object) -> None:
        self._only_sync()
