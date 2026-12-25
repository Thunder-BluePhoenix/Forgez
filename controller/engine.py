"""The control loop: recover, read events, reconcile with Gitea, dispatch, notify.

Webhooks only tell the engine to look sooner. Every decision about a task is
made from what Gitea reports for the task's current commit. A lost, repeated
or out-of-order webhook therefore cannot cause a wrong transition.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Executor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from adapters.gitea import GiteaClient, Verdict
from adapters.notify import Notifier
from adapters.omp import AgentRunner, RunResult, RunSpec, Status
from controller import policy
from controller.config import Config
from controller.prompts import build_prompt
from controller.states import Kind, Phase, State
from controller.store import Attempt, Conflict, LeaseLost, Store, Task, task_key
from controller.workspace import Workspace

log = logging.getLogger("forgez.engine")

RETRY_BASE_SECONDS = 30
RECOVERY_RETRY_SECONDS = 30
AWAITING_CI = {State.RED_PENDING, State.CI_PENDING}


class Engine:
    def __init__(
        self,
        config: Config,
        store: Store,
        gitea: GiteaClient,
        workspace: Workspace,
        runner: AgentRunner,
        notifier: Notifier,
        executor: Executor,
    ) -> None:
        self.config = config
        self.limits = config.limits
        self.store = store
        self.gitea = gitea
        self.workspace = workspace
        self.runner = runner
        self.notifier = notifier
        self.executor = executor
        self.stopping = False
        store.add_project(config.project, config.repo, config.base_branch)
        store.expire_all_leases()

    def tick(self) -> None:
        steps: tuple[Callable[[], None], ...] = (
            self.recover,
            self.read_inbox,
            self.reconcile,
            self.dispatch,
            self.deliver,
        )
        for step in steps:
            try:
                step()
            except Exception:
                log.exception("%s failed; it runs again on the next tick", step.__name__)

    # Dispatch and execution

    def _role(self, kind: Kind) -> tuple[str, str]:
        role = "test_writer" if kind is Kind.WRITE_TESTS else "developer"
        return role, self.config.models[getattr(self.config.roles, role)].model

    def dispatch(self) -> None:
        while not self.stopping:
            leased = self.store.acquire(
                self.limits.concurrent_writers, self.limits.lease_seconds, self._role
            )
            if leased is None:
                return
            self.executor.submit(self.execute, *leased)

    def execute(self, task: Task, attempt: Attempt) -> None:
        name = f"{task_key(task['id'])}-{attempt['number']}"
        run_dir = self.config.data_dir / "runs" / name
        workdir = self.config.data_dir / "work" / name
        try:
            with self._lease_kept(attempt) as lost:
                self._execute(task, attempt, run_dir, workdir, lost)
        except LeaseLost:
            log.info("%s: lease lost, result discarded", name)
        except Exception as error:
            log.exception("%s failed", name)
            self._handle_crash(task, attempt, error)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    @contextmanager
    def _lease_kept(self, attempt: Attempt) -> Iterator[threading.Event]:
        """Renew the lease until the block ends. The yielded event is set if it is lost."""
        done, lost = threading.Event(), threading.Event()

        def beat() -> None:
            while not done.wait(min(2, self.limits.lease_seconds / 3)):
                try:
                    self.store.heartbeat(attempt, self.limits.lease_seconds)
                except LeaseLost:
                    lost.set()
                    return
                except Exception:
                    log.exception("heartbeat failed; trying again")

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield lost
        finally:
            done.set()
            thread.join()

    def _execute(
        self, task: Task, attempt: Attempt, run_dir: Path, workdir: Path, lost: threading.Event
    ) -> None:
        if not self.store.scope_is_approved(task):
            self.store.finish(
                attempt, "refused", State.BLOCKED, reason="the scope changed after approval"
            )
            return
        budget = task["budget_usd"] - task["cost_usd"]
        if budget <= 0:
            self.store.finish(
                attempt, "refused", State.ESCALATED, reason="the task budget is spent"
            )
            return

        self.workspace.fetch()
        remote = self.workspace.remote_head(task["branch"])
        if remote != task["head_sha"]:
            self.store.finish(
                attempt,
                "refused",
                State.BLOCKED,
                external_sha=remote,
                reason=f"{task['branch']} was changed by someone else; retry to build on it",
            )
            return
        base = task["base_sha"] or self.workspace.remote_head(self.config.base_branch)
        if base is None:
            raise RuntimeError(f"{self.config.base_branch} does not exist")
        parent = task["head_sha"] or base
        self.store.record_start(attempt, base, parent)
        shutil.rmtree(workdir, ignore_errors=True)
        self.workspace.checkout(parent, task["branch"], workdir)

        profile = self.config.models[getattr(self.config.roles, attempt["role"])]
        result = self.runner.run(
            RunSpec(
                prompt=build_prompt(task, self.config),
                workdir=workdir.resolve(),
                run_dir=run_dir.resolve(),
                profile=profile,
                max_seconds=self.limits.max_minutes_per_attempt * 60,
                max_cost_usd=budget,
            ),
            lambda: not (self.stopping or lost.is_set()),
        )
        self.store.record_usage(attempt, result.usage, result.cost_usd, result.summary)
        if result.status is not Status.SUCCESS:
            self._run_failed(task, attempt, result)
            return
        self._publish(task, attempt, parent, workdir)

    def _publish(self, task: Task, attempt: Attempt, parent: str, workdir: Path) -> None:
        writing_tests = attempt["kind"] == Kind.WRITE_TESTS
        tree = self.workspace.snapshot(workdir, parent)
        found = policy.violations(
            self.workspace.changes(parent, tree),
            writing_tests=writing_tests,
            test_paths=self.config.test_paths,
            protected=self.config.all_protected,
            max_files=self.limits.max_changed_files,
        )
        if not writing_tests and not found:
            # Compare with the failing-test commit too, not only with the last commit.
            tests = self.config.test_paths
            if self.workspace.locked_files(tree, tests) != self.workspace.locked_files(
                task["locked_sha"], tests
            ):
                found = ["test files differ from the failing-test commit"]
        if found:
            self._try_again(task, attempt, "rejected", "\n".join(found[:20]))
            return
        verb = "add failing tests" if writing_tests else attempt["kind"].replace("_", " ")
        head = self.workspace.commit(
            tree,
            parent,
            f"{task_key(task['id'])}: {verb}\n\n{task['title']}\n\n"
            f"ForgeZ-Attempt: {attempt['number']}\nForgeZ-Model: {attempt['model']}",
        )
        self.store.record_intent(attempt, head)
        self.workspace.push(head, task["branch"], task["head_sha"])
        self._published(task, attempt, head)

    def _published(self, task: Task, attempt: Attempt, head: str) -> None:
        """The commit is on the branch. Safe to repeat after a crash."""
        updates: dict[str, Any] = {}
        path = [State.RED_PENDING if task["phase"] == Phase.RED else State.CI_PENDING]
        if task["pr_number"] is None:
            pull = self.gitea.ensure_pull(
                task["branch"],
                self.config.base_branch,
                f"{task_key(task['id'])}: {task['title']}",
                self._pull_body(task),
            )
            updates = {"pr_number": pull["number"], "pr_url": pull["html_url"]}
            path.insert(0, State.PR_OPEN)
        now = self.store.clock()
        self.store.finish(
            attempt,
            "success",
            *path,
            reason=f"pushed {head[:10]}",
            head_sha=head,
            external_sha=None,
            run_failures=0,
            rejection="",
            ci_since=now,
            next_check_at=now,
            **updates,
        )

    def _pull_body(self, task: Task) -> str:
        criteria = "\n".join(f"- {item}" for item in json.loads(task["acceptance"]))
        return (
            f"{task['requirement']}\n\n**Acceptance criteria**\n{criteria}\n\n"
            "The first commit adds failing tests on purpose. Those test files are locked "
            "afterwards. Only a person may merge this."
        )

    def _run_failed(self, task: Task, attempt: Attempt, result: RunResult) -> None:
        if result.status is Status.OVER_BUDGET:
            self.store.finish(attempt, "over_budget", State.ESCALATED, reason=result.summary)
        elif result.status is Status.CANCELLED:
            # Only a shutdown gets here; an operator's cancel already took the lease.
            self.store.finish(attempt, "interrupted", State.QUEUED, reason="controller stopping")
        else:
            self._try_again(task, attempt, "failed", result.summary)

    def _try_again(self, task: Task, attempt: Attempt, outcome: str, why: str) -> None:
        """The run produced nothing usable. This has its own limit, apart from CI repairs."""
        failures = task["run_failures"] + 1
        if failures >= self.limits.run_failures:
            self.store.finish(
                attempt,
                outcome,
                State.BLOCKED,
                run_failures=failures,
                rejection=why,
                reason=f"{failures} runs in a row were unusable: {why}",
            )
            return
        self.store.finish(
            attempt,
            outcome,
            State.QUEUED,
            run_failures=failures,
            rejection=why,
            reason=why,
            not_before=self.store.clock() + RETRY_BASE_SECONDS * 2 ** (failures - 1),
        )

    def _handle_crash(self, task: Task, attempt: Attempt, error: Exception) -> None:
        current = next(a for a in self.store.attempts(task["id"]) if a["id"] == attempt["id"])
        try:
            if current["head_sha"]:
                # The push may have worked. recover() asks Gitea before anything runs again.
                self.store.heartbeat(attempt, 0)
            else:
                self._try_again(task, attempt, "error", f"{type(error).__name__}: {error}")
        except LeaseLost:
            pass

    def recover(self) -> None:
        for attempt in self.store.expired_attempts():
            task = self.store.task(attempt["task_id"])
            # Hold the lease while looking, so an outage does not hammer Gitea.
            self.store.heartbeat(attempt, RECOVERY_RETRY_SECONDS)
            head = attempt["head_sha"]
            if head and self.workspace.remote_head(task["branch"]) == head:
                self._published(task, attempt, head)
            else:
                self._try_again(task, attempt, "lost", "the worker stopped before publishing")

    # Events

    def read_inbox(self) -> None:
        for event in self.store.pending_events():
            payload = json.loads(event["payload"])
            task = next((t for t in self.store.tasks() if t["pr_number"] in payload["prs"]), None)
            if task is None:
                self.store.finish_event(event["id"], "no_task")
            elif event["type"] == "ci.completed" and payload["head_sha"] != task["head_sha"]:
                self.store.finish_event(event["id"], "stale")
            else:
                self.store.finish_event(event["id"], "accepted", wake_task=task["id"])

    # Reconciliation

    def reconcile(self) -> None:
        for task in self.store.due_for_check():
            self.store.schedule_check(
                task["id"], self.store.clock() + self.limits.reconcile_seconds
            )
            try:
                self._reconcile(task)
            except Conflict as error:
                log.info("%s", error)
            except Exception:
                log.exception("could not check %s", task_key(task["id"]))

    def _reconcile(self, task: Task) -> None:
        pull = self.gitea.pull(task["pr_number"])
        state = State(task["state"])
        if pull["merged"]:
            self._merged(task, pull)
            return
        if state in (State.BLOCKED, State.ESCALATED):
            return
        if pull["state"] == "closed":
            self.store.move(task, State.BLOCKED, reason="the pull request was closed")
            return
        if state is State.QUEUED:
            return
        head = pull["head"]["sha"]
        if head != task["head_sha"]:
            ours = {a["head_sha"] for a in self.store.attempts(task["id"])} | {task["base_sha"]}
            # Gitea updates the pull request shortly after a push, so ours means "not yet".
            if head not in ours:
                self.store.move(
                    task,
                    State.BLOCKED,
                    external_sha=head,
                    reason=f"someone else pushed {head[:10]}; retry to build on it",
                )
            return
        if state in AWAITING_CI:
            self._read_ci(task)
        elif state is State.REVIEW_PENDING:
            self._read_reviews(task)

    def _merged(self, task: Task, pull: dict[str, Any]) -> None:
        who = (pull["merged_by"] or {}).get("login", "unknown")
        reason = f"merged by {who}"
        if task["state"] != State.REVIEW_PENDING:
            reason += f" while the task was {task['state']}, before ForgeZ asked for review"
        if pull["head"]["sha"] != task["head_sha"]:
            reason += "; the merged commit is not the one ForgeZ tested"
        self.store.move(task, State.MERGED, actor=who, reason=reason)

    def _read_ci(self, task: Task) -> None:
        red = task["state"] == State.RED_PENDING
        required = [self.config.test_check] if red else self.config.required_checks
        result = self.gitea.checks(task["head_sha"], required, self.config.infra_checks)
        if result.verdict is Verdict.PENDING:
            if self.store.clock() - task["ci_since"] > self.limits.ci_timeout_minutes * 60:
                self.store.move(task, State.BLOCKED, reason=f"CI timed out: {result.detail}")
        elif result.verdict is Verdict.INCONCLUSIVE:
            self.store.move(
                task,
                State.BLOCKED,
                reason=f"CI gave no verdict on the code: {result.detail}. Rerun it, then recheck",
            )
        elif red:
            self._red_result(task, result.verdict, result.job_ids)
        elif result.verdict is Verdict.SUCCESS:
            self.store.move(
                task, State.REVIEW_PENDING, reason=result.detail, feedback="", next_check_at=0
            )
        elif task["repair_attempts"] >= self.limits.repair_attempts:
            self.store.move(
                task,
                State.FIX_REQUIRED,
                State.ESCALATED,
                reason=f"{result.detail}; all {self.limits.repair_attempts} repairs are used",
                feedback=self.gitea.logs(result.job_ids),
            )
        else:
            self.store.move(
                task,
                State.FIX_REQUIRED,
                State.QUEUED,
                reason=result.detail,
                next_kind=Kind.REPAIR,
                feedback=self.gitea.logs(result.job_ids),
                repair_attempts=task["repair_attempts"] + 1,
            )

    def _red_result(self, task: Task, verdict: Verdict, job_ids: list[int]) -> None:
        if verdict is Verdict.SUCCESS:
            self.store.move(
                task,
                State.BLOCKED,
                reason="the new tests pass without the change, so they prove nothing",
            )
            return
        self.store.move(
            task,
            State.QUEUED,
            reason="the new tests fail as expected; test files are now locked",
            phase=Phase.GREEN,
            next_kind=Kind.IMPLEMENT,
            locked_sha=task["head_sha"],
            feedback=self.gitea.logs(job_ids),
        )

    def _read_reviews(self, task: Task) -> None:
        unseen = self.gitea.change_requests(task["pr_number"], task["last_review_id"])
        reviews = [r for r in unseen if r["login"] in self.config.gitea.reviewers]
        if not reviews:
            return
        feedback = "\n\n".join(
            "\n".join([f"{r['login']} on {r['commit_id'][:10]}: {r['body']}", *r["comments"]])
            for r in reviews
        )
        updates = {"feedback": feedback, "last_review_id": max(r["id"] for r in reviews)}
        who = reviews[-1]["login"]
        if task["review_rounds"] >= self.limits.review_rounds:
            self.store.move(
                task,
                State.CHANGES_REQUESTED,
                State.ESCALATED,
                actor=who,
                reason=f"all {self.limits.review_rounds} review rounds are used",
                **updates,
            )
            return
        self.store.move(
            task,
            State.CHANGES_REQUESTED,
            State.QUEUED,
            actor=who,
            reason="changes requested",
            next_kind=Kind.REVIEW_FIX,
            review_rounds=task["review_rounds"] + 1,
            repair_attempts=0,  # a person asked for new work, so it gets its own repairs
            **updates,
        )

    # Operator actions

    def retry(
        self, task: Task, actor: str, note: str, rewrite_tests: bool, add_budget: float
    ) -> Task:
        """Release a stopped task, on top of whatever is on its branch now."""
        if task["state"] not in (State.BLOCKED, State.ESCALATED):
            raise Conflict(
                f"{task_key(task['id'])} is {task['state']}; only a stopped task retries"
            )
        updates = self._adopt(task) | {
            "run_failures": 0,
            "repair_attempts": 0,
            "not_before": 0,
            "rejection": "",
            "budget_usd": task["budget_usd"] + add_budget,
        }
        if rewrite_tests:
            updates |= {"phase": Phase.RED, "next_kind": Kind.WRITE_TESTS}
        if note:
            updates["feedback"] = f"{task['feedback']}\n\n{actor}: {note}".strip()
        return self.store.move(
            task, State.QUEUED, actor=actor, reason=note or "retry authorized", **updates
        )

    def recheck(self, task: Task, actor: str) -> Task:
        """Judge the commit now on the branch, without running an agent."""
        if task["state"] != State.BLOCKED or task["pr_number"] is None:
            raise Conflict("only a blocked task with a pull request can be rechecked")
        target = State.RED_PENDING if task["phase"] == Phase.RED else State.CI_PENDING
        return self.store.move(
            task,
            target,
            actor=actor,
            reason="CI recheck requested",
            ci_since=self.store.clock(),
            next_check_at=0,
            **self._adopt(task),
        )

    def request_review(self, task: Task, actor: str) -> Task:
        """Ask the listed reviewers in Gitea to look at the commit that passed CI."""
        if task["state"] != State.REVIEW_PENDING:
            raise Conflict(
                f"{task_key(task['id'])} is {task['state']}; a review needs a commit that passed CI"
            )
        if self.gitea.pull(task["pr_number"])["head"]["sha"] != task["head_sha"]:
            raise Conflict("the pull request has a newer commit that ForgeZ has not checked")
        reviewers = self.config.gitea.reviewers
        self.gitea.request_review(task["pr_number"], reviewers)
        self.store.note(
            task["id"],
            actor,
            f"review of {task['head_sha'][:10]} requested: {', '.join(reviewers)}",
        )
        return self.store.task(task["id"])

    @staticmethod
    def _adopt(task: Task) -> dict[str, Any]:
        """Accept a commit a person pushed, including any change it made to the tests."""
        if task["external_sha"] is None:
            return {}
        return {
            "head_sha": task["external_sha"],
            "external_sha": None,
            "locked_sha": task["external_sha"] if task["locked_sha"] else None,
        }

    # Outbox

    def deliver(self) -> None:
        for message in self.store.due_messages():
            try:
                self.notifier.send(json.loads(message["payload"]))
            except Exception:
                log.exception("notification %s failed", message["id"])
                self.store.mark_unsent(message["id"])
            else:
                self.store.mark_sent(message["id"])
