"""Alerts, measures, holding back new runs, and the emergency stop."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from adapters.omp import RunResult, Status
from controller.api import create_app
from controller.config import Backups, Config, Discord
from controller.evidence import failure_mark
from controller.host import Host
from controller.service import STALL_SECONDS
from tests.conftest import FIX, GREEN, RED, Factory, to_green, to_review, write


def client(factory: Factory) -> TestClient:
    app = create_app(factory.config, factory.store, factory.engine, "s", {"rahul": "t"})
    return TestClient(app, headers={"Authorization": "Bearer t"})


def later(factory: Factory, seconds: float = 31) -> None:
    factory.clock.now += seconds
    factory.engine.tick()


def alerts(factory: Factory) -> set[str]:
    return {alert["key"] for alert in factory.store.open_alerts()}


def with_config(factory: Factory, **changes: Any) -> None:
    factory.config = Config.model_validate(factory.config.model_dump() | changes)
    factory.restart()


def test_nothing_is_wrong_in_a_normal_run(factory: Factory) -> None:
    to_review(factory)
    assert factory.store.alerts_after(0, 100) == []


@pytest.mark.parametrize(
    ("host", "key"),
    [(Host(1, 8000, 0), "disk"), (Host(100, 100, 0), "memory"), (Host(100, None, 9), "load")],
)
def test_a_full_machine_starts_no_agent(factory: Factory, host: Host, key: str) -> None:
    factory.host, healthy = host, factory.host
    factory.submit(RED)
    assert factory.tick()["state"] == "QUEUED"
    assert alerts(factory) == {key}
    factory.host = healthy
    assert factory.tick()["state"] == "RED_PENDING"


def test_a_gitea_outage_wastes_no_runs_and_raises_one_alert(factory: Factory) -> None:
    factory.submit(RED)
    factory.gitea.down = True
    for _ in range(20):
        factory.tick()
    assert (factory.task["state"], factory.task["run_failures"]) == ("QUEUED", 0)
    assert not factory.store.attempts(1)
    # Ten minutes in, the waiting task is worth its own alert, with the reason.
    assert alerts(factory) == {"engine", "queue"}
    raised = factory.store.alerts_after(0, 100)
    assert len(raised) == 2 and "Gitea does not answer" in raised[1]["message"]

    factory.gitea.down = False
    assert factory.tick()["state"] == "RED_PENDING"
    assert alerts(factory) == {"engine", "queue"}  # not cleared at the first good look
    for _ in range(11):
        factory.tick()
    assert alerts(factory) == set()
    assert [a["kind"] for a in factory.store.alerts_after(0, 100)].count("cleared") == 2


def test_an_open_alert_is_not_raised_again_after_a_restart(factory: Factory) -> None:
    factory.host = Host(1, 8000, 0)
    later(factory)
    factory.restart()
    later(factory)
    assert len(factory.store.alerts_after(0, 100)) == 1


def test_slow_ci_is_reported_before_it_times_out(factory: Factory) -> None:
    to_green(factory)
    factory.tick(31 * 60)
    assert factory.task["state"] == "CI_PENDING"
    assert alerts(factory) == {"ci:FZ-001"}
    assert client(factory).get("/metrics").json()["ci"][0]["age"] >= 31 * 60


def test_a_run_that_cannot_be_recovered_is_reported(factory: Factory) -> None:
    factory.submit(RED)
    factory.store.acquire(1, 60, lambda kind: ("developer", "m"))
    factory.clock.now += 3000
    problems = factory.engine.monitor.problems()
    assert "not recovered" in problems["lease:FZ-001"]


def test_a_bridge_that_stops_reading_is_reported(factory: Factory) -> None:
    discord = Discord(guild_id=1, channel_id=2, role_id=3, users={4: "rahul"})
    with_config(factory, discord=discord.model_dump())
    http = client(factory)
    later(factory, 200)
    http.get("/audit?after=0", headers={"X-Forgez-Client": "discord"})
    later(factory, 200)
    assert alerts(factory) == set()
    http.get("/audit?after=0")  # somebody else reading is not the bridge
    later(factory, 200)
    assert alerts(factory) == {"bridge"}


def test_missing_and_old_backups_are_reported(factory: Factory, tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    with_config(factory, backups=Backups(dir=folder).model_dump())
    assert "no backup" in factory.engine.monitor.problems()["backup"]
    folder.mkdir()
    (folder / "forgez-19700112T120000Z.tar.gz").touch()  # 13:46 is "now" on the test's clock
    assert "backup" not in factory.engine.monitor.problems()
    factory.clock.now += 36 * 3600
    assert "38 hours old" in factory.engine.monitor.problems()["backup"]


def test_repairs_that_change_nothing_stop_early(factory: Factory) -> None:
    count = iter(range(100))
    to_green(factory, lambda d: write("app.py", f"x = {next(count)}\n")(d))
    for second in (1, 2):
        factory.gitea.log = f"2026-12-26T10:00:0{second}Z FAIL test_blank in 0.{second}s"
        assert factory.ci("failure")["state"] == "CI_PENDING"
        factory.setup_ok()
    task = factory.ci("failure")
    assert (task["state"], task["repair_attempts"]) == ("ESCALATED", 2)
    assert "left the same failure" in task["reason"]
    # A person who retries gets a fresh count.
    factory.engine.retry(task, "rahul", "try another way", False, 1)
    factory.tick()
    factory.setup_ok()
    assert factory.ci("failure")["state"] == "CI_PENDING"


# The parts that vary in a log from Gitea Runner 6.2.1.
RUNNER_LOG = """--- job {job} ---
2026-12-26T11:35:{job}.2575596Z Task: {job}
2026-12-26T11:35:{job}.2606719Z git checkout -q {sha}
2026-12-26T11:35:{job}.3422358Z   File "/root/.cache/act/{sha:.16}/hostexecutor/src/app.py", line 5
2026-12-26T11:35:{job}.3422469Z AssertionError: expected 3, got 5
2026-12-26T11:35:{job}.3423134Z Ran 1 test in 0.0{job}s
"""


def test_failure_marks() -> None:
    first = RUNNER_LOG.format(job=15, sha="f115201dba123eeb184961247f79bca463b7aeac")
    again = RUNNER_LOG.format(job=27, sha="bf818de140854c44ca6de93369f979fcb7b49443")
    assert failure_mark(first) == failure_mark(again)
    assert failure_mark(first) != failure_mark(first.replace("got 5", "got 4"))
    assert failure_mark("--- job 1 ---\n(log not available)") == failure_mark("") == ""


def test_the_same_failure_on_the_real_bench_is_recognized() -> None:
    """Two runs of the same failing code, from the Bench image and Gitea Runner 6.2.1."""
    folder = Path(__file__).parent / "fixtures"
    first = (folder / "bench_failed.log").read_text()
    again = (folder / "bench_failed_again.log").read_text()
    assert first != again and failure_mark(first) == failure_mark(again)
    other = again.replace("'Acme  Ltd' != 'Acme Ltd'", "'acme ltd' != 'Acme Ltd'")
    assert other != again and failure_mark(first) != failure_mark(other)


def test_every_failed_job_counts_for_the_mark() -> None:
    long = "--- job 2 ---\n" + "same line\n" * 200
    assert failure_mark(f"--- job 1 ---\nfailed: a\n{long}") != failure_mark(
        f"--- job 1 ---\nfailed: b\n{long}"
    )


def test_emergency_stop_ends_the_run_and_starts_no_more(tmp_path: Path) -> None:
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
    factory.submit(RED)
    factory.submit(RED)
    with ThreadPoolExecutor(1) as pool:
        factory.engine.executor = pool
        factory.engine.tick()
        assert started.wait(10)
        assert "rahul" in client(factory).post("/project/halt").json()["halted"]
    assert factory.task["state"] == "BLOCKED"
    assert factory.task["cost_usd"] == pytest.approx(0.3)
    assert factory.workspace.remote_head(factory.task["branch"]) is None
    assert factory.store.audit(1)[-1]["actor"] == "rahul"
    factory.tick()
    assert factory.store.task(2)["state"] == "QUEUED"
    assert alerts(factory) == {"halted"}
    assert client(factory).post("/project/resume").json()["halted"] == ""


def test_health_follows_the_engine(factory: Factory) -> None:
    http = client(factory)
    assert http.get("/healthz").status_code == 200
    factory.engine.beat -= STALL_SECONDS + 1
    assert http.get("/healthz").status_code == 503
    later(factory)
    assert http.get("/healthz").status_code == 200


def test_the_new_calls_need_a_token(factory: Factory) -> None:
    http = client(factory)
    http.headers["Authorization"] = "Bearer nope"
    for path in ("/metrics", "/report", "/alerts"):
        assert http.get(path).status_code == 401
    assert http.post("/project/halt").status_code == 401


def test_report(factory: Factory) -> None:
    to_green(factory, GREEN, FIX)
    factory.ci("failure")
    factory.setup_ok()
    factory.ci("success")
    factory.tick(600)
    factory.gitea.pulls[0] |= {"merged": True, "merged_by": {"login": "rahul"}}
    factory.tick(0)
    factory.tick(31)
    found = client(factory).get("/report").json()
    task = found["tasks"][0]
    assert (found["merged"], found["first_pass_ci_rate"]) == (1, 0)
    assert (task["repairs"], task["first_pass"]) == (1, False)
    assert task["review_seconds"] >= 600 and task["seconds"] > task["review_seconds"]
    assert task["models"]["anthropic/developer"]["runs"] == 2
    assert task["tests_passed_and_merged"]
    assert found["models"]["openai/test-writer"]["cost_usd"] == pytest.approx(0.1)


def test_a_killed_run_still_counts_its_cost(factory: Factory) -> None:
    factory.submit(RED)
    leased = factory.store.acquire(1, 60, lambda kind: ("test_writer", "openai/test-writer"))
    assert leased
    run_dir = factory.config.data_dir / "runs" / "FZ-001-1"
    (run_dir / "home").mkdir(parents=True)
    message = {
        "role": "assistant",
        "provider": "openai",
        "model": "test-writer",
        "usage": {"input": 100, "output": 20, "cost": {"total": 0.4}},
    }
    line = json.dumps({"type": "message_end", "message": message})
    (run_dir / "events.jsonl").write_text(f'{line}\n{{"type": "mess')
    factory.restart()
    factory.tick(0)
    assert factory.task["cost_usd"] == pytest.approx(0.4)
    assert not (run_dir / "home").exists()
    # If that worker was alive after all, its own report replaces the estimate.
    factory.store.record_usage(leased[1], {"requests": 1}, 0.5, "done")
    assert factory.task["cost_usd"] == pytest.approx(0.5)


def test_old_output_and_leftover_checkouts_are_deleted(factory: Factory) -> None:
    factory.clock.now = time.time()
    data = factory.config.data_dir
    for name in ("runs/FZ-009-1", "work/FZ-009-1"):
        (data / name).mkdir(parents=True)
    factory.restart()
    assert not (data / "work").exists()
    later(factory, 3601)
    assert (data / "runs/FZ-009-1").exists()
    factory.store.halt("pilot", "rahul", "incident")
    later(factory, 31 * 86400)
    assert (data / "runs/FZ-009-1").exists()
    factory.store.set_project_paused("pilot", False)
    later(factory, 3601)
    assert not (data / "runs/FZ-009-1").exists()
