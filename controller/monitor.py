"""Watches the engine: what to measure, and when to call a person.

An alert is raised once, when its condition starts, and cleared once, after the
condition has been gone for a while. The Discord bridge reads both from
``GET /alerts``. Without the bridge they are only in the log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from controller.backup import newest_backup
from controller.host import shortages
from controller.states import State
from controller.store import task_key

if TYPE_CHECKING:
    from controller.engine import Engine

log = logging.getLogger("forgez.monitor")

CHECK_SECONDS = 30
CLEAR_SECONDS = 300
STUCK_GRACE_SECONDS = 600
DELIVERY_TRIES = 5
# After this long without another try, a provider's failure is old news.
PROVIDER_ALERT_SECONDS = 86400


class Monitor:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.config = engine.config
        self.limits = engine.config.alerts
        self.store = engine.store
        self.started = self.store.clock()
        self.bridge_read_at: float | None = None
        self.bridge_place = 0
        self._next = 0.0
        self._seen: dict[str, float] = {}

    def bridge_read(self, after: int) -> None:
        self.bridge_read_at, self.bridge_place = self.store.clock(), after

    def watch(self) -> None:
        now = self.store.clock()
        if now < self._next:
            return
        self._next = now + CHECK_SECONDS
        problems = self.problems()
        raised = {alert["key"]: alert for alert in self.store.open_alerts()}
        for key, message in problems.items():
            self._seen[key] = now
            if key not in raised:
                log.warning("alert: %s", message)
                self.store.add_alert(key, "raised", message)
        for key, alert in raised.items():
            # After a restart, an alert counts as last seen now.
            if key not in problems and now - self._seen.setdefault(key, now) >= CLEAR_SECONDS:
                log.info("alert cleared: %s", alert["message"])
                self.store.add_alert(key, "cleared", alert["message"])
                del self._seen[key]

    def problems(self) -> dict[str, str]:
        """Everything that needs a person now: a stable key and a sentence for each."""
        now, limits = self.store.clock(), self.limits
        patience = limits.failing_minutes * 60
        found = shortages(self.engine.measure(), limits)

        halted = self.store.project(self.config.project)["halted"]
        if halted:
            found["halted"] = f"no agent runs: {halted}"

        ready, live = self.store.ready(), self.store.live_attempts()
        if ready:
            waited = max(self._waited(task) for task in ready)
            if waited > limits.queue_minutes * 60:
                if len(live) >= self.config.limits.concurrent_writers:
                    why = "every worker is busy"
                else:
                    holds = self.engine.held_back_by()
                    why = "; ".join(holds.values()) or "see the controller's log"
                found["queue"] = (
                    f"{len(ready)} tasks are waiting for an agent,"
                    f" one for {waited / 60:.0f} minutes: {why}"
                )

        for name, attempt in self.engine.router.failures().items():
            if now - attempt["finished_at"] < PROVIDER_ALERT_SECONDS:
                found[f"model:{name}"] = f"{name}: {attempt['summary'][:300]}"

        if short := self.store.over_budget():
            month = self.store.month(self.config.project)
            found["budget"] = (
                f"${month['spent_usd']:.2f} of this month's ${month['budget_usd']:.2f} is spent."
                f" The rest does not cover {', '.join(map(task_key, short))},"
                " which waits until next month or a higher max_cost_per_month_usd"
            )

        longest = self.config.limits.max_minutes_per_attempt * 60 + STUCK_GRACE_SECONDS
        for attempt in live:
            key = task_key(attempt["task_id"])
            if now - attempt["lease_expires_at"] > patience and attempt["lease_expires_at"]:
                found[f"lease:{key}"] = f"{key}: its agent run stopped and is not recovered yet"
            elif now - attempt["started_at"] > longest:
                minutes = (now - attempt["started_at"]) / 60
                found[f"lease:{key}"] = f"{key}: its agent still runs after {minutes:.0f} minutes"

        for task in self._in_ci():
            waited = now - task["ci_since"]
            if waited > limits.ci_minutes * 60:
                key = task_key(task["id"])
                found[f"ci:{key}"] = (
                    f"{key}: CI has not finished after {waited / 60:.0f} minutes;"
                    " check the runner in Gitea"
                )

        failing = [
            f"{name} ({trouble.error})"
            for name, trouble in self.engine.troubles.items()
            if now - trouble.since >= patience and now - trouble.last < patience
        ]
        if failing:
            found["engine"] = f"these keep failing: {'; '.join(failing[:5])}"

        stuck = [m for m in self.store.unsent() if m["retry_count"] >= DELIVERY_TRIES]
        if stuck:
            found["delivery"] = f"{len(stuck)} notifications cannot be delivered"

        if self.config.discord and now - (self.bridge_read_at or self.started) > patience:
            found["bridge"] = "the Discord bridge has stopped reading updates"

        found |= self.engine.releases.problems()

        if self.config.backups:
            newest = newest_backup(self.config.backups.dir)
            if newest is None:
                found["backup"] = f"there is no backup in {self.config.backups.dir}"
            elif now - newest > self.config.backups.max_age_hours * 3600:
                found["backup"] = f"the last backup is {(now - newest) / 3600:.0f} hours old"
        return found

    def measures(self) -> dict[str, Any]:
        """The numbers behind the alerts, for ``GET /metrics``. Ages are in seconds."""
        now = self.store.clock()
        host, ready, unsent = self.engine.measure(), self.store.ready(), self.store.unsent()
        project = self.store.project(self.config.project)
        backups = self.config.backups
        newest = newest_backup(backups.dir) if backups else None
        tasks = self.store.tasks()
        return {
            "paused": bool(project["paused"]),
            "halted": project["halted"],
            "queue": {
                "ready": len(ready),
                "oldest_age": max((self._waited(task) for task in ready), default=0),
                "held_back_by": self.engine.held_back_by(),
            },
            "leases": [
                {
                    "task": task_key(a["task_id"]),
                    "expires_in": a["lease_expires_at"] - now,
                    "age": now - a["started_at"],
                }
                for a in self.store.live_attempts()
            ],
            "ci": [
                {"task": task_key(t["id"]), "state": t["state"], "age": now - t["ci_since"]}
                for t in self._in_ci()
            ],
            "stopped_tasks": [
                {"task": task_key(t["id"]), "state": t["state"], "repairs": t["repair_attempts"]}
                for t in tasks
                if t["state"] in (State.BLOCKED, State.ESCALATED)
            ],
            "cost_usd": sum(t["cost_usd"] for t in tasks),
            "month": self.store.month(self.config.project),
            "host": {
                "free_disk_gb": host.free_disk_gb,
                "free_memory_mb": host.free_memory_mb,
                "load_per_cpu": host.load_per_cpu,
            },
            "delivery": {
                "unsent": len(unsent),
                "most_retries": max((m["retry_count"] for m in unsent), default=0),
                "bridge_read_age": now - self.bridge_read_at if self.bridge_read_at else None,
                "bridge_behind": self.store.last_audit_id() - self.bridge_place
                if self.bridge_read_at
                else None,
            },
            "failing": {
                name: {"error": t.error, "age": now - t.since}
                for name, t in self.engine.troubles.items()
            },
            "backup_age": now - newest if newest is not None else None,
        }

    def _waited(self, task: dict[str, Any]) -> float:
        return self.store.clock() - max(task["updated_at"], task["not_before"])

    def _in_ci(self) -> list[dict[str, Any]]:
        return [
            task
            for task in self.store.tasks()
            if task["state"] in (State.RED_PENDING, State.CI_PENDING) and task["ci_since"]
        ]
