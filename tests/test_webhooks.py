"""Webhook intake, using bodies recorded from Gitea 28.5.0."""

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from controller.api import create_app
from tests.conftest import Factory, to_green

FIXTURES = Path(__file__).parent / "fixtures"
SECRET = "webhook-secret"


class Hook:
    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        app = create_app(
            factory.config, factory.store, factory.engine, SECRET, {"rahul": "rahul-token"}
        )
        self.http = TestClient(app)

    def send(self, body: bytes, delivery: str, event: str = "workflow_run", **headers: str):  # noqa: ANN201
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return self.http.post(
            "/webhooks/gitea",
            content=body,
            headers={
                "X-Gitea-Signature": signature,
                "X-Gitea-Delivery": delivery,
                "X-Gitea-Event-Type": event,
                **headers,
            },
        )


@pytest.fixture
def hook(factory: Factory) -> Hook:
    return Hook(factory)


def ci_body(sha: str, run_id: int = 7, attempt: int = 1, result: str = "failure") -> bytes:
    body = json.loads((FIXTURES / "workflow_run_completed.json").read_text())
    body["repository"]["full_name"] = "products/pilot"
    body["workflow_run"] |= {
        "id": run_id,
        "run_attempt": attempt,
        "head_sha": sha,
        "conclusion": result,
    }
    return json.dumps(body).encode()


def test_recorded_signature_scheme(hook: Hook) -> None:
    # Signature Gitea itself sent with the recorded body, for the secret "s3".
    from adapters.gitea import signature_ok

    body = (FIXTURES / "review_rejected.json").read_bytes()
    sent = "f9dae96a8d39d379eb1d5d7e8c7792e7eec434b11bfa91173c0c48038da82462"
    assert signature_ok("s3", body, sent)
    assert not signature_ok("s3", body + b" ", sent)


def test_replay_with_a_new_delivery_id_causes_one_repair(factory: Factory, hook: Hook) -> None:
    to_green(factory)
    sha = factory.task["head_sha"]
    factory.gitea.report(sha, "failure")
    factory.runner.steps = [lambda d: (d / "app.py").write_text("fixed = 1\n") and None]
    assert hook.send(ci_body(sha), "one").json() == {"status": "stored"}
    assert hook.send(ci_body(sha), "one").json() == {"status": "duplicate"}
    assert hook.send(ci_body(sha), "two").json() == {"status": "duplicate"}
    factory.tick(0)
    assert hook.send(ci_body(sha), "three").json() == {"status": "duplicate"}
    factory.tick(0)
    assert factory.task["repair_attempts"] == 1
    assert factory.states().count("FIX_REQUIRED") == 1


def test_two_failed_runs_for_one_commit_cause_one_repair(factory: Factory, hook: Hook) -> None:
    to_green(factory)
    sha = factory.task["head_sha"]
    factory.gitea.report(sha, "failure")
    factory.runner.steps = [lambda d: (d / "app.py").write_text("fixed = 1\n") and None]
    for run_id in (7, 8):
        hook.send(ci_body(sha, run_id), f"run-{run_id}")
        factory.tick(0)
    assert factory.task["repair_attempts"] == 1


def test_event_wakes_the_task_before_the_next_poll(factory: Factory, hook: Hook) -> None:
    to_green(factory)
    sha = factory.task["head_sha"]
    factory.tick(0)
    factory.gitea.report(sha, "success")
    assert factory.tick(0)["state"] == "CI_PENDING"
    hook.send(ci_body(sha, result="success"), "one")
    factory.tick(0)
    assert factory.task["qa_sha"] == sha


def test_success_for_an_old_commit_is_stale(factory: Factory, hook: Hook) -> None:
    to_green(factory)
    old = factory.store.attempts(1)[1]["head_sha"]
    factory.gitea.report(old, "success")
    hook.send(ci_body(old, result="success"), "old")
    assert factory.tick()["state"] == "CI_PENDING"
    assert factory.store._all("SELECT result FROM events") == [{"result": "stale"}]


def test_success_event_alone_proves_nothing(factory: Factory, hook: Hook) -> None:
    to_green(factory)
    hook.send(ci_body(factory.task["head_sha"], result="success"), "lie")
    assert factory.tick()["state"] == "CI_PENDING"


def test_unfinished_runs_and_other_events_are_ignored(hook: Hook) -> None:
    body = json.loads(ci_body("a"))
    body["action"] = "in_progress"
    assert hook.send(json.dumps(body).encode(), "1").json() == {"status": "ignored"}
    assert hook.send(ci_body("a"), "2", event="push").json() == {"status": "ignored"}


def test_bad_webhooks_are_refused(hook: Hook) -> None:
    good = ci_body("a")
    assert hook.send(good, "1", **{"X-Gitea-Signature": "0" * 64}).status_code == 401
    assert hook.send(good, "").status_code == 400
    assert hook.send(b"[]", "1").status_code == 400
    assert hook.send(b"x" * 1_000_001, "1").status_code == 413
    foreign = good.replace(b"products/pilot", b"products/other")
    assert hook.send(foreign, "1").status_code == 403


def test_operator_api(factory: Factory, hook: Hook) -> None:
    http = hook.http
    new = {"title": "Normalize", "requirement": "Trim", "acceptance": ["Blank is rejected"]}
    assert http.post("/tasks", json=new).status_code == 401
    assert http.get("/tasks", headers={"Authorization": "Bearer nope"}).status_code == 401
    http.headers["Authorization"] = "Bearer rahul-token"
    task = http.post("/tasks", json=new).json()
    assert (task["key"], task["state"], task["created_by"]) == ("FZ-001", "DRAFT", "rahul")
    assert http.post("/tasks/1/approve", json={"revision": 99}).status_code == 409
    assert http.post("/tasks/1/approve", json={"revision": 1}).json()["state"] == "QUEUED"
    assert http.post("/tasks/1/recheck").status_code == 409
    assert http.post("/tasks/1/retry", json={}).status_code == 409
    assert http.post("/tasks/1/pause").json()["paused"] == 1
    assert http.post("/tasks/1/cancel").json()["state"] == "CANCELLED"
    assert http.get("/tasks/2").status_code == 404
    assert http.get("/tasks/1").json()["audit"][-1]["actor"] == "rahul"
