"""The Frappe app in apps/software_factory against the real API, without a Frappe site.

The app's own tests, which need a site, are in apps/software_factory/software_factory/tests.
"""

import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from controller.api import create_app
from controller.config import Config
from software_factory import mirror
from software_factory.client import Controller, ControllerError, check_url
from tests.demo import ACCESS, TOKENS, Demo

APP = Path(__file__).parents[1] / "apps/software_factory/software_factory"
DOCTYPES = APP / "software_factory/doctype"


@pytest.fixture(scope="module")
def url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    demo = Demo(tmp_path_factory.mktemp("demo"))
    demo.build()
    factory = demo.factory
    factory.store.clock = time.time
    operators = {name: {"token_env": "X", "access": access} for name, access in ACCESS.items()}
    config = Config.model_validate(factory.config.model_dump() | {"operators": operators})
    app = create_app(config, factory.store, factory.engine, "s", TOKENS)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    thread.start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    server.should_exit = True
    thread.join()


@pytest.fixture(scope="module")
def reader(url: str) -> Controller:
    return Controller(url, TOKENS["guest"])


def fields(doctype: str) -> dict[str, dict[str, Any]]:
    folder = DOCTYPES / doctype
    found = json.loads((folder / f"{doctype}.json").read_text())["fields"]
    return {f["fieldname"]: f for f in found}


def test_every_copied_value_has_a_field(reader: Controller) -> None:
    tasks = reader.get("/tasks")
    assert len(tasks) == 7
    rows: list[tuple[str, dict[str, Any]]] = []
    for listed in tasks:
        task = listed | reader.get(f"/tasks/{listed['id']}")
        rows.append(("factory_work_order", mirror.work_order(task)))
        rows += [("factory_agent_run", mirror.agent_run(a)) for a in task["attempts"]]
        rows += [("factory_approval", mirror.approval(a)) for a in task["approvals"]]
        if task["pr_number"]:
            checks = reader.get(f"/tasks/{task['id']}/pull")["checks"]
            rows += [("factory_ci_result", mirror.ci_result(c, task["head_sha"])) for c in checks]
    rows += [("factory_audit_event", mirror.audit_event(e)) for e in reader.audit_after(0)]
    for role in map(mirror.model_policy, reader.get("/models")["roles"]):
        rows.append(("factory_model_policy", role))
        rows += [("factory_model_choice", model) for model in role["models"]]
    assert {doctype for doctype, _ in rows} == {
        "factory_work_order",
        "factory_agent_run",
        "factory_approval",
        "factory_ci_result",
        "factory_audit_event",
        "factory_model_policy",
        "factory_model_choice",
    }
    for doctype, row in rows:
        assert set(row) <= set(fields(doctype)), doctype


def test_states_and_limits_are_the_controllers() -> None:
    from controller.states import TERMINAL, State

    assert fields("factory_work_order")["state"]["options"].split("\n") == list(State)
    assert set(mirror.FINISHED) == TERMINAL
    assert {*mirror.WAITS_FOR_PERSON, *mirror.IN_CI} <= set(State)


def test_the_audit_trail_arrives_whole(reader: Controller) -> None:
    ids = [entry["id"] for entry in reader.audit_after(0)]
    assert ids == list(range(1, reader.get("/audit")["last_id"] + 1))
    assert [entry["id"] for entry in reader.audit_after(ids[-2])] == ids[-1:]


def test_qa_findings_count_only_for_the_commit_they_are_about(reader: Controller) -> None:
    task = next(t for t in reader.get("/tasks") if t["state"] == "REVIEW_PENDING")
    assert [f["result"] for f in mirror.findings(task)] == ["Met", "Met"]
    assert mirror.findings(task | {"head_sha": "f" * 40}) == []


def test_a_person_acts_with_their_own_access(url: str) -> None:
    made = Controller(url, TOKENS["asha"]).post("/sessions")
    asha = Controller(url, made["token"])
    draft = {"title": "T", "requirement": "R", "acceptance": ["A"], "reference": "FREQ-00001/1"}
    task = asha.post("/tasks", draft)
    assert (task["created_by"], task["reference"]) == ("asha", "FREQ-00001/1")
    # The answer can get lost, so the site may ask again.
    assert asha.post("/tasks", draft)["id"] == task["id"]
    with pytest.raises(ControllerError, match="with other text") as conflict:
        asha.post("/tasks", draft | {"acceptance": ["B"]})
    assert conflict.value.status == 409
    with pytest.raises(ControllerError, match="needs approve access") as refused:
        asha.post(f"/tasks/{task['id']}/approve", {"revision": task["revision"]})
    assert refused.value.status == 403
    with pytest.raises(ControllerError, match="title: ") as invalid:
        asha.post("/tasks", draft | {"title": ""})
    assert invalid.value.status == 422
    asha.delete("/sessions/current")
    with pytest.raises(ControllerError) as ended:
        asha.get("/me")
    assert ended.value.status == 401


def test_tasks_without_a_reference_stay_separate(url: str) -> None:
    rahul = Controller(url, TOKENS["rahul"])
    draft = {"title": "T", "requirement": "R", "acceptance": ["A"]}
    assert rahul.post("/tasks", draft)["id"] != rahul.post("/tasks", draft)["id"]


def test_no_answer_is_an_error_with_the_address() -> None:
    with pytest.raises(ControllerError, match=r"no answer from http://127\.0\.0\.1:1") as error:
        Controller("http://127.0.0.1:1", "t").get("/me")
    assert error.value.status is None


@pytest.mark.parametrize(
    "bad", ["", "ftp://x", "https://", "https://a:b@x", "https://x?a=1", "javascript:alert(1)"]
)
def test_bad_addresses(bad: str) -> None:
    with pytest.raises(ValueError, match="the address must"):
        check_url(bad)
    assert check_url(" https://forgez.example.com/ ") == "https://forgez.example.com"


def order(task_id: int, state: str, *criteria: str) -> dict[str, Any]:
    return {"task_id": task_id, "state": state, "acceptance": json.dumps(criteria)}


@pytest.mark.parametrize(
    ("orders", "status"),
    [
        ([], "Open"),
        ([order(1, "CANCELLED", "a", "b")], "Open"),
        ([order(1, "DRAFT", "a", "b")], "Needs a person"),
        ([order(1, "RUNNING", "a"), order(2, "ESCALATED", "b")], "Needs a person"),
        ([order(1, "MERGED", "a"), order(2, "QUEUED", "b")], "In progress"),
        ([order(1, "MERGED", "a")], "Partly done"),
        ([order(1, "MERGED", "a", "b as it was before")], "Partly done"),
        ([order(1, "MERGED", "a"), order(2, "MERGED", "b")], "Done"),
    ],
)
def test_requirement_status(orders: list[dict[str, Any]], status: str) -> None:
    assert mirror.requirement_status(["a", "b"], orders, dropped=False) == status
    assert mirror.requirement_status(["a", "b"], orders, dropped=True) == "Dropped"


def test_a_merged_work_order_covers_before_a_later_one() -> None:
    merged, later = order(1, "MERGED", "a"), order(2, "DRAFT", "a")
    assert mirror.coverage(["a", "b"], [merged, later]) == [merged, None]


def test_links_are_web_addresses_only() -> None:
    assert mirror.web_url("javascript:alert(1)") == mirror.web_url(None) == ""
    assert mirror.requirement_of("FREQ-00012/3") == "FREQ-00012"
    assert mirror.requirement_of("discord") == mirror.requirement_of("a/b") == ""
