"""A controller in memory. tests/test_frappe_app.py in the ForgeZ repository checks that the real
API has the same fields."""

from __future__ import annotations

import copy
import json
from typing import Any

from software_factory.client import ControllerError

START = 1_790_000_000.25


class FakeController:
    """Stands in for ``Controller._call``, so the rest of the client is real."""

    def __init__(self) -> None:
        self.project = "pilot"
        self.halted = ""
        self.tasks: dict[int, dict[str, Any]] = {}
        self.audit: list[dict[str, Any]] = []
        self.checks: dict[int, list[dict[str, Any]]] = {}
        self.people = {"reader-token": ("frappe", "read"), "rahul-token": ("rahul", "approve")}
        self.gitea_down = False
        self.down = False
        self.calls: list[str] = []
        self.addresses: set[str] = set()

    def task(self, title: str = "Trim names", **values: Any) -> dict[str, Any]:
        number = max(self.tasks, default=0) + 1
        self.tasks[number] = {
            "id": number,
            "key": f"FZ-{number:03d}",
            "title": title,
            "requirement": "Trim ledger names",
            "acceptance": ["Blank is rejected"],
            "reference": "",
            "state": "DRAFT",
            "stopped_in": None,
            "waits_for": "",
            "reason": "",
            "next_kind": "plan",
            "paused": 0,
            "revision": 1,
            "created_by": "rahul",
            "branch": f"forgez/fz-{number:03d}",
            "head_sha": None,
            "qa_sha": None,
            "qa_report": None,
            "pr_number": None,
            "pr_url": None,
            "repair_attempts": 0,
            "review_rounds": 0,
            "budget_usd": 5.0,
            "cost_usd": 0.0,
            "created_at": START + number,
            "updated_at": START + number,
            "attempts": [],
            "approvals": [],
            **values,
        }
        self.note(number, "draft created")
        return self.tasks[number]

    def note(self, number: int, reason: str, **values: Any) -> None:
        state = self.tasks[number]["state"]
        self.audit.append(
            {
                "id": len(self.audit) + 1,
                "task_id": number,
                "at": START + len(self.audit),
                "actor": "rahul",
                "from_state": state,
                "to_state": state,
                "revision": 1,
                "head_sha": None,
                "reason": reason,
                "handoff": None,
                **values,
            }
        )

    def move(self, number: int, state: str, **values: Any) -> None:
        task = self.tasks[number]
        old = task["state"]
        task.update(state=state, revision=task["revision"] + 1, **values)
        self.note(number, f"now {state}", from_state=old)

    def to_review(self, number: int) -> None:
        """An approved task whose commit passed CI and QA."""
        sha = "a" * 40
        findings = [
            {"criterion": i + 1, "result": "met", "evidence": "Tried <b>it</b>"}
            for i in range(len(self.tasks[number]["acceptance"]))
        ]
        attempt = {
            "number": 1,
            "kind": "implement",
            "role": "developer",
            "model": "provider/model",
            "outcome": "success",
            "verdict": "good",
            "summary": "Done",
            "head_sha": sha,
            "cost_usd": 0.5,
            "usage": json.dumps({"input_tokens": 9_000, "output_tokens": 800}),
            "started_at": START,
            "finished_at": START + 60,
        }
        approval = {
            "id": number,
            "approver": "rahul",
            "decision": "approved",
            "scope_digest": "d" * 64,
            "created_at": START,
        }
        self.checks[number] = [
            self.check("bench-test", "success"),
            self.check("lint", "failure", role="other"),
        ]
        self.move(
            number,
            "REVIEW_PENDING",
            head_sha=sha,
            qa_sha=sha,
            qa_report=json.dumps({"report": {"findings": findings}, "tests": []}),
            pr_number=7,
            pr_url="https://gitea.example.com/pulls/7",
            attempts=[attempt],
            approvals=[approval],
            cost_usd=0.5,
        )

    @staticmethod
    def check(name: str, state: str, role: str = "required") -> dict[str, Any]:
        return {
            "context": name,
            "state": state,
            "role": role,
            "description": "",
            "url": "https://gitea.example.com/run",
        }

    def __call__(self, client: Any, method: str, path: str, **options: Any) -> Any:
        self.calls.append(f"{method} {path}")
        self.addresses.add(client.url)
        if self.down:
            raise ControllerError("no answer from the test")
        token = client._headers["Authorization"].removeprefix("Bearer ")
        name, access = self.people.get(token.removeprefix("session-"), ("", ""))
        if not name:
            raise ControllerError("unknown operator token", 401)
        answer = self._answer(name, access, token, method, path, options)
        return copy.deepcopy(answer)

    def _answer(
        self, name: str, access: str, token: str, method: str, path: str, options: dict[str, Any]
    ) -> Any:
        body = options.get("json") or {}
        match [method, *path.strip("/").split("/")]:
            case ["GET", "me"]:
                return {"name": name, "access": access, "project": self.project, "repo": "p/pilot"}
            case ["POST", "sessions"]:
                return {"token": f"session-{token}", "expires_in": 3600}
            case ["DELETE", "sessions", "current"]:
                return None
            case ["GET", "version"]:
                return {"version": str(len(self.audit))}
            case ["GET", "project"]:
                month = {"budget_usd": None, "spent_usd": 0.5, "reserved_usd": 0}
                paused = int(bool(self.halted))
                return {
                    "id": self.project,
                    "repo": "p/pilot",
                    "paused": paused,
                    "halted": self.halted,
                    "month": month,
                }
            case ["GET", "tasks"]:
                hidden = ("attempts", "approvals")
                return [
                    {k: v for k, v in t.items() if k not in hidden} for t in self.tasks.values()
                ]
            case ["GET", "tasks", number]:
                return self.tasks[int(number)]
            case ["GET", "tasks", number, "pull"]:
                if self.gitea_down:
                    raise ControllerError("Gitea did not answer", 502)
                return {"checks": self.checks.get(int(number), [])}
            case ["GET", "audit"]:
                after = options["params"]["after"]
                return {"entries": [e for e in self.audit if e["id"] > after][:2]}
            case ["GET", "models"]:
                model = {
                    "profile": "key",
                    "model": "provider/model",
                    "approved": True,
                    "billing": "api",
                    "resting": False,
                    "runs": 1,
                    "good": 1,
                    "bad": 0,
                    "cost_usd": 0.5,
                }
                role = {"role": "developer", "choose": "order", "next": "key", "why": ""}
                return {"roles": [role | {"models": [model]}]}
            case ["POST", "tasks"]:
                for task in self.tasks.values():
                    if task["reference"] == body["reference"]:
                        return task
                return self.task(**body, created_by=name)
            case ["POST", "tasks", number, "approve"]:
                if body["revision"] != self.tasks[int(number)]["revision"]:
                    raise ControllerError("FZ-001 is at revision <b>2</b>", 409)
                self.move(int(number), "QUEUED")
                return self.tasks[int(number)]
            case ["POST", "project", "halt"]:
                self.halted = f"halted by {name}"
                return {}
        raise AssertionError((method, path))
