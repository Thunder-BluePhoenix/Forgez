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

from software_factory.client import Controller, ControllerError, check_url

ROLES = {"Factory Viewer", "Factory User", "Factory Manager", "System Manager"}


def can_open_app() -> bool:
    return bool(ROLES & set(frappe.get_roles()))


def connect(project: str, token: str) -> Controller:
    """The project's controller. Every token this app sends goes through here.

    Its address is in the site's configuration, which only the server's administrator can change.
    """
    addresses = frappe.conf.get("forgez_controllers") or {}
    if project not in addresses:
        raise ControllerError(
            f"the server's administrator has to add {project} to forgez_controllers first"
        )
    try:
        return Controller(check_url(addresses[project]), token)
    except ValueError as error:
        raise ControllerError(f"forgez_controllers: {error}") from error


def _sign_in_of(project: str) -> dict[str, str]:
    return {"project": project, "user": frappe.session.user}


def signed_in(project: str) -> dict[str, str] | None:
    """The person's name and access level in ForgeZ, while their session lasts."""
    return frappe.db.get_value(
        "Factory Sign In",
        {**_sign_in_of(project), "expires_at": (">", now_datetime())},
        ["name", "operator", "access", "expires_at"],
        as_dict=True,
    )


def as_person(project: str) -> Controller:
    """The project's controller, with the session of whoever sent this request."""
    mine = signed_in(project)
    if not mine:
        frappe.throw(_("Sign in to ForgeZ first."), frappe.PermissionError)
    session = get_decrypted_password("Factory Sign In", mine.name, "session")
    try:
        return connect(project, session)
    except ControllerError as error:
        refuse(error)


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
        made = connect(doc.name, token.strip()).post("/sessions")
        me = connect(doc.name, made["token"]).get("/me")
    except ControllerError as error:
        if error.status == 401:
            frappe.throw(_("ForgeZ does not know this token."), title=_("Not signed in"))
        refuse(error)
    if me["project"] != doc.name:
        frappe.throw(_("That controller runs another project."))
    values = {
        **_sign_in_of(doc.name),
        "session": made["token"],
        "operator": me["name"],
        "access": me["access"],
        "expires_at": now_datetime() + timedelta(seconds=made["expires_in"]),
    }
    name = frappe.db.exists("Factory Sign In", _sign_in_of(doc.name))
    if name:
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
    for name in frappe.get_all("Factory Sign In", _sign_in_of(project), pluck="name"):
        frappe.delete_doc("Factory Sign In", name, ignore_permissions=True, delete_permanently=True)
