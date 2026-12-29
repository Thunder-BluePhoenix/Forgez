"""Copy what a controller reports to this site.

The controller owns every task. This only reads from it, and replaces the site's copies: lose them
and the next sync brings them back. One job per project runs at a time.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cstr, get_system_timezone, now_datetime

from software_factory import mirror
from software_factory.access import connect
from software_factory.client import Controller, ControllerError

ORDER = "Factory Work Order"
RUN = "Factory Agent Run"
CHECK = "Factory CI Result"
APPROVAL = "Factory Approval"
POLICY = "Factory Model Policy"
EVENT = "Factory Audit Event"

# In an order in which they can be deleted.
OF_ORDER = (EVENT, APPROVAL, CHECK, RUN)


def enqueue_all() -> None:
    for project in frappe.get_all("Factory Project", filters={"following": 1}, pluck="name"):
        enqueue(project)


def enqueue(project: str) -> None:
    frappe.enqueue(
        "software_factory.sync.sync_project",
        project=project,
        queue="short",
        job_id=f"forgez-sync-{project}",
        deduplicate=True,
        enqueue_after_commit=True,
    )


def sync_project(project: str) -> None:
    doc = frappe.get_doc("Factory Project", project)
    if not doc.following:
        return
    try:
        controller = connect(doc.name, doc.get_password("reader_token"))
        with writing():
            warning = Sync(doc, controller).run()
        doc.db_set({"last_synced_at": now_datetime(), "last_error": warning}, update_modified=False)
    except ControllerError as error:
        frappe.db.rollback()
        doc.db_set("last_error", cstr(error), update_modified=False)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(f"Sync of {project} failed")
        doc.db_set("last_error", "The sync failed. See the Error Log.", update_modified=False)


@contextmanager
def writing() -> Iterator[None]:
    """Copies refuse every change that does not come from here."""
    before = frappe.flags.forgez_sync
    frappe.flags.forgez_sync = True
    try:
        yield
    finally:
        frappe.flags.forgez_sync = before


class Sync:
    def __init__(self, project: Any, controller: Controller) -> None:
        self.project = project
        self.controller = controller
        self.zone = ZoneInfo(get_system_timezone())
        self.warnings: list[str] = []
        self.requirements: set[str] = set()

    def run(self) -> str:
        """Returns a warning if something is missing that the next sync has to fetch."""
        # Read before the rest, so that a change during this sync shows up at the next one.
        version = self.controller.get("/version")["version"]
        self._project()
        known = {
            row.name: row
            for row in frappe.get_all(
                ORDER,
                filters={"project": self.project.name},
                fields=["name", "digest", "created_at", "state", "requirement"],
            )
        }
        waits_for_ci = any(row.state in mirror.IN_CI for row in known.values())
        if version != self.project.version or waits_for_ci:
            self._tasks(known)
            self._audit()
            self._models()
            for name in self.requirements:
                frappe.get_doc("Factory Requirement", name).refresh_status()
            seen = "" if self.warnings else version
            self.project.db_set("version", seen, update_modified=False)
        return "; ".join(self.warnings)

    def _project(self) -> None:
        found = self.controller.get("/project")
        if found["id"] != self.project.name:
            raise ControllerError(f"this controller runs {found['id']}, not {self.project.name}")
        state = "Stopped" if found["halted"] else "Paused" if found["paused"] else "Running"
        values = {
            "state": state,
            "stop_reason": found["halted"],
            "repo": found["repo"],
            "month_budget_usd": found["month"]["budget_usd"] or 0,
            "month_spent_usd": found["month"]["spent_usd"],
        }
        if any(self.project.get(name) != value for name, value in values.items()):
            self.project.db_set(values, update_modified=False, notify=True)

    # Work orders and what belongs to them

    def _tasks(self, known: dict[str, Any]) -> None:
        tasks = self.controller.get("/tasks")
        listed = {mirror.work_order_name(self.project.name, task["key"]): task for task in tasks}
        for name, row in known.items():
            task = listed.get(name)
            # A controller restored from a backup can have lost a task and used its number again.
            if task is None or self._time(task["created_at"]) != row.created_at:
                self._forget(name)
                self.requirements.add(row.requirement or "")
        for name, task in listed.items():
            row = known.get(name)
            digest = mirror.digest(task)
            changed = row is None or row.digest != digest or not frappe.db.exists(ORDER, name)
            if changed:
                self._work_order(name, task)
            if task["pr_number"] and (changed or task["state"] in mirror.IN_CI):
                if not self._checks(name, task):
                    digest = ""  # fetch it again
            if changed or not digest:
                frappe.db.set_value(ORDER, name, "digest", digest, update_modified=False)
        self.requirements.discard("")

    def _work_order(self, name: str, listed: dict[str, Any]) -> None:
        # The list has "stopped_in", and the task by itself has its runs.
        task = listed | self.controller.get(f"/tasks/{listed['id']}")
        values = mirror.work_order(task)
        requirement = mirror.requirement_of(values["reference"])
        if requirement and frappe.db.exists(
            "Factory Requirement", {"name": requirement, "project": self.project.name}
        ):
            values["requirement"] = requirement
            self.requirements.add(requirement)
        self._put(ORDER, name, values)
        for attempt in task["attempts"]:
            run = mirror.agent_run(attempt) | {"work_order": name}
            self._put(RUN, f"{name}-{attempt['number']}", run)
        for row in task.get("approvals", []):
            approval = mirror.approval(row) | {"work_order": name}
            self._put(APPROVAL, f"{self.project.name}-{row['id']}", approval)

    def _checks(self, name: str, task: dict[str, Any]) -> bool:
        try:
            pull = self.controller.get(f"/tasks/{task['id']}/pull")
        except ControllerError as error:
            if error.status not in (404, 502):
                raise
            self.warnings.append(f"no CI results for {task['key']}: {error}")
            return False
        for check in pull["checks"]:
            values = mirror.ci_result(check, task["head_sha"]) | {"work_order": name}
            key = mirror.digest([name, task["head_sha"], check["context"]])[:20]
            self._put(CHECK, key, values)
        return True

    def _forget(self, name: str) -> None:
        for doctype in OF_ORDER:
            for child in frappe.get_all(doctype, filters={"work_order": name}, pluck="name"):
                self._delete(doctype, child)
        self._delete(ORDER, name)

    # The audit trail and the models

    def _audit(self) -> None:
        last = frappe.get_all(
            EVENT,
            filters={"project": self.project.name},
            fields=["name", "event_id", "happened_at"],
            order_by="event_id desc",
            limit=1,
        )
        after = last[0].event_id if last else 0
        if last:
            # Ask for the last one again. A restored controller has something else there.
            entries = self.controller.audit_after(after - 1)
            same = entries and entries[0]["id"] == after
            if same and self._time(entries[0]["at"]) == last[0].happened_at:
                entries = entries[1:]
            else:
                filters = {"project": self.project.name}
                for name in frappe.get_all(EVENT, filters=filters, pluck="name"):
                    self._delete(EVENT, name)
                entries = self.controller.audit_after(0)
        else:
            entries = self.controller.audit_after(0)
        for entry in entries:
            key = f"FZ-{entry['task_id']:03d}"
            order = mirror.work_order_name(self.project.name, key)
            if not frappe.db.exists(ORDER, order):
                break  # made during this sync; the next one gets the task first
            values = mirror.audit_event(entry) | {"work_order": order}
            self._put(EVENT, f"{self.project.name}-{entry['id']}", values)

    def _models(self) -> None:
        roles = self.controller.get("/models")["roles"]
        names = set()
        for role in roles:
            name = f"{self.project.name}-{role['role']}"
            names.add(name)
            self._put(POLICY, name, mirror.model_policy(role))
        for name in frappe.get_all(POLICY, {"project": self.project.name}, pluck="name"):
            if name not in names:
                self._delete(POLICY, name)

    # Writing

    def _time(self, seconds: float | None) -> datetime | None:
        if seconds is None:
            return None
        return datetime.fromtimestamp(round(seconds, 6), self.zone).replace(tzinfo=None)

    def _put(self, doctype: str, name: str, values: dict[str, Any]) -> None:
        """Insert the copy, or save it if something in it changed."""
        meta = frappe.get_meta(doctype)
        values = {**values, "project": self.project.name}
        for field, value in values.items():
            df = meta.get_field(field)
            if df.fieldtype == "Datetime":
                values[field] = self._time(value)
            elif df.fieldtype in ("Data", "Select"):
                values[field] = cstr(value)[: df.length or 140]
        if not frappe.db.exists(doctype, name):
            doc = frappe.get_doc({"doctype": doctype, **values})
            doc.insert(ignore_permissions=True, set_name=name)
            return
        doc = frappe.get_doc(doctype, name)
        if any(self._differs(doc.get(field), value) for field, value in values.items()):
            doc.update(values)
            doc.save(ignore_permissions=True)

    @staticmethod
    def _differs(old: Any, new: Any) -> bool:
        if isinstance(new, list):
            return len(old) != len(new) or any(
                row.get(k) != v for row, one in zip(old, new, strict=True) for k, v in one.items()
            )
        return (old or None) != (new or None)

    @staticmethod
    def _delete(doctype: str, name: str) -> None:
        frappe.delete_doc(
            doctype, name, force=True, ignore_permissions=True, delete_permanently=True
        )
