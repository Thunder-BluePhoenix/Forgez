"""A controller with sample tasks, for the dashboard's tests and to try the dashboard.

``python -m tests.demo --port 8080``. The API, the engine and Git are real. Gitea and the agents
are the stand-ins from conftest.py. The engine does not run on, so tasks stay where they are.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import uvicorn

from adapters.omp import RunResult, Status
from controller.api import create_app
from controller.config import Config, Release
from tests.conftest import (
    CHECK,
    MET,
    READY,
    SETUP,
    Factory,
    Step,
    answer,
    ready,
    write,
)

TOKENS = {"rahul": "demo-approve", "asha": "demo-work", "guest": "demo-read"}
ACCESS = {"rahul": "approve", "asha": "work", "guest": "read"}


def paid(step: Step, cost: float, tokens: int, minutes: float, factory: Factory) -> Step:
    def run(workdir: Path) -> RunResult:
        factory.clock.now += minutes * 60
        result = step(workdir) or RunResult(Status.SUCCESS, "Done. The change is in place.")
        result.cost_usd = cost
        result.usage = {"requests": 9, "input_tokens": tokens, "output_tokens": tokens // 14}
        return result

    return run


def with_choice(config: Config) -> Config:
    """Two models for the developer, and a subscription for the others."""
    data = config.model_dump()
    for name in ("gpt", "lead", "qa"):
        data["models"][name]["billing"] = "subscription"
    data["models"]["coder-small"] = {"model": "anthropic/developer-small"}
    developer = {"fallback": ["coder-small"], "choose": "results"}
    data["routing"] = {"roles": {"developer": developer}}
    return Config.model_validate(data)


class Demo:
    def __init__(self, folder: Path) -> None:
        self.factory = Factory(folder, max_cost_per_month_usd=40)
        self.factory.config = with_choice(self.factory.config)
        self.factory.clock.now = time.time() - 9 * 3600
        release = Release(checks=["Bench / test (push)"], staging_url="https://staging.test")
        self.factory.config = self.factory.config.model_copy(update={"release": release})
        self.factory.restart()

    def add(self, title: str, requirement: str, *acceptance: str) -> int:
        self.factory.clock.now += 300
        return self.factory.store.create_task(
            "pilot", title, requirement, list(acceptance), 5.0, "rahul"
        )["id"]

    def approve(self, task: int) -> None:
        self.factory.clock.now += 240
        self.factory.store.approve(task, 1, "rahul")

    def steps(self, *coding: Step, lead: Step = READY, qa: Step = MET) -> None:
        costs = ((0.41, 88_000, 6), (0.93, 214_000, 14), (0.37, 71_000, 5))
        self.factory.runner.steps = [
            paid(step, *cost, self.factory) for step, cost in zip(coding, costs, strict=False)
        ]
        self.factory.runner.lead_steps = [paid(lead, 0.06, 9_000, 1, self.factory)]
        self.factory.runner.qa_steps = [paid(qa, 0.28, 61_000, 4, self.factory)]

    def tick(self) -> None:
        self.factory.clock.now += 40
        self.factory.engine.tick()

    def ci(self, task: int, result: str) -> None:
        self.factory.clock.now += 170
        head = self.factory.store.task(task)["head_sha"]
        self.factory.gitea.report(head, "success", SETUP)
        self.factory.gitea.report(head, result, CHECK)
        self.tick()

    def release(self, title: str, *patches: str) -> None:
        """A merge that goes to staging and passes there."""
        f = self.factory
        sha = f.gitea.merge(title, "rahul")
        self.tick()
        f.gitea.report(sha, "success", "Bench / test (push)")
        self.tick()
        releases = f.engine.releases.store
        claimed = releases.claim()
        assert claimed
        f.clock.now += 240
        checks = [
            ("App installed", "pilot"),
            ("Migration complete", ""),
            ("Opens /api/method/ping", "HTTP 200"),
            ("Opens /login", "HTTP 200"),
        ]
        releases.finish(
            claimed["id"],
            claimed["lease_token"],
            True,
            f"{sha[:10]} is on staging and passed every check there",
            artifact_sha256=hashlib.sha256(sha.encode()).hexdigest(),
            backup="/var/lib/forgez-staging/backups/R-001/site-database.sql.gz",
            checks=json.dumps([{"name": n, "ok": True, "detail": d} for n, d in checks]),
            patches=json.dumps(patches),
        )

    def expect(self, task: int, state: str) -> None:
        found = self.factory.store.task(task)
        assert found["state"] == state, (task, found["state"], found["reason"])

    def build(self) -> None:
        f = self.factory
        tests = write("tests/test_a.py", "assert normalize(' a ') == 'a'\n")
        code = write("app.py", "def normalize(v):\n    return v.strip()\n")
        fixed = write("app.py", "def normalize(v):\n    return ' '.join(v.split())\n")

        merged = self.add(
            "Normalize ledger names",
            "Trim ledger names and collapse the spaces inside them. Keep upper and lower case.",
            "Blank input raises ValueError",
        )
        self.approve(merged)
        self.steps(tests, code, fixed)
        self.tick()
        self.ci(merged, "failure")
        self.ci(merged, "failure")
        self.ci(merged, "success")
        self.ci(merged, "success")
        self.expect(merged, "REVIEW_PENDING")
        f.gitea.pulls[0] |= {"merged": True, "merged_by": {"login": "rahul"}}
        f.clock.now += 1500
        self.tick()
        self.expect(merged, "MERGED")
        self.release("Merge pull request 'FZ-001: Normalize ledger names' (#1)")
        releases = f.engine.releases
        first = releases.store.all()[0]
        releases.approve(first["id"], first["sha"], "rahul", "")
        f.clock.now += 600
        self.release("Merge pull request 'Update the logo' (#9)", "forge_pilot.patches.clean_title")

        review = self.add(
            "Reject journal entries that do not balance",
            "A journal entry whose debits and credits differ must not be submitted.",
            "An entry with equal totals is accepted",
            "An entry that differs by 0.01 is rejected with both totals in the message",
        )
        self.approve(review)
        found = [
            (1, "Submitted 3 balanced entries through the API; all were accepted."),
            (2, "100.00 against 99.99 raised ValidationError and named both totals."),
        ]
        report = {"findings": [{"criterion": n, "result": "met", "evidence": e} for n, e in found]}
        extra = write("tests/test_qa_rounding.py", "assert True\n")
        self.steps(tests, code, qa=answer(report, extra))
        self.tick()
        self.ci(review, "failure")
        self.ci(review, "success")
        self.ci(review, "success")
        self.expect(review, "REVIEW_PENDING")

        question = self.add(
            "Show overdue invoices on the customer page",
            "Add a list of overdue invoices to the customer page.",
            "Overdue invoices are listed, oldest first",
        )
        self.approve(question)
        asks = {
            "decision": "ask",
            "message": "Is an invoice overdue on its due date, or only on the day after?",
        }
        self.steps(tests, lead=answer(asks))
        self.tick()
        self.expect(question, "BLOCKED")

        in_ci = self.add(
            "Export the trial balance as CSV",
            "Add a CSV export to the trial balance report.",
            "The file has one row for each account",
        )
        self.approve(in_ci)
        self.steps(
            write("tests/test_export.py", "assert export()\n"),
            write("export.py", "def export():\n    return 'account,total'\n"),
            lead=ready("export.py", "tests/test_export.py"),
        )
        self.tick()
        self.ci(in_ci, "failure")
        self.expect(in_ci, "CI_PENDING")

        self.add(
            "Round tax lines to two decimals",
            "Tax lines keep up to six decimals today, so totals are off by a paisa.",
            "Every tax line has at most two decimals",
            "The invoice total equals the sum of its rounded lines",
        )

        running = self.add(
            "Send a reminder three days before a due date",
            "Customers forget due dates. Send one e-mail three days before.",
            "One reminder is sent for each unpaid invoice",
        )

        waiting = self.add(
            "Name both totals in the journal entry list",
            "Show the total debit and credit of each journal entry in the list.",
            "The list has both totals",
        )
        self.approve(waiting)
        self.steps(tests)
        self.tick()
        self.expect(waiting, "QUEUED")

        self.approve(running)
        f.clock.now = time.time() - 95
        leased = f.store.acquire(1, 86_400, f.engine._role)
        assert leased and leased[0]["id"] == running
        self._saved_output(f.engine.run_dir(leased[1]))

    @staticmethod
    def _saved_output(run_dir: Path) -> None:
        run_dir.mkdir(parents=True)
        calls: list[tuple[str, dict[str, Any], bool | None]] = [
            ("glob", {"pattern": "**/invoice*.py"}, False),
            ("read", {"path": "billing/invoice.py"}, False),
            ("grep", {"pattern": "due_date"}, None),
        ]
        with (run_dir / "events.jsonl").open("w") as out:
            for i, (tool, args, failed) in enumerate(calls):
                start = {"type": "tool_execution_start", "toolCallId": str(i)}
                print(json.dumps(start | {"toolName": tool, "args": args}), file=out)
                if failed is not None:
                    end = {"type": "tool_execution_end", "toolCallId": str(i), "isError": failed}
                    print(json.dumps(end), file=out)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        demo = Demo(Path(folder))
        demo.build()
        factory = demo.factory
        factory.store.clock = time.time
        operators = {
            name: {"token_env": "UNUSED", "access": access} for name, access in ACCESS.items()
        }
        config = Config.model_validate(factory.config.model_dump() | {"operators": operators})
        app = create_app(config, factory.store, factory.engine, "demo", TOKENS)
        uvicorn.run(app, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
