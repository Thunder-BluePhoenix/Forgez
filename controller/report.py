"""What each task took, worked out from the audit trail and the attempts."""

from __future__ import annotations

import json
from typing import Any

from controller.states import State
from controller.store import Store, task_key

# Where a task goes from CI once CI has judged the code. Anything else is no verdict.
PASSED = {State.REVIEW_PENDING, State.QUEUED}
FAILED = {State.FIX_REQUIRED}


def report(store: Store) -> dict[str, Any]:
    tasks = [_task(store, task) for task in store.tasks()]
    judged = [t["first_pass"] for t in tasks if t["first_pass"] is not None]
    models: dict[str, dict[str, float]] = {}
    for task in tasks:
        for model, used in task["models"].items():
            total = models.setdefault(model, dict.fromkeys(used, 0))
            for name, value in used.items():
                total[name] += value
    return {
        "tasks": tasks,
        "merged": sum(t["state"] == State.MERGED for t in tasks),
        "first_pass_ci_rate": sum(judged) / len(judged) if judged else None,
        "models": models,
    }


def _task(store: Store, task: dict[str, Any]) -> dict[str, Any]:
    trail = [row for row in store.audit(task["id"]) if row["from_state"] != row["to_state"]]
    first_pass, passed_sha, approved_at = None, None, None
    review_seconds, repairs = 0.0, 0
    review_since: float | None = None
    for row in trail:
        state = row["to_state"]
        if state == State.APPROVED:
            approved_at = row["at"]
        if (
            first_pass is None
            and row["from_state"] == State.CI_PENDING
            and state in PASSED | FAILED
        ):
            first_pass = state in PASSED
        if row["from_state"] == State.REVIEW_PENDING and review_since is not None:
            review_seconds += row["at"] - review_since
            review_since = None
        if state == State.REVIEW_PENDING:
            review_since, passed_sha = row["at"], row["head_sha"]
        repairs += row["from_state"] == State.FIX_REQUIRED and state == State.QUEUED
    models: dict[str, dict[str, float]] = {}
    for attempt in store.attempts(task["id"]):
        used = models.setdefault(
            attempt["model"], {"runs": 0, "cost_usd": 0, "input_tokens": 0, "output_tokens": 0}
        )
        used["runs"] += 1
        used["cost_usd"] += attempt["cost_usd"]
        usage = json.loads(attempt["usage"])
        for name in ("input_tokens", "output_tokens"):
            used[name] += usage.get(name, 0)
    return {
        "task": task_key(task["id"]),
        "title": task["title"],
        "state": task["state"],
        # From approval to merge. An open task has no duration yet.
        "seconds": trail[-1]["at"] - approved_at
        if approved_at is not None and task["state"] == State.MERGED
        else None,
        "first_pass": first_pass,
        "repairs": repairs,
        "review_seconds": review_seconds,
        "cost_usd": task["cost_usd"],
        "models": models,
        "tests_passed_on": passed_sha,
        "tests_passed_and_merged": task["state"] == State.MERGED and passed_sha == task["head_sha"],
    }
