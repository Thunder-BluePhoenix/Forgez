"""What people can ask of ForgeZ from this site.

Each call goes to the controller as the person who asked. Nothing changes here first: the pages
follow at the next sync, which these calls start.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt

from software_factory import mirror
from software_factory.access import as_person, readable_project, refuse
from software_factory.client import ControllerError
from software_factory.sync import enqueue

TASK_ACTIONS = ("approve", "retry", "recheck", "pause", "resume", "request-review", "cancel")
PROJECT_ACTIONS = ("pause", "resume", "halt")


def _ask(project: str, path: str, body: dict[str, Any] | None = None) -> Any:
    controller = as_person(project)
    try:
        answer = controller.post(path, body)
    except ControllerError as error:
        refuse(error)
    enqueue(project)
    return answer


@frappe.whitelist(methods=["POST"])
def act_on_work_order(
    name: str,
    action: str,
    revision: int | str = 0,
    note: str = "",
    rewrite_tests: int | str = 0,
    add_budget_usd: float | str = 0,
) -> dict[str, str]:
    order = frappe.get_doc("Factory Work Order", name)
    order.check_permission("read")
    if action not in TASK_ACTIONS:
        frappe.throw(_("Unknown action."))
    bodies: dict[str, Callable[[], dict[str, Any]]] = {
        # The revision this person saw. The controller refuses if the task has moved on.
        "approve": lambda: {"revision": cint(revision)},
        "retry": lambda: {
            "note": note,
            "rewrite_tests": bool(cint(rewrite_tests)),
            "add_budget_usd": flt(add_budget_usd),
        },
    }
    body = bodies[action]() if action in bodies else None
    task = _ask(order.project, f"/tasks/{order.task_id}/{action}", body)
    return {"state": task["state"]}


@frappe.whitelist(methods=["POST"])
def act_on_project(name: str, action: str) -> None:
    readable_project(name)
    if action not in PROJECT_ACTIONS:
        frappe.throw(_("Unknown action."))
    _ask(name, f"/project/{action}")


@frappe.whitelist(methods=["POST"])
def create_work_order(requirement: str, title: str, criteria: str | list[str]) -> str:
    """Send some of a requirement's criteria to ForgeZ as a draft. Returns the work order's name."""
    doc = frappe.get_doc("Factory Requirement", requirement)
    doc.check_permission("write")
    if doc.dropped:
        frappe.throw(_("This requirement was dropped."))
    chosen = frappe.parse_json(criteria)
    known = [row.criterion for row in doc.criteria]
    if not chosen or not set(chosen) <= set(known):
        frappe.throw(_("Choose at least one of the requirement's criteria."))
    body = {
        "title": title.strip(),
        "requirement": doc.details,
        "acceptance": [criterion for criterion in known if criterion in chosen],
        # The same until this work order shows up here, so asking twice makes one draft.
        "reference": f"{doc.name}/{_next_number(doc.name)}",
    }
    task = _ask(doc.project, "/tasks", body)
    return mirror.work_order_name(doc.project, task["key"])


def _next_number(requirement: str) -> int:
    used = frappe.get_all(
        "Factory Work Order", filters={"requirement": requirement}, pluck="reference"
    )
    return max((int(ref.rpartition("/")[2]) for ref in used), default=0) + 1


@frappe.whitelist(methods=["POST"])
def sync_now(project: str) -> None:
    readable_project(project)
    enqueue(project)
