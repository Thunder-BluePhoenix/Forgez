"""Tasks side by side: files, the month's budget, and the machine's agent slots."""

import json
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from controller.api import create_app
from controller.policy import overlap
from controller.reports import Plan, parse
from controller.service import take_slot
from controller.states import Kind
from controller.store import Store, Task
from tests.conftest import GREEN, READY, RED, SETUP, Factory, Step, git, ready, write

ROOT = Path(__file__).parent.parent


def role(kind: Kind) -> tuple[str, str]:
    return "developer", "m"


def merge(factory: Factory, task: Task) -> None:
    """Merge as a person does in Gitea, in the remote repository itself."""
    git(factory.remote, "update-ref", "refs/heads/main", task["head_sha"])
    factory.gitea.pulls[task["pr_number"] - 1] |= {
        "merged": True,
        "merged_by": {"login": "rahul"},
        "head": {"ref": task["branch"], "sha": task["head_sha"]},
    }


def get(factory: Factory, path: str) -> dict:
    app = create_app(factory.config, factory.store, factory.engine, "s", {"rahul": "t"})
    return TestClient(app, headers={"Authorization": "Bearer t"}).get(path).json()


# Files


@pytest.mark.parametrize(
    ("one", "two", "same"),
    [
        ("app.py", "app.py", True),
        ("app", "app/x/y.py", True),
        ("app/x.py", ".", True),
        ("app", "apple/x.py", False),
        ("app/x.py", "app/y.py", False),
    ],
)
def test_overlap(one: str, two: str, same: bool) -> None:
    assert overlap(one, two) is overlap(two, one) is same


@pytest.mark.parametrize("files", [[], ["/etc/passwd"], ["../x"], ["**/hooks.py"]])
def test_a_plan_names_usable_files(files: list[str]) -> None:
    with pytest.raises(ValueError):
        parse(Plan, json.dumps({"decision": "ready", "message": "go", "files": files}))


def test_a_plan_may_name_directories() -> None:
    text = json.dumps({"decision": "ready", "message": "go", "files": ["./a/", "b/**", "."]})
    assert parse(Plan, text).files == ["a", "b", "."]


def test_a_task_waits_for_files_and_starts_from_the_merged_result(factory: Factory) -> None:
    factory.submit(RED, GREEN)
    factory.tick()
    second = factory.submit(write("tests/test_more.py", "assert False\n"))
    first, waiting = factory.tick(), factory.store.task(second)
    assert first["state"] == "RED_PENDING"
    # Its plan is made, and it has started nothing.
    assert (waiting["state"], waiting["next_kind"], waiting["head_sha"]) == (
        "QUEUED",
        "write_tests",
        None,
    )
    for shown in (get(factory, "/tasks")[1], get(factory, "/tasks/2")):
        assert shown["waits_for"].startswith("FZ-001 to be merged")
    # It does not wait for an agent, so nobody is called.
    assert factory.store.ready() == []
    factory.tick(3600)
    assert "queue" not in factory.engine.monitor.problems()

    merge(factory, factory.task)
    factory.tick()
    done = factory.store.task(second)
    assert factory.task["state"] == "MERGED"
    assert (done["state"], done["base_sha"]) == ("RED_PENDING", first["head_sha"])
    assert get(factory, "/tasks/2")["waits_for"] == ""


def test_unrelated_tasks_do_not_wait(factory: Factory) -> None:
    factory.runner.lead_steps = [READY, ready("other.py", "tests/test_other.py")]
    factory.submit(RED)
    factory.tick()
    second = factory.submit(write("tests/test_other.py", "assert False\n"))
    factory.tick()
    states = [task["state"] for task in factory.store.tasks()]
    assert states == ["RED_PENDING", "RED_PENDING"], factory.store.task(second)["reason"]


@pytest.mark.parametrize("end", ["cancelled", "stopped before a commit"])
def test_a_task_that_will_not_merge_lets_go_of_its_files(factory: Factory, end: str) -> None:
    if end == "cancelled":
        factory.submit(RED)
        factory.tick()
        factory.store.cancel(1, "rahul")
    else:
        factory.submit(write("app.py", "not a test"))
        for _ in range(4):
            factory.tick(500)
        assert factory.task["state"] == "BLOCKED"
    second = factory.submit(RED)
    factory.tick()
    assert factory.store.task(second)["state"] == "RED_PENDING"


def test_a_file_nobody_planned_is_still_not_changed_twice(factory: Factory) -> None:
    factory.runner.lead_steps = [READY, ready("other.py", "tests/test_other.py")]
    factory.submit(RED)
    factory.tick()
    second = factory.submit(RED, write("tests/test_other.py", "assert False\n"))
    factory.tick()
    task = factory.store.task(second)
    assert task["state"] == "QUEUED" and task["head_sha"] is None
    assert "tests/test_name.py: FZ-001 is changing this" in task["rejection"]
    factory.tick(60)
    assert factory.store.task(second)["state"] == "RED_PENDING"
    assert factory.runner.specs[-1].prompt.count("FZ-001 is changing this") == 1


def test_files_outside_the_plan_are_held_after_a_commit(factory: Factory) -> None:
    factory.runner.lead_steps = [ready("app.py")]
    factory.submit(RED)
    factory.tick()
    assert json.loads(factory.task["files"]) == ["app.py", "tests/test_name.py"]


# The month's budget


def test_the_budget_covers_whatever_running_agents_may_still_spend(tmp_path: Path) -> None:
    factory = Factory(tmp_path, max_cost_per_month_usd=2.5)
    store = factory.store
    for _ in range(3):
        factory.submit(RED)  # each may spend 1.00
    first, second = store.acquire(9, 60, role), store.acquire(9, 60, role)
    assert first and second and store.acquire(9, 60, role) is None
    assert store.waits_for()[3].startswith("running agents to finish")
    assert store.over_budget() == []
    # What the first run did not use is free again.
    store.record_usage(first[1], {"requests": 1}, 0.2, "done")
    store.finish(first[1], "success", "QUEUED", reason="x")
    assert store.month("pilot") == {"budget_usd": 2.5, "spent_usd": 0.2, "reserved_usd": 1.0}
    third = store.acquire(9, 60, role)
    assert third and store.acquire(9, 60, role) is None


def test_a_spent_budget_stops_new_runs_until_next_month(tmp_path: Path) -> None:
    factory = Factory(tmp_path, max_cost_per_month_usd=1.05)
    factory.clock.now = datetime(2026, 12, 30, 12).timestamp()
    factory.submit(RED)
    factory.tick()  # the lead is free here, and writing the tests costs 0.10
    factory.store.cancel(1, "rahul")
    second = factory.submit(RED)
    factory.tick()
    assert factory.store.attempts(second) == []
    assert "$0.95 left this month" in get(factory, "/tasks/2")["waits_for"]
    alert = factory.engine.monitor.problems()["budget"]
    assert "$0.10 of this month's $1.05 is spent" in alert and "FZ-002" in alert
    assert get(factory, "/project")["month"]["spent_usd"] == pytest.approx(0.1)

    factory.clock.now = datetime(2027, 1, 1, 0, 1).timestamp()
    factory.tick()
    assert factory.store.task(second)["state"] == "RED_PENDING"
    assert "budget" not in factory.engine.monitor.problems()


def test_a_new_budget_counts_after_a_restart(tmp_path: Path) -> None:
    factory = Factory(tmp_path, max_cost_per_month_usd=0.5)
    factory.submit(RED)
    assert factory.tick()["state"] == "QUEUED"
    limits = factory.config.limits.model_copy(update={"max_cost_per_month_usd": None})
    factory.config = factory.config.model_copy(update={"limits": limits})
    factory.restart()
    assert factory.tick()["state"] == "RED_PENDING"


# Agent slots


def test_projects_share_the_slots_of_a_machine(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    (slots / "1").touch(0o444)
    factory = Factory(tmp_path)
    factory.config = factory.config.model_copy(update={"agent_slots": slots})
    factory.restart()
    factory.submit(RED)

    other = take_slot(slots)  # another project's agent
    assert other and take_slot(slots) is None
    assert factory.tick()["state"] == "QUEUED"
    factory.tick(700)
    assert "every agent slot" in factory.engine.monitor.problems()["queue"]
    assert "slots" in get(factory, "/metrics")["queue"]["held_back_by"]
    other.close()
    assert factory.tick(1)["state"] == "RED_PENDING"
    assert get(factory, "/metrics")["queue"]["held_back_by"] == {}
    free = take_slot(slots)  # given back after the run
    assert free
    free.close()


def test_missing_slots_allow_no_agent(tmp_path: Path) -> None:
    factory = Factory(tmp_path)
    factory.config = factory.config.model_copy(update={"agent_slots": tmp_path / "none"})
    factory.restart()
    factory.submit(RED)
    assert factory.tick()["state"] == "QUEUED"
    assert "cannot be read" in factory.engine.held_back_by()["slots"]


# A database from before


def test_tasks_of_an_earlier_version_go_on(factory: Factory) -> None:
    factory.submit(RED, GREEN)
    factory.tick()
    db = sqlite3.connect(factory.store.path)
    for table, column in (
        ("tasks", "files"),
        ("attempts", "reserved_usd"),
        ("projects", "monthly_budget_usd"),
    ):
        db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    db.commit()
    db.close()
    Store(factory.store.path)
    factory.restart()
    factory.gitea.report(factory.task["head_sha"], "success", SETUP)
    assert factory.ci("failure")["state"] == "CI_PENDING"
    assert json.loads(factory.task["files"]) == ["app.py"]


def test_two_agents_work_at_the_same_time(tmp_path: Path) -> None:
    factory = Factory(tmp_path, concurrent_writers=2)
    both = threading.Barrier(2, timeout=20)

    def together(path: str) -> Step:
        def step(workdir: Path) -> None:
            both.wait()  # breaks unless the other agent runs now too
            write(path, "assert False\n")(workdir)

        return step

    factory.runner.lead_steps = [READY, ready("other.py", "tests/test_other.py")]
    factory.submit(RED)
    factory.submit(RED)
    for _ in range(2):  # the lead reads both first
        factory.clock.now += 1
        leased = factory.store.acquire(1, 60, factory.engine._role)
        assert leased and leased[1]["kind"] == Kind.PLAN
        factory.engine.execute(*leased)
    factory.runner.steps = [together("tests/test_name.py"), together("tests/test_other.py")]
    with ThreadPoolExecutor(2) as pool:
        factory.engine.executor = pool
        factory.engine.dispatch()
    states = [(task["state"], task["rejection"]) for task in factory.store.tasks()]
    assert states == [("RED_PENDING", ""), ("RED_PENDING", "")]


def test_a_killed_controller_gives_its_slot_back(tmp_path: Path) -> None:
    (tmp_path / "1").touch()
    hold = (
        "import pathlib, sys, time; from controller.service import take_slot;"
        "slot = take_slot(pathlib.Path(sys.argv[1])); print('held', flush=True); time.sleep(60)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", hold, str(tmp_path)], stdout=subprocess.PIPE, cwd=ROOT
    ) as other:
        assert other.stdout and other.stdout.readline() == b"held\n"
        assert take_slot(tmp_path) is None
        other.kill()
        other.wait()
    slot = take_slot(tmp_path)
    assert slot
    slot.close()
