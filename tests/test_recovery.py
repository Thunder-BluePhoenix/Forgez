"""Leases, restarts and crashes."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from adapters.omp import RunResult, Status
from controller.store import ADDED_COLUMNS, LeaseLost, Store
from tests.conftest import RED, Factory, to_green


def lease(store: Store, limit: int = 5):  # noqa: ANN201
    return store.acquire(limit, 60, lambda kind: ("developer", "m"))


def queued(factory: Factory, count: int = 1) -> None:
    for _ in range(count):
        factory.submit(RED)


def test_only_one_of_many_dispatchers_gets_a_task(factory: Factory) -> None:
    queued(factory)
    with ThreadPoolExecutor(8) as pool:
        won = [r for r in pool.map(lambda _: lease(factory.store), range(16)) if r]
    assert len(won) == 1


def test_writer_limit_spans_tasks(factory: Factory) -> None:
    queued(factory, 3)
    assert lease(factory.store, 2) and lease(factory.store, 2)
    assert lease(factory.store, 2) is None


def test_restart_requeues_a_task_whose_worker_died(factory: Factory) -> None:
    queued(factory)
    lease(factory.store)
    factory.restart()
    assert factory.tick(0)["state"] == "QUEUED"
    assert factory.store.attempts(1)[0]["outcome"] == "lost"
    assert factory.tick(31)["state"] == "RED_PENDING"


def test_crash_after_push_does_not_run_the_agent_again(factory: Factory) -> None:
    queued(factory)
    real_ensure = factory.engine.gitea.ensure_pull

    def crash(*args: object) -> dict:
        raise ConnectionError("Gitea went away")

    factory.engine.gitea.ensure_pull = crash  # type: ignore[method-assign]
    assert factory.tick()["state"] == "RUNNING"
    pushed = factory.store.attempts(1)[1]["head_sha"]
    assert factory.gitea.head(factory.task["branch"]) == pushed
    factory.engine.gitea.ensure_pull = real_ensure  # type: ignore[method-assign]
    factory.restart()
    task = factory.tick()
    assert (task["state"], task["head_sha"]) == ("RED_PENDING", pushed)
    assert len(factory.runner.specs) == 1


def test_gitea_outage_changes_nothing(factory: Factory) -> None:
    queued(factory)
    before = factory.tick()
    factory.gitea.down = True
    factory.tick()
    assert factory.task["revision"] == before["revision"]


def test_revoked_lease_cannot_finish(factory: Factory) -> None:
    queued(factory)
    leased = lease(factory.store)
    assert leased
    factory.store.cancel(1, "rahul")
    with pytest.raises(LeaseLost):
        factory.store.finish(leased[1], "success", "CI_PENDING", reason="late")
    with pytest.raises(LeaseLost):
        factory.store.record_intent(leased[1], "abc")


def test_cancel_stops_a_running_agent_and_books_its_cost(tmp_path: Path) -> None:
    factory = Factory(tmp_path, lease_seconds=5)
    started = threading.Event()

    def run(spec, still_wanted):  # noqa: ANN001, ANN202
        started.set()
        deadline = time.monotonic() + 20
        while still_wanted() and time.monotonic() < deadline:
            time.sleep(0.02)
        RED(spec.workdir)
        return RunResult(Status.CANCELLED, "stopped", cost_usd=0.3)

    factory.runner.run = run  # type: ignore[method-assign]
    queued(factory)
    with ThreadPoolExecutor(1) as pool:
        factory.engine.executor = pool
        factory.engine.tick()
        assert started.wait(10)
        factory.store.cancel(1, "rahul")
    assert factory.task["state"] == "CANCELLED"
    assert factory.task["cost_usd"] == pytest.approx(0.3)
    assert factory.workspace.remote_head(factory.task["branch"]) is None


def test_a_database_from_before_project_pause_still_opens(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, repo TEXT, base_branch TEXT)")
        db.execute("INSERT INTO projects VALUES ('pilot', 'r', 'main')")
    Store(path)
    assert Store(path).project("pilot")["paused"] == 0


def test_a_task_from_before_qa_goes_on(factory: Factory) -> None:
    to_green(factory)
    old = factory.task["locked_sha"]
    with sqlite3.connect(factory.store.path) as db:
        for table, name, _ in ADDED_COLUMNS:
            db.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
    factory.restart()
    assert factory.task["spec_sha"] == old
    assert factory.ci("success")["state"] == "REVIEW_PENDING"
