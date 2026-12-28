"""Releases: from a merge, through CI on the merged commit and staging, to a person's decision."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from controller.api import create_app
from controller.config import Config, Release
from tests.conftest import SETUP, Factory, git, to_review

MERGED = "Bench / test (push)"
MERGED_SETUP = "Bench / setup (push)"
TOKENS = {"rahul": "rahul-token", "worker": "worker-token", "guest": "guest-token"}
STAGING = "staging-token"


class World:
    """The factory with releases on, and a stand-in for the staging service."""

    def __init__(self, tmp_path: Path) -> None:
        self.factory = Factory(tmp_path)
        release = Release(
            checks=[MERGED], infra_checks=[MERGED_SETUP], staging_url="https://staging.test"
        )
        people = {
            "rahul": "A",
            "worker": {"token_env": "B", "access": "work"},
            "guest": {"token_env": "C", "access": "read"},
        }
        self.factory.config = Config.model_validate(
            self.factory.config.model_dump() | {"release": release, "operators": people}
        )
        self.restart()

    def restart(self) -> None:
        self.factory.restart()
        engine = self.factory.engine
        self.http = TestClient(
            create_app(self.factory.config, engine.store, engine, "s", TOKENS, STAGING)
        )

    def tick(self, seconds: float = 31) -> None:
        self.factory.clock.now += seconds
        self.factory.engine.tick()

    def merge(self, title: str = "FZ-001: Normalize names", by: str | None = "rahul") -> str:
        """Put a commit on main, as the merge of a pull request unless ``by`` is None."""
        sha = self.factory.gitea.merge(title, by)
        self.tick()
        return sha

    def ci(self, sha: str, result: str = "success", setup: str = "success") -> None:
        self.factory.gitea.report(sha, setup, MERGED_SETUP)
        self.factory.gitea.report(sha, result, MERGED)
        self.tick()

    def call(self, who: str, method: str, path: str, body: object = None) -> Any:
        headers = {"Authorization": f"Bearer {TOKENS.get(who, who)}"}
        return self.http.request(method, path, headers=headers, json=body)

    def staging(self, path: str, body: object = None) -> Any:
        return self.call(STAGING, "POST", f"/staging/{path}", body)

    def claim(self) -> dict[str, Any] | None:
        return self.staging("claim").json()["release"]

    def finish(self, claimed: dict[str, Any], ok: bool = True, **more: Any) -> Any:
        body = {"lease": claimed["lease"], "ok": ok, "reason": "because", **more}
        return self.staging(f"{claimed['id']}/finish", body)

    def states(self) -> list[str]:
        """Oldest first."""
        return [r["state"] for r in reversed(self.factory.engine.releases.store.all())]

    def newest(self) -> dict[str, Any]:
        return self.call("guest", "GET", "/releases").json()[0]

    def to_approval(self) -> dict[str, Any]:
        self.ci(self.merge())
        claimed = self.claim()
        assert claimed
        assert self.finish(claimed).status_code == 204
        return self.newest()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_from_merge_to_approval(world: World) -> None:
    first = world.merge("FZ-001: Normalize names")
    release = world.newest()
    assert (release["state"], release["sha"], release["merged_by"]) == ("CHECKING", first, "rahul")
    assert release["tasks"] == ["FZ-001"]
    assert world.claim() is None  # CI has not judged the merged commit

    world.ci(first)
    assert world.states() == ["READY"]
    claimed = world.claim()
    assert claimed and claimed["sha"] == first
    assert world.claim() is None  # one deployment at a time
    lease = {"lease": claimed["lease"]}
    assert world.staging("1/step", {**lease, "step": "migrating the site"}).status_code == 204
    assert world.newest()["step"] == "migrating the site"
    done = world.finish(
        claimed,
        artifact_sha256="a" * 64,
        backup="/b/x.sql.gz",
        checks=[{"name": "Opens /login", "ok": True, "detail": "HTTP 200"}],
        patches=["forge_pilot.patches.clean"],
    )
    assert done.status_code == 204

    release = world.call("guest", "GET", "/releases/1").json()
    assert release["state"] == "APPROVAL_PENDING"
    assert release["staging_url"] == "https://staging.test"
    assert release["checks"][0]["name"] == "Opens /login"
    assert not any(name.startswith("lease") for name in release)
    assert claimed["lease"] not in json.dumps(release)

    assert world.call("rahul", "POST", "/releases/1/approve", {"sha": "0" * 40}).status_code == 409
    approved = world.call("rahul", "POST", "/releases/1/approve", {"sha": first}).json()
    assert (approved["state"], approved["decided_by"]) == ("APPROVED", "rahul")
    events = world.call("guest", "GET", "/releases/1").json()["events"]
    assert [e["to_state"] for e in events] == [
        "CHECKING",
        "READY",
        "DEPLOYING",
        "APPROVAL_PENDING",
        "APPROVED",
    ]
    assert events[-1]["actor"] == "rahul"

    # The next release lists only what came after the approved one.
    world.merge("FZ-002: Export names")
    assert world.newest()["tasks"] == ["FZ-002"]
    assert world.newest()["since_sha"] == first


def test_a_task_that_a_person_merged_becomes_a_release(world: World) -> None:
    factory = world.factory
    to_review(factory)
    sha = factory.gitea.merge_task(1)
    assert factory.tick()["state"] == "MERGED"
    assert (world.newest()["sha"], world.newest()["tasks"]) == (sha, ["FZ-001"])


@pytest.mark.parametrize("by", [None, "bot", "stranger"])
def test_only_a_reviewers_merge_is_released(world: World, by: str | None) -> None:
    world.merge(by=by)
    assert world.states() == []
    world.to_approval()
    world.merge("FZ-002: y", by=by)
    assert world.states() == ["APPROVAL_PENDING"]
    world.tick(400)
    assert "does not go to staging" in world.factory.engine.releases.problems()["release"]
    # A real merge on top explains the branch again.
    world.merge()
    assert "release" not in world.factory.engine.releases.problems()


@pytest.mark.parametrize(
    ("result", "setup", "says"),
    [
        ("failure", "success", "does not pass CI"),
        ("cancelled", "success", "no verdict"),
        ("success", "failure", "no verdict"),
    ],
)
def test_a_merged_commit_that_ci_rejects_never_reaches_staging(
    world: World, result: str, setup: str, says: str
) -> None:
    sha = world.merge()
    world.ci(sha, result, setup)
    assert world.states() == ["FAILED"] and says in world.newest()["reason"]
    assert world.claim() is None
    assert world.call("worker", "POST", "/releases/1/retry").status_code == 200
    world.ci(sha)
    assert world.claim()


def test_silent_ci_times_out(world: World) -> None:
    world.merge()
    world.tick(3601)
    assert world.states() == ["FAILED"]


def test_the_checks_of_the_pull_request_do_not_count(world: World) -> None:
    sha = world.merge()
    world.factory.gitea.report(sha, "success", "Bench / test (pull_request)")
    world.factory.gitea.report(sha, "success", SETUP)
    world.tick()
    assert world.states() == ["CHECKING"]


def test_a_newer_merge_takes_over(world: World) -> None:
    waiting = world.to_approval()
    second = world.merge("second")
    third = world.merge("third")
    # What a person looks at on staging stays there until something replaces it.
    assert world.states() == ["APPROVAL_PENDING", "SUPERSEDED", "CHECKING"]
    world.ci(second)
    world.ci(third)
    claimed = world.claim()
    assert claimed and claimed["sha"] == third
    assert world.states() == ["SUPERSEDED", "SUPERSEDED", "DEPLOYING"]
    late = world.call("rahul", "POST", "/releases/1/approve", {"sha": waiting["sha"]})
    assert late.status_code == 409 and "SUPERSEDED" in late.json()["detail"]
    assert world.call("rahul", "POST", "/releases/1/retry").status_code == 409


def test_a_merge_during_a_deployment_waits_for_its_end(world: World) -> None:
    world.ci(world.merge())
    claimed = world.claim()
    assert claimed
    world.ci(world.merge("second"))
    assert world.states() == ["DEPLOYING", "READY"] and world.claim() is None
    world.finish(claimed, ok=False)
    assert world.call("rahul", "POST", "/releases/1/retry").status_code == 409
    assert world.claim()
    assert world.states() == ["SUPERSEDED", "DEPLOYING"]


def test_a_silent_deployment_fails_and_its_late_report_is_refused(world: World) -> None:
    world.ci(world.merge())
    claimed = world.claim()
    assert claimed
    world.staging("1/step", {"lease": claimed["lease"], "step": "migrating the site"})
    world.tick(599)
    assert world.states() == ["DEPLOYING"]
    world.tick(2)
    assert world.states() == ["FAILED"] and "migrating the site" in world.newest()["reason"]
    assert world.finish(claimed).status_code == 409
    world.call("worker", "POST", "/releases/1/retry")
    world.tick()
    again = world.claim()
    assert again and again["lease"] != claimed["lease"]
    assert world.finish(claimed).status_code == 409  # the old lease does not open the new try
    assert world.finish(again).status_code == 204


def test_reject_needs_a_reason_and_can_be_tried_again(world: World) -> None:
    release = world.to_approval()
    assert world.call("rahul", "POST", "/releases/1/reject", {"note": ""}).status_code == 422
    world.call("rahul", "POST", "/releases/1/reject", {"note": "the list is empty"})
    assert (world.newest()["state"], world.newest()["reason"]) == ("REJECTED", "the list is empty")
    late = world.call("rahul", "POST", "/releases/1/approve", {"sha": release["sha"]})
    assert late.status_code == 409
    assert world.call("worker", "POST", "/releases/1/retry").json()["state"] == "CHECKING"


def test_each_identity_can_do_only_its_own_part(world: World) -> None:
    release = world.to_approval()
    approve = ("POST", "/releases/1/approve", {"sha": release["sha"]})
    for who, status in (("guest", 403), ("worker", 403), (STAGING, 401), ("", 401)):
        assert world.call(who, *approve).status_code == status
        assert world.call(who, "POST", "/releases/1/reject", {"note": "x"}).status_code == status
    for path in ("/releases", "/tasks", "/project", "/audit"):
        assert world.call(STAGING, "GET", path).status_code == 401
    for who in TOKENS:
        assert world.call(who, "POST", "/staging/claim").status_code == 401
        assert world.call(who, "GET", "/staging").status_code == 401
    assert world.call("guest", "POST", "/releases/1/retry").status_code == 403
    assert world.call(STAGING, "GET", "/staging").json() == {"project": "pilot"}


def test_without_a_staging_token_nobody_is_the_staging_service(world: World) -> None:
    engine = world.factory.engine
    http = TestClient(create_app(world.factory.config, engine.store, engine, "s", TOKENS))
    for header in ({}, {"Authorization": "Bearer "}, {"Authorization": ""}):
        assert http.post("/staging/claim", headers=header).status_code == 401


def test_pause_and_emergency_stop_hold_back_staging(world: World) -> None:
    world.ci(world.merge())
    world.call("rahul", "POST", "/project/halt")
    assert world.claim() is None
    world.call("rahul", "POST", "/project/resume")
    assert world.claim()


def test_releases_survive_a_restart(world: World) -> None:
    sha = world.merge()
    world.restart()
    world.ci(sha)
    assert world.states() == ["READY"]


def test_an_absent_staging_service_raises_an_alert(world: World) -> None:
    world.tick(200)
    assert "staging" not in world.factory.engine.monitor.problems()
    world.tick(200)
    assert "staging" in world.factory.engine.monitor.problems()
    world.claim()
    assert "staging" not in world.factory.engine.monitor.problems()


def test_readers_notice_a_change(world: World) -> None:
    before = world.call("guest", "GET", "/version").json()
    world.merge()
    assert world.call("guest", "GET", "/version").json() != before
    feed = world.call("guest", "GET", "/release-events?after=0").json()
    assert [e["to_state"] for e in feed["entries"]] == ["CHECKING"]


def test_without_the_section_nothing_is_followed(factory: Factory) -> None:
    factory.gitea.merge("FZ-001: x", "rahul")
    factory.engine.tick()
    assert factory.engine.releases.store.all() == []
    assert factory.engine.releases.problems() == {}


def test_git_history_is_read_from_the_mirror(world: World) -> None:
    sha = world.merge("Merge pull request 'FZ-012: Sort' (#4) from forgez/fz-012 into main")
    release = world.newest()
    assert release["tasks"] == ["FZ-012"]
    assert release["commits"][0]["sha"] == sha
    assert release["commits"][-1]["subject"] == "seed"
    assert git(world.factory.remote, "rev-parse", "main") == sha
