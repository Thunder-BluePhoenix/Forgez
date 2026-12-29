"""One line for each criterion: what was done for it, and what proves that."""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _

from software_factory import mirror


def execute(filters: dict[str, Any] | None = None) -> tuple[list[Any], list[Any]]:
    return _columns(), _rows(filters or {})


def _columns() -> list[dict[str, Any]]:
    def column(name: str, label: str, width: int, **more: Any) -> dict[str, Any]:
        return {"fieldname": name, "label": label, "width": width, "fieldtype": "Data", **more}

    def link(name: str, label: str, doctype: str) -> dict[str, Any]:
        return column(name, label, 150, fieldtype="Link", options=doctype)

    return [
        link("requirement", _("Requirement"), "Factory Requirement"),
        link("project", _("Project"), "Factory Project"),
        column("status", _("Status"), 110),
        column("criterion", _("Criterion"), 340),
        link("work_order", _("Work order"), "Factory Work Order"),
        column("state", _("State"), 140),
        column("qa", _("QA"), 90),
        column("ci", _("Required checks"), 130),
        column("approved_by", _("Approved by"), 110),
        column("pull", _("Pull request"), 100),
        column("commit", _("Commit"), 110),
    ]


def _rows(filters: dict[str, Any]) -> list[dict[str, Any]]:
    wanted = {k: filters[k] for k in ("project", "status") if filters.get(k)}
    if filters.get("requirement"):
        wanted["name"] = filters["requirement"]
    # get_list applies the person's permissions. The rest belongs to what it returns.
    requirements = frappe.get_list(
        "Factory Requirement",
        filters=wanted,
        fields=["name", "project", "status"],
        order_by="name",
        limit=0,
    )
    names = [r.name for r in requirements]
    criteria = _by_parent(
        "Factory Requirement Criterion",
        "parent",
        names,
        ["criterion"],
        {"parenttype": "Factory Requirement"},
        "idx",
    )
    orders = _by_parent(
        "Factory Work Order",
        "requirement",
        names,
        ["name", "task_id", "state", "acceptance", "qa_findings", "head_sha", "pr_number"],
    )
    order_names = [order.name for found in orders.values() for order in found]
    checks = _by_parent(
        "Factory CI Result",
        "work_order",
        order_names,
        ["commit_sha", "result"],
        {"check_role": "required"},
    )
    approvals = _by_parent(
        "Factory Approval", "work_order", order_names, ["approver"], order_by="decided_at"
    )
    rows = []
    for requirement in requirements:
        texts = [row.criterion for row in criteria.get(requirement.name, [])]
        covered = mirror.coverage(texts, orders.get(requirement.name, []))
        for text, order in zip(texts, covered, strict=True):
            row = {
                "requirement": requirement.name,
                "project": requirement.project,
                "status": requirement.status,
                "criterion": text,
            }
            if order:
                row |= _evidence(
                    text, order, checks.get(order.name, []), approvals.get(order.name, [])
                )
            rows.append(row)
    return rows


def _evidence(text: str, order: Any, checks: list[Any], approvals: list[Any]) -> dict[str, Any]:
    number = json.loads(order.acceptance).index(text) + 1
    found = {f["criterion"]: f["result"] for f in json.loads(order.qa_findings or "[]")}
    # Only the commit that the task has now. What passed before it proves nothing about it.
    results = [c.result for c in checks if c.commit_sha == order.head_sha]
    return {
        "work_order": order.name,
        "state": order.state,
        "qa": found.get(number, ""),
        "ci": _("{0} of {1} passed").format(results.count("success"), len(results))
        if results
        else "",
        "approved_by": approvals[-1].approver if approvals else "",
        "pull": f"#{order.pr_number}" if order.pr_number else "",
        "commit": (order.head_sha or "")[:10],
    }


def _by_parent(
    doctype: str,
    link: str,
    names: list[str],
    fields: list[str],
    filters: dict[str, Any] | None = None,
    order_by: str = "creation",
) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {}
    if names:
        for row in frappe.get_all(
            doctype,
            filters={link: ("in", names), **(filters or {})},
            fields=[link, *fields],
            order_by=order_by,
        ):
            grouped.setdefault(row[link], []).append(row)
    return grouped
