"""Who acts in ForgeZ when someone on this site presses a button.

Each person signs in to a project with their own ForgeZ token, so the controller decides what they
may do and its audit trail names them. The site keeps only the session made with that token.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import escape_html, now_datetime
from frappe.utils.password import get_decrypted_password

from software_factory.client import Controller, ControllerError

ROLES = {"Factory Viewer", "Factory User", "Factory Manager", "System Manager"}


def can_open_app() -> bool:
    return bool(ROLES & set(frappe.get_roles()))


def sign_in_name(project: str) -> str:
    return f"{project}-{frappe.session.user}"


def signed_in(project: str) -> dict[str, str] | None:
    """The person's name and access level in ForgeZ, while their session lasts."""
    return frappe.db.get_value(
        "Factory Sign In",
        {"name": sign_in_name(project), "expires_at": (">", now_datetime())},
        ["operator", "access", "expires_at"],
        as_dict=True,
    )


def as_person(project: str) -> Controller:
    """The project's controller, with the session of whoever sent this request."""
    if not signed_in(project):
        frappe.throw(_("Sign in to ForgeZ first."), frappe.PermissionError)
    session = get_decrypted_password("Factory Sign In", sign_in_name(project), "session")
    return Controller(frappe.db.get_value("Factory Project", project, "controller_url"), session)


def refuse(error: ControllerError) -> None:
    """Show why the controller refused. Its words can contain text that an agent wrote."""
    message = escape_html(str(error))
    if error.status == 401:
        message = _("ForgeZ does not know this sign-in. Sign in again.")
    frappe.throw(_("ForgeZ: {0}").format(message), title=_("Not done"))


def readable_project(project: str) -> Any:
    doc = frappe.get_doc("Factory Project", project)
    doc.check_permission("read")
    return doc


@frappe.whitelist(methods=["POST"])
def sign_in(project: str, token: str) -> dict[str, Any]:
    doc = readable_project(project)
    try:
        made = Controller(doc.controller_url, token.strip()).post("/sessions")
        me = Controller(doc.controller_url, made["token"]).get("/me")
    except ControllerError as error:
        if error.status == 401:
            frappe.throw(_("ForgeZ does not know this token."), title=_("Not signed in"))
        refuse(error)
    if me["project"] != doc.name:
        frappe.throw(_("That controller runs another project."))
    values = {
        "user": frappe.session.user,
        "project": doc.name,
        "session": made["token"],
        "operator": me["name"],
        "access": me["access"],
        "expires_at": now_datetime() + timedelta(seconds=made["expires_in"]),
    }
    name = sign_in_name(doc.name)
    if frappe.db.exists("Factory Sign In", name):
        frappe.get_doc("Factory Sign In", name).update(values).save(ignore_permissions=True)
    else:
        frappe.get_doc({"doctype": "Factory Sign In", **values}).insert(ignore_permissions=True)
    return {"operator": me["name"], "access": me["access"]}


@frappe.whitelist(methods=["POST"])
def sign_out(project: str) -> None:
    readable_project(project)
    if signed_in(project):
        try:
            as_person(project).delete("/sessions/current")
        except ControllerError as error:
            # An unknown session has ended. Otherwise it would still work, so keep it and say so.
            if error.status != 401:
                refuse(error)
    frappe.delete_doc(
        "Factory Sign In",
        sign_in_name(project),
        ignore_permissions=True,
        ignore_missing=True,
        delete_permanently=True,
    )
