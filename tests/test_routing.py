"""Which model gets a run, what its results count as, and what happens when a provider fails."""

from pathlib import Path
from typing import Any

import pytest

from adapters.omp import RunResult, Status
from controller.config import Config
from controller.store import Choice, Store
from tests.conftest import (
    FIX,
    GREEN,
    MET,
    NOT_MET,
    RED,
    Clock,
    Factory,
    answer,
    git,
    make_config,
    to_green,
    to_review,
    write,
)
from tests.test_monitor import client

DOWN = "529 overloaded"


def with_routing(config: Config, developer: dict[str, Any], **rules: Any) -> Config:
    data = config.model_dump()
    data["models"] |= {
        "local": {"model": "home/coder", "billing": "local"},
        "spare": {"model": "other/spare"},
    }
    data["routing"] = {"roles": {"developer": developer}, **rules}
    return Config.model_validate(data)


@pytest.fixture
def make(tmp_path: Path) -> Any:
    def made(developer: dict[str, Any], **rules: Any) -> Factory:
        factory = Factory(tmp_path)
        factory.config = with_routing(factory.config, developer, **rules)
        factory.restart()
        return factory

    return made


def down(_: Path) -> RunResult:
    return RunResult(Status.UNAVAILABLE, DOWN)


def runs(factory: Factory, role: str = "developer", task: int = 1) -> list[tuple[str, str, Any]]:
    return [
        (a["profile"], a["outcome"], a["verdict"])
        for a in factory.store.attempts(task)
        if a["role"] == role
    ]


def test_the_results_of_a_good_task(factory: Factory) -> None:
    to_review(factory)
    for role in ("lead", "test_writer", "developer", "qa"):
        assert [verdict for *_, verdict in runs(factory, role)] == ["good"], role


def test_code_that_fails_ci_is_a_bad_result(factory: Factory) -> None:
    to_green(factory, GREEN, FIX)
    factory.ci("failure")
    factory.setup_ok()
    factory.ci("success")
    assert [verdict for *_, verdict in runs(factory)] == ["bad", "good"]


@pytest.mark.parametrize(
    ("decision", "developer", "qa"), [("fix", "bad", "good"), ("return_to_qa", "good", "bad")]
)
def test_the_lead_settles_who_was_right(
    factory: Factory, decision: str, developer: str, qa: str
) -> None:
    qa_test = write("tests/test_qa.py", "assert True\n")
    factory.runner.lead_steps.append(answer({"decision": decision, "message": "because"}))
    factory.runner.qa_steps = [answer({**_report("not_met")}, qa_test), MET]
    to_green(factory, GREEN, FIX)
    factory.ci("success")  # QA adds a test, so its commit goes to CI too
    factory.setup_ok()
    factory.ci("success")
    assert runs(factory)[0][2] == developer
    assert runs(factory, "qa")[0][2] == qa


def _report(result: str) -> dict[str, Any]:
    return {"findings": [{"criterion": 1, "result": result, "evidence": "tried it"}]}


def test_tests_that_prove_nothing_are_a_bad_result(factory: Factory) -> None:
    factory.submit(RED)
    factory.tick()
    factory.setup_ok()
    assert factory.ci("success")["state"] == "BLOCKED"
    assert runs(factory, "test_writer")[0][2] == "bad"


def test_a_persons_commit_is_not_the_agents_result(factory: Factory, tmp_path: Path) -> None:
    to_green(factory, GREEN, FIX)
    clone = tmp_path / "person"
    git(tmp_path, "clone", "-q", "-b", factory.task["branch"], str(factory.remote), str(clone))
    write("app.py", "broken\n")(clone)
    git(clone, "commit", "-qam", "mine")
    git(clone, "push", "-q")
    assert factory.tick()["state"] == "BLOCKED"
    factory.engine.recheck(factory.task, "rahul")
    factory.setup_ok()
    factory.ci("failure")
    assert runs(factory)[0][2] is None


def test_a_failed_provider_hands_over_at_once_and_rests(make: Any) -> None:
    factory = make({"fallback": ["spare"]})
    to_green(factory, down, GREEN)
    assert runs(factory) == [("coder", "unavailable", None), ("spare", "success", None)]
    assert factory.task["run_failures"] == 0
    reasons = [row["reason"] for row in factory.store.audit(1)]
    assert any("(other/spare); instead of coder: its provider failed" in r for r in reasons)
    assert DOWN in factory.engine.monitor.problems()["model:coder"]
    assert factory.runner.specs[-1].provider_patience is None  # nothing else could take over

    task = factory.store.task(1)
    new = task | {"id": 99, "next_kind": "implement"}
    assert factory.engine.router.pick(new).profile == "spare"
    factory.clock.now += 16 * 60
    assert factory.engine.router.pick(new).profile == "coder"
    # The task that switched stays with its new model.
    assert factory.engine.router.pick(task | {"next_kind": "repair"}).profile == "spare"


def test_providers_that_all_fail_stop_the_task(make: Any) -> None:
    factory = make({"fallback": ["spare"]})
    factory.submit(RED, down)
    factory.tick()
    factory.setup_ok()
    factory.ci("failure")
    for _ in range(8):
        factory.tick(3600)
    assert factory.task["state"] == "BLOCKED"
    # One free switch for each model, then the usual limit.
    assert len(runs(factory)) <= 5


def test_without_a_fallback_a_failed_provider_uses_up_the_run_limit(factory: Factory) -> None:
    factory.submit(RED, down)
    factory.tick()
    factory.setup_ok()
    factory.ci("failure")
    for _ in range(4):
        factory.tick(3600)
    assert factory.task["state"] == "BLOCKED"
    assert {profile for profile, *_ in runs(factory)} == {"coder"} and len(runs(factory)) == 3


def test_bad_results_switch_only_if_the_config_says_so(make: Any) -> None:
    factory = make({"fallback": ["spare"], "switch_after": 1})
    to_green(factory, GREEN, FIX)
    factory.ci("failure")
    assert [profile for profile, *_ in runs(factory)] == ["coder", "spare"]
    assert "its last 1 results in this task were bad" in " ".join(
        row["reason"] for row in factory.store.audit(1)
    )


class History:
    """Finished runs, written straight to the store."""

    def __init__(self, tmp_path: Path, developer: dict[str, Any], **rules: Any) -> None:
        from controller.routing import Router

        self.clock = Clock()
        self.config = with_routing(make_config(tmp_path), developer, **rules)
        self.store = Store(tmp_path / "forgez.db", self.clock)
        self.store.add_project("pilot", "products/pilot", "main", None)
        self.router = Router(self.config, self.store)

    def add(self, profile: str, good: int, bad: int, cost: float, model: str = "") -> None:
        given = self.config.models[profile]
        for verdict in ["good"] * good + ["bad"] * bad:
            task = self.store.create_task("pilot", "t", "r", ["a"], 100, "rahul")
            self.store.approve(task["id"], 1, "rahul")
            choice = Choice("developer", model or given.model, profile, given.billing)
            leased = self.store.acquire(1, 60, lambda _, choice=choice: choice)
            assert leased
            self.store.record_usage(leased[1], {"input_tokens": 10}, cost, "")
            self.store.finish(leased[1], "success", "BLOCKED", reason="x")
            with self.store._tx() as db:
                db.execute("UPDATE attempts SET verdict=? WHERE id=?", (verdict, leased[1]["id"]))

    def next(self) -> tuple[str, str]:
        return self.router._pick("developer", [])


BY_RESULTS = {"fallback": ["spare", "local"], "choose": "results"}


def test_models_without_enough_results_take_turns(tmp_path: Path) -> None:
    history = History(tmp_path, BY_RESULTS, min_results=2)
    assert history.next() == ("coder", "on trial, with 0 of 2 results")
    history.add("coder", 1, 0, 1)
    assert history.next()[0] == "spare"
    history.add("spare", 1, 0, 1)
    assert history.next()[0] == "local"


def test_the_cheapest_model_that_does_the_work_well_wins(tmp_path: Path) -> None:
    history = History(tmp_path, BY_RESULTS, min_results=5)
    history.add("coder", 5, 0, 1.0)
    history.add("spare", 4, 1, 0.5)
    history.add("local", 3, 2, 0.0)  # free, but below min_good_rate
    # A bad run is paid for too: five runs at 0.50 gave four good results.
    assert history.next() == ("spare", "cheapest good results, $0.62 each")
    history.add("local", 7, 0, 0.0)
    assert history.next()[0] == "local"


def test_if_none_is_good_enough_the_best_one_wins(tmp_path: Path) -> None:
    history = History(tmp_path, BY_RESULTS, min_results=2)
    history.add("coder", 2, 2, 1.0)
    history.add("spare", 1, 3, 0.1)
    history.add("local", 0, 4, 0.0)
    assert history.next() == ("coder", "most good results, although too few are good")


def test_results_of_another_model_or_from_long_ago_do_not_count(tmp_path: Path) -> None:
    history = History(tmp_path, BY_RESULTS, min_results=1)
    history.add("coder", 3, 0, 1.0, model="anthropic/older")
    assert history.next()[1] == "on trial, with 0 of 1 results"
    history.add("coder", 3, 0, 1.0)
    assert history.next()[0] == "spare"
    history.clock.now += 91 * 86400
    assert history.next()[0] == "coder"


def test_only_models_paid_by_use_count_as_money_spent(tmp_path: Path) -> None:
    history = History(tmp_path, BY_RESULTS)
    history.add("coder", 1, 1, 1.0)
    history.add("local", 2, 0, 0.3)
    history.add("coder", 1, 0, 1.0, model="anthropic/older")
    role = next(r for r in history.router.table()["roles"] if r["role"] == "developer")
    found = {(m["profile"], m["model"]): m for m in role["models"]}
    coder, local = found["coder", "anthropic/developer"], found["local", "home/coder"]
    assert (coder["billed_usd"], coder["billed_per_good_usd"], coder["good_rate"]) == (2, 2, 0.5)
    assert (local["cost_usd"], local["billed_usd"], local["billed_per_good_usd"]) == (0.6, 0, 0)
    assert not found["coder", "anthropic/older"]["approved"]
    assert found["spare", "other/spare"]["runs"] == 0


def test_the_api_shows_the_table(factory: Factory) -> None:
    factory.runner.qa_steps = [NOT_MET]
    to_green(factory)
    found = client(factory).get("/models").json()
    assert [role["role"] for role in found["roles"]] == ["lead", "test_writer", "developer", "qa"]
    assert found["roles"][2]["next"] == "coder"
