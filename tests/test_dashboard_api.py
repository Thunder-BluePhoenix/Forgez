"""What the dashboard needs from the controller: sessions, access levels and evidence."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from controller.api import create_app
from controller.config import Config
from tests.conftest import CHECK, SETUP, Factory, to_green, to_review

TOKENS = {"rahul": "rahul-token", "worker": "worker-token", "guest": "guest-token"}


class Api:
    def __init__(self, factory: Factory, tokens: dict[str, str] = TOKENS) -> None:
        self.factory = factory
        config = Config.model_validate(
            factory.config.model_dump()
            | {
                "operators": {
                    "rahul": "A",
                    "worker": {"token_env": "B", "access": "work"},
                    "guest": {"token_env": "C", "access": "read"},
                }
            }
        )
        self.http = TestClient(create_app(config, factory.store, factory.engine, "s", tokens))

    def call(self, who: str, method: str, path: str, body: object = None):  # noqa: ANN201
        headers = {"Authorization": f"Bearer {TOKENS.get(who, who)}"}
        return self.http.request(method, path, headers=headers, json=body)

    def sign_in(self, who: str) -> str:
        return self.call(who, "POST", "/sessions").json()["token"]


@pytest.fixture
def api(factory: Factory) -> Api:
    return Api(factory)


def test_a_session_acts_as_its_person_until_sign_out(api: Api) -> None:
    session = api.sign_in("rahul")
    assert api.call(session, "GET", "/me").json() == {
        "name": "rahul",
        "access": "approve",
        "project": "pilot",
        "repo": "products/pilot",
        "releases": False,
    }
    other = api.sign_in("rahul")
    assert api.call(session, "DELETE", "/sessions/current").status_code == 204
    assert api.call(session, "GET", "/me").status_code == 401
    assert api.call(other, "GET", "/me").status_code == 200


def test_a_session_ends_by_itself(api: Api, factory: Factory) -> None:
    session = api.sign_in("rahul")
    factory.clock.now += 14 * 86400 - 1
    assert api.call(session, "GET", "/me").status_code == 200
    factory.clock.now += 1
    assert api.call(session, "GET", "/me").status_code == 401


def test_a_session_cannot_make_another_and_is_not_stored(api: Api, factory: Factory) -> None:
    session = api.sign_in("rahul")
    assert api.call(session, "POST", "/sessions").status_code == 401
    assert api.call("wrong", "POST", "/sessions").status_code == 401
    db = sqlite3.connect(factory.store.path)
    assert session not in str(db.execute("SELECT * FROM sessions").fetchall())
    db.close()


@pytest.mark.parametrize("tokens", [{"rahul": "a new token"}, {"guest": "guest-token"}])
def test_replacing_or_removing_a_token_ends_its_sessions(
    api: Api, factory: Factory, tokens: dict[str, str]
) -> None:
    session = api.sign_in("rahul")
    assert Api(factory, tokens).call(session, "GET", "/me").status_code == 401


@pytest.mark.parametrize(
    ("path", "body", "least"),
    [
        ("/tasks", {"title": "t", "requirement": "r", "acceptance": ["a"]}, "worker"),
        ("/tasks/1/pause", {}, "worker"),
        ("/tasks/1/resume", {}, "worker"),
        ("/tasks/1/cancel", {}, "worker"),
        ("/tasks/1/recheck", {}, "worker"),
        ("/tasks/1/request-review", {}, "worker"),
        ("/project/pause", {}, "worker"),
        ("/project/halt", {}, "worker"),
        ("/project/resume", {}, "rahul"),
        ("/tasks/1/approve", {"revision": 1}, "rahul"),
        ("/tasks/1/retry", {}, "rahul"),
    ],
)
def test_each_command_needs_its_access_level(
    api: Api, factory: Factory, path: str, body: dict, least: str
) -> None:
    factory.store.create_task("pilot", "t", "r", ["a"], 1.0, "rahul")
    people = ["guest", "worker", "rahul"]
    for who in people[: people.index(least)]:
        for sender in (who, api.sign_in(who)):
            refused = api.call(sender, "POST", path, body)
            assert refused.status_code == 403 and who in refused.json()["detail"]
    assert factory.task["state"] == "DRAFT" and not factory.store.project("pilot")["paused"]
    # It may still not fit the task's state, but it is no longer a question of access.
    assert api.call(least, "POST", path, body).status_code in (200, 201, 409)


def test_every_path_except_three_needs_a_sign_in(api: Api) -> None:
    open_paths = set()
    for route in api.http.app.routes:  # type: ignore[attr-defined]
        for method in route.methods - {"HEAD"}:
            path = route.path.replace("{task_id}", "1").replace("{number}", "1")
            answer = api.http.request(method, path, json={})
            if answer.status_code != 401:
                open_paths.add(path)
    assert open_paths == {"/healthz"}  # the webhook answers 401 to a missing signature


def test_the_version_changes_with_the_task(api: Api, factory: Factory) -> None:
    def version() -> str:
        return api.call("guest", "GET", "/version").json()["version"]

    first = version()
    assert version() == first
    factory.store.create_task("pilot", "t", "r", ["a"], 1.0, "rahul")
    second = version()
    api.call("rahul", "POST", "/project/pause")
    assert len({first, second, version()}) == 3


def test_pull_request_evidence_is_for_the_tasks_own_commit(api: Api, factory: Factory) -> None:
    to_review(factory)
    sha = factory.task["head_sha"]
    factory.gitea.report(sha, "cancelled", "Lint")
    factory.gitea.review("rahul", "looks right", "APPROVED")
    found = api.call("guest", "GET", "/tasks/1/pull").json()
    assert found["state"] == "open" and found["head_sha"] == sha
    checks = {check["context"]: check for check in found["checks"]}
    assert (checks[CHECK]["state"], checks[CHECK]["role"]) == ("success", "required")
    assert (checks[SETUP]["state"], checks[SETUP]["role"]) == ("success", "setup")
    assert (checks["Lint"]["state"], checks["Lint"]["role"]) == ("cancelled", "other")
    assert checks[CHECK]["url"].startswith("http://gitea.test/products/pilot/actions/runs/7/")
    assert {file["path"] for file in found["files"]} == {"app.py", "tests/test_name.py"}
    assert found["reviews"][0]["state"] == "APPROVED"


def test_a_check_cannot_link_to_a_script(factory: Factory) -> None:
    status = {"context": "x", "status": "success", "target_url": "javascript:alert(1)"}
    assert factory.engine.gitea._check(status)["url"] == "http://gitea.test/"


def test_no_evidence_before_there_is_a_pull_request(api: Api, factory: Factory) -> None:
    factory.store.create_task("pilot", "t", "r", ["a"], 1.0, "rahul")
    assert api.call("guest", "GET", "/tasks/1/pull").status_code == 404


def test_a_task_is_still_readable_while_gitea_is_away(api: Api, factory: Factory) -> None:
    to_green(factory)
    factory.gitea.down = True
    answer = api.call("guest", "GET", "/tasks/1/pull")
    assert answer.status_code == 502 and "Gitea did not answer" in answer.json()["detail"]
    assert api.call("guest", "GET", "/tasks/1").status_code == 200


def test_activity_shows_the_latest_tool_calls(api: Api, factory: Factory) -> None:
    to_green(factory)
    path = "/tasks/1/attempts/2/activity"
    assert api.call("guest", "GET", path).json() == {"calls": None}
    start = {"type": "tool_execution_start", "toolName": "read", "args": {"path": "app.py"}}
    events = [start | {"toolCallId": "a"}, start | {"toolCallId": "b", "toolName": "bash"}]
    events[1]["args"] = {"command": "pytest"}
    events.append({"type": "tool_execution_end", "toolCallId": "a", "isError": True})
    run = factory.config.data_dir / "runs" / "FZ-001-2"
    run.mkdir(parents=True, exist_ok=True)
    lines = ['{"cut": ', *map(json.dumps, events), '{"type": "tool_exec']
    (run / "events.jsonl").write_text("\n".join(lines))
    assert api.call("guest", "GET", path).json()["calls"] == [
        {"tool": "read", "about": "app.py", "state": "failed"},
        {"tool": "bash", "about": "pytest", "state": "running"},
    ]
    assert api.call("guest", "GET", "/tasks/1/attempts/9/activity").status_code == 404


def test_the_list_says_where_a_task_stopped(api: Api, factory: Factory) -> None:
    to_green(factory)
    assert api.call("guest", "GET", "/tasks").json()[0]["stopped_in"] is None
    assert factory.ci("cancelled")["state"] == "BLOCKED"
    assert api.call("guest", "GET", "/tasks").json()[0]["stopped_in"] == "CI_PENDING"
