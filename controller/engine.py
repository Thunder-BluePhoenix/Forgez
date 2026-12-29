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
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Executor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from adapters.gitea import CheckResult, GiteaClient, Verdict
from adapters.notify import Notifier
from adapters.omp import AgentRunner, RunResult, RunSpec, Status, spent
from controller import policy, reports
from controller.config import QA_CHECK, Config
from controller.evidence import failure_mark
from controller.host import Host, measure, shortages
from controller.knowledge import Knowledge, query_for
from controller.monitor import Monitor
from controller.prompts import build_prompt
from controller.releases import Releases
from controller.routing import Router
from controller.screen import known_secrets
from controller.service import notify, take_slot
from controller.states import Kind, Phase, State
from controller.store import Attempt, Choice, Conflict, Handoff, LeaseLost, Store, Task, task_key
from controller.workspace import Workspace

log = logging.getLogger("forgez.engine")

RETRY_BASE_SECONDS = 30
RECOVERY_RETRY_SECONDS = 30
HOLD_SECONDS = 30
TIDY_SECONDS = 3600
# How long OMP may retry a failing provider when another model could do the work.
PROVIDER_PATIENCE_SECONDS = 180
MAX_COMMIT_BYTES = 20_000_000
# A shorter value could be an ordinary word of the code.
SHORTEST_IN_COMMIT = 12
AWAITING_CI = {State.RED_PENDING, State.CI_PENDING}
LEAD_TOOLS = ("read", "grep", "glob")
VERBS = {Kind.WRITE_TESTS: "add failing tests", Kind.QA: "add QA tests"}


def handoff(sender: str, recipient: str, request: str) -> Handoff:
    return {"sender": sender, "recipient": recipient, "request": request}


def _verdict(report: reports.Report) -> str:
    count = len(report.defects)
    return f"{count} problem{'s' if count > 1 else ''} found" if count else "no problem found"


@dataclass
class Trouble:
    """Something that keeps failing."""

    since: float
    last: float
    error: str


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
        self.router = Router(config, store)
        self.gitea = gitea
        self.workspace = workspace
        self.runner = runner
        self.notifier = notifier
        self.executor = executor
        self.stopping = False
        self.measure: Callable[[], Host] = lambda: measure(config.data_dir)
        self.troubles: dict[str, Trouble] = {}
        # Why no new agent starts, although a task and a worker are ready.
        self.holds: dict[str, str] = {}
        self._hold_until = 0.0
        # The same, but looked at again on every tick.
        self.no_slot = ""
        self._tidy_at = 0.0
        self.beat = time.monotonic()
        store.add_project(
            config.project, config.repo, config.base_branch, config.limits.max_cost_per_month_usd
        )
        store.expire_all_leases()
        # Left behind by a controller that was killed. Nothing else uses this directory.
        shutil.rmtree(config.data_dir / "work", ignore_errors=True)
        self.knowledge = Knowledge(config, store, workspace)
        self.releases = Releases(self)
        self.monitor = Monitor(self)

    def tick(self) -> None:
        steps: tuple[Callable[[], None], ...] = (
            self.recover,
            self.read_inbox,
            self.reconcile,
            self.follow_releases,
            self.dispatch,
            self.deliver,
            self.tidy,
            self.monitor.watch,
        )
        for step in steps:
            self.alive()
            try:
                step()
            except Exception as error:
                log.exception("%s failed; it runs again on the next tick", step.__name__)
                self._failed(step.__name__, error)
            else:
                self.troubles.pop(step.__name__, None)

    def alive(self) -> None:
        """Called between pieces of work. If this stops, the service manager restarts us."""
        self.beat = time.monotonic()
        notify("WATCHDOG=1")

    def _failed(self, what: str, error: Exception) -> None:
        now, text = self.store.clock(), f"{type(error).__name__}: {error}"[:300]
        trouble = self.troubles.setdefault(what, Trouble(now, now, text))
        trouble.last, trouble.error = now, text

    def follow_releases(self) -> None:
        self.releases.watch()

    # Dispatch and execution

    def _role(self, task: Task) -> Choice:
        return self.router.pick(task)

    def dispatch(self) -> None:
        self.no_slot = ""
        while not self.stopping:
            if (
                not self.store.ready()
                or len(self.store.live_attempts()) >= self.limits.concurrent_writers
                or self._held_back()
            ):
                return
            slot = None
            if self.config.agent_slots:
                try:
                    slot = take_slot(self.config.agent_slots)
                except OSError as error:
                    self.no_slot = f"the machine's agent slots cannot be read: {error}"
                    return
                if slot is None:
                    self.no_slot = "every agent slot of this machine is in use"
                    return
            leased = None
            try:
                leased = self.store.acquire(
                    self.limits.concurrent_writers, self.limits.lease_seconds, self._role
                )
            finally:
                if leased is None and slot:
                    slot.close()
            if leased is None:
                return
            self.executor.submit(self._execute_in, slot, *leased)

    def _execute_in(self, slot: IO[str] | None, task: Task, attempt: Attempt) -> None:
        try:
            self.execute(task, attempt)
        finally:
            if slot:
                slot.close()

    def held_back_by(self) -> dict[str, str]:
        """Why ready tasks get no agent, apart from this project's own runs."""
        return self.holds | ({"slots": self.no_slot} if self.no_slot else {})

    def _held_back(self) -> bool:
        """An agent on a full machine, or with Gitea away, would only waste a run."""
        now = self.store.clock()
        if self.holds and now < self._hold_until:
            return True
        self._hold_until = now + HOLD_SECONDS
        holds = shortages(self.measure(), self.config.alerts)
        try:
            self.gitea.branch(self.config.base_branch)
        except Exception as error:
            holds["gitea"] = f"Gitea does not answer: {error}"
            self._failed("gitea", error)
        else:
            self.troubles.pop("gitea", None)
        if holds and holds.keys() != self.holds.keys():
            log.warning("no new agent runs: %s", "; ".join(holds.values()))
        self.holds = holds
        return bool(holds)

    @staticmethod
    def _run_name(attempt: Attempt) -> str:
        return f"{task_key(attempt['task_id'])}-{attempt['number']}"

    def run_dir(self, attempt: Attempt) -> Path:
        return self.config.data_dir / "runs" / self._run_name(attempt)

    def execute(self, task: Task, attempt: Attempt) -> None:
        name = self._run_name(attempt)
        run_dir = self.run_dir(attempt)
        workdir = self.config.data_dir / "work" / name
        shelf = self.config.data_dir / "work" / f"{name}.knowledge"
        try:
            with self._lease_kept(attempt) as lost:
                self._execute(task, attempt, run_dir, workdir, shelf, lost)
        except LeaseLost:
            log.info("%s: lease lost, result discarded", name)
        except Exception as error:
            log.exception("%s failed", name)
            self._handle_crash(task, attempt, error)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            shutil.rmtree(shelf, ignore_errors=True)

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
        self,
        task: Task,
        attempt: Attempt,
        run_dir: Path,
        workdir: Path,
        shelf: Path,
        lost: threading.Event,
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
        # Until its first commit a task follows the base branch, so that one that waited for
        # another task's files starts from the merged result.
        base = task["base_sha"] if task["head_sha"] else None
        base = base or self.workspace.remote_head(self.config.base_branch)
        if base is None:
            raise RuntimeError(f"{self.config.base_branch} does not exist")
        parent = task["head_sha"] or base
        self.store.record_start(attempt, base, parent)
        shutil.rmtree(workdir, ignore_errors=True)
        self.workspace.checkout(parent, task["branch"], workdir)
        knowledge = self._look_up(task, attempt["role"], parent, shelf.resolve())
        if knowledge:
            # Kept with the run's output, to see later what the agent was pointed to.
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "knowledge.md").write_text(knowledge)

        role = attempt["role"]
        profile = self.config.models[attempt["profile"]]
        switch = self.router.has_other(role, attempt["profile"])
        result = self.runner.run(
            RunSpec(
                prompt=build_prompt(task | {"base_sha": base}, self.config, knowledge),
                workdir=workdir.resolve(),
                run_dir=run_dir.resolve(),
                profile=profile,
                max_seconds=self.limits.max_minutes_per_attempt * 60,
                max_cost_usd=budget,
                tools=LEAD_TOOLS if role == "lead" else None,
                read_only=(shelf.resolve(),) if knowledge else (),
                provider_patience=PROVIDER_PATIENCE_SECONDS if switch else None,
            ),
            lambda: not (self.stopping or lost.is_set()),
        )
        self.store.record_usage(attempt, result.usage, result.cost_usd, result.summary)
        if result.status is not Status.SUCCESS:
            self._run_failed(task, attempt, result)
            return
        kind = Kind(attempt["kind"])
        if kind is Kind.PLAN:
            self._planned(task, attempt, result.text)
        elif kind is Kind.TRIAGE:
            self._ruled(task, attempt, result.text)
        elif kind is Kind.QA:
            self._checked(task, attempt, parent, workdir, result)
        else:
            self._publish(task, attempt, parent, workdir, result)

    def _look_up(self, task: Task, role: str, commit: str, shelf: Path) -> str:
        """Put what the project knows at this commit next to the checkout.

        It is a help and not a condition, so a run goes on without it.
        """
        if self.config.knowledge is None:
            return ""
        try:
            index = self.knowledge.for_role(commit, role)
            shutil.rmtree(shelf, ignore_errors=True)
            shelf.mkdir(parents=True)
            index.write(shelf)
            brief = index.brief(query_for(task), shelf)
        except Exception as error:
            log.exception("%s runs without project knowledge", task_key(task["id"]))
            self._failed("knowledge", error)
            return ""
        self.troubles.pop("knowledge", None)
        return brief

    def _planned(self, task: Task, attempt: Attempt, text: str) -> None:
        try:
            plan = reports.parse(reports.Plan, text)
        except ValueError as error:
            self._try_again(task, attempt, "rejected", str(error))
            return
        done: dict[str, Any] = {"run_failures": 0, "rejection": ""}
        if plan.decision == "ask":
            self._ask_person(attempt, plan.message)
            return
        self.store.finish(
            attempt,
            "success",
            State.QUEUED,
            reason=f"criteria confirmed: {plan.message}",
            handoff=handoff("lead", "test_writer", "write failing tests for the criteria"),
            next_kind=Kind.WRITE_TESTS,
            brief=plan.message,
            files=json.dumps(plan.files),
            **done,
        )

    def _ask_person(self, attempt: Attempt, question: str) -> None:
        self.store.finish(
            attempt,
            "success",
            State.BLOCKED,
            reason=f"the lead asks: {question}",
            handoff=handoff("lead", "person", "answer the question, then retry with a note"),
            run_failures=0,
            rejection="",
        )

    def _ruled(self, task: Task, attempt: Attempt, text: str) -> None:
        """Act on the lead's decision about a defect. The limits still apply."""
        try:
            ruling = reports.parse(reports.Ruling, text)
        except ValueError as error:
            self._try_again(task, attempt, "rejected", str(error))
            return
        done: dict[str, Any] = {"run_failures": 0, "rejection": ""}
        if ruling.decision == "ask":
            self._ask_person(attempt, ruling.message)
        elif ruling.decision == "return_to_qa":
            self.store.finish(
                attempt,
                "success",
                State.QUEUED,
                reason=f"the lead does not accept the defect: {ruling.message}",
                judged={"qa": False},
                handoff=handoff("lead", "qa", "check this commit again"),
                next_kind=Kind.QA,
                qa_sha=None,
                feedback=f"The lead did not accept QA's last report:\n{ruling.message}",
                **done,
            )
        else:
            report, _ = reports.load(task["qa_report"])
            confirmed = {"qa": True, "developer": False}
            done |= {
                "next_kind": Kind.REPAIR,
                "feedback": "\n\n".join(
                    [
                        f"The lead's decision:\n{ruling.message}",
                        "QA's defects:\n" + ("\n".join(report.defects) or "see the CI result"),
                        task["feedback"],
                    ]
                ),
            }
            if task["repair_attempts"] >= self.limits.repair_attempts:
                self.store.finish(
                    attempt,
                    "success",
                    State.FIX_REQUIRED,
                    State.ESCALATED,
                    reason=f"defect confirmed, but all {self.limits.repair_attempts} repairs are"
                    f" used: {ruling.message}",
                    judged=confirmed,
                    handoff=handoff("lead", "person", "decide whether to continue"),
                    **done,
                )
                return
            self.store.finish(
                attempt,
                "success",
                State.FIX_REQUIRED,
                State.QUEUED,
                reason=f"defect confirmed: {ruling.message}",
                judged=confirmed,
                handoff=handoff("lead", "developer", "fix the defect"),
                repair_attempts=task["repair_attempts"] + 1,
                **done,
            )

    def _checked(
        self, task: Task, attempt: Attempt, parent: str, workdir: Path, result: RunResult
    ) -> None:
        """Keep QA's report, and push its tests so that CI can judge them."""
        tests = self.config.test_paths
        tree = self.workspace.snapshot(workdir, parent)
        changes = self.workspace.changes(parent, tree)
        now = self.workspace.locked_files(tree, tests)
        before = self.workspace.locked_files(task["spec_sha"], tests)
        found = [
            f"{path}: QA may not change a test it did not add"
            for path, meta in before.items()
            if now.get(path) != meta
        ]
        if changes:
            found += policy.violations(
                changes,
                writing_tests=True,
                test_paths=tests,
                protected=self.config.all_protected,
                max_files=self.limits.max_changed_files,
            )
        try:
            report = reports.parse_report(result.text, len(json.loads(task["acceptance"])))
        except ValueError as error:
            found.append(str(error))
        found = found or self._unfit(tree, changes, result.secrets)
        if found:
            self._try_again(task, attempt, "rejected", "\n".join(found[:20]))
            return
        attempt = attempt | {"report": reports.dump(report, sorted(now.keys() - before.keys()))}
        if changes:
            self._push(task, attempt, parent, tree, changes)
        else:
            self._published(task, attempt, parent)

    def _publish(
        self, task: Task, attempt: Attempt, parent: str, workdir: Path, result: RunResult
    ) -> None:
        writing_tests = attempt["kind"] == Kind.WRITE_TESTS
        tree = self.workspace.snapshot(workdir, parent)
        changes = self.workspace.changes(parent, tree)
        found = policy.violations(
            changes,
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
                found = ["test files differ from the last test commit"]
        found = found or self._unfit(tree, changes, result.secrets)
        if found:
            self._try_again(task, attempt, "rejected", "\n".join(found[:20]))
            return
        self._push(task, attempt, parent, tree, changes)

    def _unfit(self, tree: str, changes: list[policy.Change], secrets: Iterable[str]) -> list[str]:
        """Reasons in the files themselves not to publish them.

        Only a plain copy of a secret is found. An agent that wants to hide one can.
        """
        sizes = self.workspace.sizes(tree)
        files = {change.path: sizes[change.path] for change in changes if change.path in sizes}
        if sum(size for _, size in files.values()) > MAX_COMMIT_BYTES:
            return [f"the changed files have more than {MAX_COMMIT_BYTES // 1_000_000} MB"]
        held = {
            value
            for value in (*known_secrets(self.config), *secrets)
            if len(value) >= SHORTEST_IN_COMMIT
        }
        found = []
        contents = self.workspace.contents([blob for blob, _ in files.values()])
        for path, content in zip(files, contents, strict=True):
            if any(value in path or value.encode() in content for value in held):
                # The path may be the secret, so it is not repeated then.
                shown = "a file name" if any(value in path for value in held) else path
                found.append(f"{shown}: holds a credential of ForgeZ or of this run")
        return found

    def _push(
        self,
        task: Task,
        attempt: Attempt,
        parent: str,
        tree: str,
        changes: list[policy.Change],
    ) -> None:
        if taken := self.store.claim_files(attempt, [change.path for change in changes]):
            found = [f"{path}: {key} is changing this and is not merged yet" for path, key in taken]
            self._try_again(task, attempt, "rejected", "\n".join(found[:20]))
            return
        kind = Kind(attempt["kind"])
        verb = VERBS.get(kind, kind.replace("_", " "))
        head = self.workspace.commit(
            tree,
            parent,
            f"{task_key(task['id'])}: {verb}\n\n{task['title']}\n\n"
            f"ForgeZ-Attempt: {attempt['number']}\nForgeZ-Model: {attempt['model']}",
        )
        self.store.record_intent(attempt, head, attempt["report"])
        self.workspace.push(head, task["branch"], task["head_sha"])
        self._published(task, attempt, head)

    def _published(self, task: Task, attempt: Attempt, head: str) -> None:
        """The commit is on the branch. Safe to repeat after a crash."""
        updates: dict[str, Any] = {}
        reason = f"pushed {head[:10]}"
        if attempt["kind"] == Kind.QA:
            updates = {"qa_sha": head, "qa_report": attempt["report"], "locked_sha": head}
            report, _ = reports.load(attempt["report"])
            reason = f"QA checked {task['head_sha'][:10]}: {_verdict(report)}" + (
                f"; its tests are in {head[:10]}" if head != task["head_sha"] else ""
            )
        path = [State.RED_PENDING if task["phase"] == Phase.RED else State.CI_PENDING]
        if task["pr_number"] is None:
            pull = self.gitea.ensure_pull(
                task["branch"],
                self.config.base_branch,
                f"{task_key(task['id'])}: {task['title']}",
                self._pull_body(task),
            )
            updates |= {"pr_number": pull["number"], "pr_url": pull["html_url"]}
            path.insert(0, State.PR_OPEN)
        now = self.store.clock()
        self.store.finish(
            attempt,
            "success",
            *path,
            reason=reason,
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
            "afterwards. QA may add more tests. Only a person may merge this."
        )

    def _run_failed(self, task: Task, attempt: Attempt, result: RunResult) -> None:
        if result.status is Status.OVER_BUDGET:
            self.store.finish(attempt, "over_budget", State.ESCALATED, reason=result.summary)
        elif result.status is Status.CANCELLED:
            # Only a shutdown gets here; an operator's cancel already took the lease.
            self.store.finish(attempt, "interrupted", State.QUEUED, reason="controller stopping")
        elif result.status is Status.UNAVAILABLE:
            self._provider_failed(task, attempt, result.summary)
        else:
            self._try_again(task, attempt, "failed", result.summary)

    def _provider_failed(self, task: Task, attempt: Attempt, why: str) -> None:
        """Let another approved model take over. Each model gets one such switch in a task."""
        name = attempt["profile"]
        before = any(
            (a["profile"], a["outcome"]) == (name, "unavailable")
            for a in self.store.attempts(task["id"])
        )
        if before or not self.router.has_other(attempt["role"], name):
            self._try_again(task, attempt, "unavailable", why)
            return
        self.store.finish(
            attempt, "unavailable", State.QUEUED, reason=f"{why}; another model takes over"
        )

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
            self._book_lost_run(attempt)
            head = attempt["head_sha"]
            if head and self.workspace.remote_head(task["branch"]) == head:
                self._published(task, attempt, head)
            else:
                self._try_again(task, attempt, "lost", "the worker stopped before publishing")

    def _book_lost_run(self, attempt: Attempt) -> None:
        """Count what a run had cost when its controller died, so the task's cap still holds."""
        run_dir = self.run_dir(attempt)
        shutil.rmtree(run_dir / "home", ignore_errors=True)
        if attempt["usage"] == "{}" and (used := spent(run_dir, attempt["model"])):
            self.store.record_usage(attempt, used.usage, used.cost_usd, used.summary)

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
            self.alive()
            name = f"check of {task_key(task['id'])}"
            self.store.schedule_check(
                task["id"], self.store.clock() + self.limits.reconcile_seconds
            )
            try:
                self._reconcile(task)
            except Conflict as error:
                log.info("%s", error)
            except Exception as error:
                log.exception("could not check %s", task_key(task["id"]))
                self._failed(name, error)
                continue
            self.troubles.pop(name, None)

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
        self.store.move(
            task, State.MERGED, actor=who, reason=reason, merge_sha=pull.get("merge_commit_sha")
        )

    def _read_ci(self, task: Task) -> None:
        red = task["state"] == State.RED_PENDING
        required = self.config.test_checks if red else self.config.required_checks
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
        elif task["qa_sha"] == task["head_sha"]:
            self._qa_result(task, result)
        elif result.verdict is Verdict.SUCCESS:
            self.store.move(
                task,
                State.QUEUED,
                reason=result.detail,
                judged={"developer": True},
                handoff=handoff("developer", "qa", "check this commit against the criteria"),
                next_kind=Kind.QA,
                feedback="",
                rejection="",
            )
        else:
            self._ci_failed(task, result.detail, self.gitea.logs(result.job_ids))

    def _ci_failed(self, task: Task, detail: str, evidence: str) -> None:
        """Start one more repair, unless the limit is reached or repairs change nothing."""
        used, mark = task["repair_attempts"], failure_mark(evidence)
        same = task["same_failures"] + 1 if mark and mark == task["failure_mark"] else 0
        same = min(same, used)  # a retry or a review starts the count again
        updates: dict[str, Any] = {
            "feedback": evidence,
            "failure_mark": mark,
            "same_failures": same,
        }
        if used >= self.limits.repair_attempts:
            stop = f"all {self.limits.repair_attempts} repairs are used"
        elif same >= self.limits.repeated_failures:
            stop = f"{same} repairs in a row left the same failure"
        else:
            self.store.move(
                task,
                State.FIX_REQUIRED,
                State.QUEUED,
                reason=detail,
                judged={"developer": False},
                handoff=handoff("ci", "developer", "fix the failure"),
                next_kind=Kind.REPAIR,
                repair_attempts=used + 1,
                **updates,
            )
            return
        self.store.move(
            task,
            State.FIX_REQUIRED,
            State.ESCALATED,
            reason=f"{detail}; {stop}",
            judged={"developer": False},
            handoff=handoff("ci", "person", "decide whether to continue"),
            next_kind=Kind.REPAIR,
            **updates,
        )

    def _qa_result(self, task: Task, result: CheckResult) -> None:
        """QA has reported on this commit and CI has run it, with QA's tests in it."""
        report, tests = reports.load(task["qa_report"])
        if result.verdict is Verdict.SUCCESS and not report.defects:
            acceptance = json.loads(task["acceptance"])
            summary = f"{len(acceptance)} of {len(acceptance)} criteria met"
            self.gitea.publish_qa(
                task["pr_number"],
                task["head_sha"],
                QA_CHECK,
                summary,
                reports.evidence_text(report, acceptance, tests),
            )
            self.store.move(
                task,
                State.REVIEW_PENDING,
                reason=f"QA: {summary}; {result.detail}",
                judged={"qa": True},
                handoff=handoff("qa", "person", "review the code and the evidence"),
                feedback="",
                next_check_at=0,
            )
            return
        if result.verdict is Verdict.SUCCESS:
            found = "; ".join(report.defects)
        else:
            found = f"{_verdict(report)}, and with QA's tests CI {result.detail}"
        updates: dict[str, Any] = {
            "next_kind": Kind.TRIAGE,
            "feedback": f"CI on {task['head_sha'][:10]}: {result.detail}\n"
            f"{self.gitea.logs(result.job_ids)}".strip(),
        }
        if task["discussion_rounds"] >= self.limits.discussion_rounds:
            self.store.move(
                task,
                State.ESCALATED,
                reason=f"all {self.limits.discussion_rounds} discussion rounds are used: {found}",
                handoff=handoff("qa", "person", "decide whether to continue"),
                **updates,
            )
            return
        self.store.move(
            task,
            State.QUEUED,
            reason=f"QA found a problem: {found}",
            handoff=handoff("qa", "lead", "decide who acts on this"),
            discussion_rounds=task["discussion_rounds"] + 1,
            **updates,
        )

    def _red_result(self, task: Task, verdict: Verdict, job_ids: list[int]) -> None:
        if verdict is Verdict.SUCCESS:
            self.store.move(
                task,
                State.BLOCKED,
                reason="the new tests pass without the change, so they prove nothing",
                judged={"test_writer": False},
            )
            return
        self.store.move(
            task,
            State.QUEUED,
            reason="the new tests fail as expected; test files are now locked",
            judged={"test_writer": True},
            handoff=handoff("test_writer", "developer", "make these tests pass"),
            phase=Phase.GREEN,
            next_kind=Kind.IMPLEMENT,
            locked_sha=task["head_sha"],
            spec_sha=task["head_sha"],
            feedback=self.gitea.logs(job_ids),
        )

    def _read_reviews(self, task: Task) -> None:
        unseen = self.gitea.change_requests(task["pr_number"], task["last_review_id"])
        reviews = [r for r in unseen if r["login"] in self.config.gitea.reviewers]
        if not reviews:
            return
        request = "\n\n".join(
            "\n".join([f"{r['login']} on {r['commit_id'][:10]}: {r['body']}", *r["comments"]])
            for r in reviews
        )
        updates: dict[str, Any] = {
            "feedback": "",
            "guidance": f"{task['guidance']}\n\n{request}".strip(),
            "last_review_id": max(r["id"] for r in reviews),
        }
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
            handoff=handoff("person", "developer", "make the requested changes"),
            next_kind=Kind.REVIEW_FIX,
            review_rounds=task["review_rounds"] + 1,
            # A person asked for new work, so it gets its own repairs and discussion.
            repair_attempts=0,
            discussion_rounds=0,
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
        updates: dict[str, Any] = self._adopt(task) | {
            "run_failures": 0,
            "repair_attempts": 0,
            "discussion_rounds": 0,
            "not_before": 0,
            "rejection": "",
            "budget_usd": task["budget_usd"] + add_budget,
        }
        if rewrite_tests:
            updates |= {"phase": Phase.RED, "next_kind": Kind.WRITE_TESTS, "qa_sha": None}
        if note:
            updates["guidance"] = f"{task['guidance']}\n\n{actor}: {note}".strip()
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
        locked = task["external_sha"] if task["locked_sha"] else None
        updates = {
            "head_sha": task["external_sha"],
            "external_sha": None,
            "locked_sha": locked,
            "spec_sha": locked,
            "qa_sha": None,
        }
        if task["next_kind"] == Kind.TRIAGE:
            updates["next_kind"] = Kind.QA  # the report was about another commit
        return updates

    def halt(self, actor: str) -> None:
        """Emergency stop: end every agent run now, and start none until a person resumes."""
        stopped = self.store.halt(self.config.project, actor, f"emergency stop by {actor}")
        log.warning("emergency stop by %s; %s runs ended", actor, len(stopped))

    # Outbox and old files

    def deliver(self) -> None:
        for message in self.store.due_messages():
            try:
                self.notifier.send(json.loads(message["payload"]))
            except Exception:
                log.exception("notification %s failed", message["id"])
                self.store.mark_unsent(message["id"])
            else:
                self.store.mark_sent(message["id"])

    def tidy(self) -> None:
        """Delete old agent output. During an emergency stop it stays, as evidence."""
        now = self.store.clock()
        if now < self._tidy_at or self.store.project(self.config.project)["halted"]:
            return
        self._tidy_at = now + TIDY_SECONDS
        runs = self.config.data_dir / "runs"
        in_use = {self._run_name(attempt) for attempt in self.store.live_attempts()}
        for run in runs.iterdir() if runs.exists() else ():
            old = now - run.stat().st_mtime > self.limits.keep_run_days * 86400
            if old and run.name not in in_use:
                shutil.rmtree(run)
