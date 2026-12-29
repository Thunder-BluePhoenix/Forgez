"""What each record of the controller looks like on the site. Nothing here needs a Frappe site.

Times stay in seconds since 1970 here. ``software_factory.sync`` turns them into the site's time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

Row = dict[str, Any]

FINISHED = ("MERGED", "CANCELLED")
# Nothing moves until a person does something.
WAITS_FOR_PERSON = ("DRAFT", "REVIEW_PENDING", "BLOCKED", "ESCALATED")
# CI can report on these without any change that the controller would announce.
IN_CI = ("RED_PENDING", "CI_PENDING")

RESULTS = {"met": "Met", "not_met": "Not met", "unclear": "Unclear"}


def digest(record: Any) -> str:
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def web_url(value: str | None) -> str:
    """Only web addresses become links, whatever the data says."""
    return value if value and value.startswith(("https://", "http://")) else ""


def requirement_of(reference: str) -> str:
    """``FREQ-00012/3`` is the third work order of FREQ-00012."""
    name, slash, number = reference.rpartition("/")
    return name if slash and number.isdigit() else ""


def work_order_name(project: str, key: str) -> str:
    return f"{project}-{key}"


def work_order(task: Row) -> Row:
    return {
        "task_id": task["id"],
        "task_key": task["key"],
        "title": task["title"],
        "details": task["requirement"],
        "acceptance": json.dumps(task["acceptance"]),
        "reference": task.get("reference") or "",
        "state": task["state"],
        "stopped_in": task.get("stopped_in") or "",
        "waits_for": task.get("waits_for") or "",
        "reason": task["reason"],
        "next_step": task["next_kind"],
        "paused": int(task["paused"]),
        "revision": task["revision"],
        "created_by": task["created_by"],
        "branch": task["branch"],
        "head_sha": task["head_sha"] or "",
        "pr_number": task["pr_number"] or 0,
        "pr_url": web_url(task["pr_url"]),
        "qa_findings": json.dumps(findings(task)),
        "repair_attempts": task["repair_attempts"],
        "review_rounds": task["review_rounds"],
        "budget_usd": task["budget_usd"],
        "cost_usd": task["cost_usd"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
    }


def findings(task: Row) -> list[Row]:
    """What QA found for each criterion, if it looked at the commit the task has now."""
    if not task["qa_report"] or task["qa_sha"] != task["head_sha"]:
        return []
    return [
        {
            "criterion": f["criterion"],
            "result": RESULTS.get(f["result"], f["result"]),
            "evidence": f["evidence"],
        }
        for f in json.loads(task["qa_report"])["report"]["findings"]
    ]


def agent_run(attempt: Row) -> Row:
    usage = json.loads(attempt["usage"])
    return {
        "number": attempt["number"],
        "kind": attempt["kind"],
        "role": attempt["role"],
        "model": attempt["model"],
        "outcome": attempt["outcome"] or "running",
        "verdict": attempt.get("verdict") or "",
        "summary": attempt["summary"],
        "head_sha": attempt["head_sha"] or "",
        "cost_usd": attempt["cost_usd"],
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "started_at": attempt["started_at"],
        "finished_at": attempt["finished_at"],
    }


def approval(row: Row) -> Row:
    return {
        "approver": row["approver"],
        "decision": row["decision"],
        "scope_digest": row["scope_digest"],
        "decided_at": row["created_at"],
    }


def ci_result(check: Row, sha: str) -> Row:
    return {
        "check_name": check["context"],
        "commit_sha": sha,
        "result": check["state"],
        "check_role": check["role"],
        "description": check["description"],
        "url": web_url(check["url"]),
    }


def audit_event(entry: Row) -> Row:
    return {
        "event_id": entry["id"],
        "happened_at": entry["at"],
        "actor": entry["actor"],
        "from_state": entry["from_state"],
        "to_state": entry["to_state"],
        "revision": entry["revision"],
        "head_sha": entry["head_sha"] or "",
        "reason": entry["reason"],
        "handoff": entry["handoff"] or "",
    }


def model_policy(role: Row) -> Row:
    return {
        "role": role["role"],
        "choose": role["choose"],
        "next_profile": role["next"],
        "why": role["why"],
        "models": [
            {
                "profile": m["profile"],
                "model": m["model"],
                "billing": m["billing"] or "",
                "resting": int(m["resting"]),
                "runs": m["runs"],
                "good": m["good"],
                "bad": m["bad"],
                "cost_usd": m["cost_usd"],
            }
            for m in role["models"]
            if m["approved"]
        ],
    }


def coverage(criteria: list[str], orders: list[Row]) -> list[Row | None]:
    """For each criterion, the work order that has come furthest with it, if any has it.

    A work order carries the exact text a person approved, so a criterion that was changed
    afterwards is no longer covered.
    """
    found = []
    for criterion in criteria:
        holds = [
            order
            for order in orders
            if order["state"] != "CANCELLED" and criterion in json.loads(order["acceptance"])
        ]
        found.append(max(holds, key=lambda o: (o["state"] == "MERGED", o["task_id"]), default=None))
    return found


def requirement_status(criteria: list[str], orders: list[Row], dropped: bool) -> str:
    states = {order["state"] for order in orders} - {"CANCELLED"}
    if dropped:
        return "Dropped"
    if not states:
        return "Open"
    if states & set(WAITS_FOR_PERSON):
        return "Needs a person"
    if states != {"MERGED"}:
        return "In progress"
    done = all(order is not None for order in coverage(criteria, orders))
    return "Done" if done else "Partly done"
