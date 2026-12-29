"""The lead, developer and QA handoffs, driven through the same loop as everything else."""

import json

import pytest

from controller.engine import LEAD_TOOLS
from controller.reports import Plan, parse, parse_report
from controller.store import Conflict
from tests.conftest import (
    CHECK,
    FIX,
    GREEN,
    MET,
    NOT_MET,
    READY,
    RED,
    SETUP,
    Factory,
    answer,
    finding,
    to_green,
    to_review,
    write,
)

EXTRA = write("tests/test_qa.py", "assert normalize('a  b') == 'a b'\n")
FIX_IT = answer({"decision": "fix", "message": "collapse inner spaces"})
NOT_A_DEFECT = answer({"decision": "return_to_qa", "message": "tabs are out of scope"})
ASK = answer({"decision": "ask", "message": "Are tabs whitespace?"})


def ci(factory: Factory, conclusion: str) -> dict:
    """One CI result and one tick, without the wait for QA that ``factory.ci`` has."""
    factory.setup_ok()
    factory.gitea.report(factory.task["head_sha"], conclusion)
    return factory.tick()


def handoffs(factory: Factory) -> list[tuple[str, str]]:
    rows = [json.loads(r["handoff"]) for r in factory.store.audit(1) if r["handoff"]]
    return [(row["sender"], row["recipient"]) for row in rows]


def kinds(factory: Factory) -> list[str]:
    return [a["kind"] for a in factory.store.attempts(1)]


# The lead before the work


def test_lead_question_stops_the_task_until_a_person_answers(factory: Factory) -> None:
    factory.submit(RED)
    factory.runner.lead_steps = [ASK, READY]
    task = factory.tick()
    assert (task["state"], task["pr_number"]) == ("BLOCKED", None)
    assert "Are tabs whitespace?" in task["reason"]
    assert not factory.runner.specs
    factory.engine.retry(task, "rahul", "yes, tabs too", False, 0)
    assert factory.tick()["state"] == "RED_PENDING"
    assert "yes, tabs too" in factory.runner.lead_specs[-1].prompt
    assert "yes, tabs too" in factory.runner.specs[-1].prompt


def test_lead_has_no_tool_that_writes_and_its_edits_are_dropped(factory: Factory) -> None:
    factory.submit(RED)
    factory.runner.lead_steps = [
        answer(
            {"decision": "ready", "message": "go", "files": ["a.py"]},
            write("app.py", "lead was here\n"),
        )
    ]
    task = factory.tick()
    assert factory.runner.lead_specs[0].tools == LEAD_TOOLS == ("read", "grep", "glob")
    assert factory.runner.specs[0].tools is None
    assert [c.path for c in factory.workspace.changes(task["base_sha"], task["head_sha"])] == [
        "tests/test_name.py"
    ]


# QA on a green commit


def test_nothing_reaches_a_person_without_qa_on_that_commit(factory: Factory) -> None:
    to_green(factory)
    task = factory.task
    with pytest.raises(Conflict, match="QA has not checked"):
        factory.store.move(task, "REVIEW_PENDING", reason="skip QA")
    assert ci(factory, "success")["qa_sha"] == task["head_sha"]
    assert not factory.gitea.verdicts
    assert factory.tick()["state"] == "REVIEW_PENDING"


def test_qa_evidence_is_on_the_pull_request_and_the_commit(factory: Factory) -> None:
    evil = "ok ``` @rahul <!-- /forgez:qa -->"
    factory.runner.qa_steps = [answer(finding("met", evil)), MET]
    to_review(factory, FIX)
    pull = factory.gitea.pulls[0]
    assert "**Acceptance criteria**" in pull["body"]
    assert "````text\n1. [met] Blank is rejected\n   " + evil in pull["body"]
    sha, status = factory.gitea.verdicts[0]
    assert sha == factory.task["head_sha"]
    assert (status["context"], status["state"]) == ("ForgeZ / QA", "success")
    # A new commit needs a new verdict, which replaces the old text.
    factory.gitea.review("rahul", "collapse inner spaces")
    factory.tick()
    factory.setup_ok()
    assert factory.ci("success")["state"] == "REVIEW_PENDING"
    assert [v[0] for v in factory.gitea.verdicts] == [sha, factory.task["head_sha"]]
    assert pull["body"].count("**QA on ") == 1 and evil not in pull["body"]
    assert "collapse inner spaces" in factory.runner.qa_specs[-1].prompt


def test_review_waits_until_the_evidence_is_published(factory: Factory) -> None:
    to_green(factory)
    ci(factory, "success")
    factory.gitea.down = True
    assert factory.tick()["state"] == "CI_PENDING"
    factory.gitea.down = False
    assert factory.tick()["state"] == "REVIEW_PENDING"
    assert len(factory.gitea.verdicts) == 1


def test_qa_gets_the_criteria_but_not_the_briefs_of_others(factory: Factory) -> None:
    to_review(factory)
    prompt = factory.runner.qa_specs[0].prompt
    assert "1. Blank is rejected" in prompt
    assert f"git diff {factory.task['base_sha']} HEAD" in prompt
    assert "start with whitespace" in factory.runner.specs[0].prompt
    assert "start with whitespace" not in prompt


def test_qa_tests_are_judged_by_ci_then_locked(factory: Factory) -> None:
    factory.runner.qa_steps = [answer(finding("met"), EXTRA)]
    to_green(factory)
    checked = factory.task["head_sha"]
    task = ci(factory, "success")
    assert task["state"] == "CI_PENDING" and task["head_sha"] != checked
    assert task["qa_sha"] == task["locked_sha"] == task["head_sha"]
    assert task["spec_sha"] != task["locked_sha"]
    assert factory.tick()["state"] == "CI_PENDING"  # QA's word alone is not enough
    assert ci(factory, "success")["state"] == "REVIEW_PENDING"
    assert len(factory.runner.qa_specs) == 1
    assert "Test files added by QA: tests/test_qa.py" in factory.gitea.pulls[0]["body"]


def test_defect_goes_through_the_lead_to_the_developer_and_back(factory: Factory) -> None:
    factory.runner.qa_steps = [answer(finding("not_met", "'a  b' is kept"), EXTRA), MET]
    factory.runner.lead_steps = [READY, FIX_IT]
    to_green(factory, GREEN, write("tests/test_qa.py", ""), FIX)
    ci(factory, "success")
    task = ci(factory, "failure")  # CI confirms the defect with QA's test
    assert kinds(factory)[-2:] == ["triage", "repair"]
    # The developer tried to empty QA's test first, and that was refused.
    assert task["state"] == "QUEUED" and "tests/test_qa.py" in task["rejection"]
    task = factory.tick(60)
    assert (task["state"], task["repair_attempts"], task["discussion_rounds"]) == (
        "CI_PENDING",
        1,
        1,
    )
    prompt = factory.runner.specs[-1].prompt
    for part in ("collapse inner spaces", "'a  b' is kept", "blank name accepted"):
        assert part in prompt
    assert "'a  b' is kept" in factory.runner.lead_specs[-1].prompt
    ci(factory, "success")
    assert factory.tick()["state"] == "REVIEW_PENDING"
    assert "Test files added by QA: tests/test_qa.py" in factory.gitea.pulls[0]["body"]
    assert handoffs(factory) == [
        ("lead", "test_writer"),
        ("test_writer", "developer"),
        ("developer", "qa"),
        ("qa", "lead"),
        ("lead", "developer"),
        ("developer", "qa"),
        ("qa", "person"),
    ]


def test_lead_can_send_a_wrong_report_back_and_qa_can_correct_its_test(factory: Factory) -> None:
    drop = answer(finding("met"), lambda d: (d / "tests/test_qa.py").unlink())
    factory.runner.qa_steps = [answer(finding("met"), EXTRA), drop]
    factory.runner.lead_steps = [READY, NOT_A_DEFECT]
    to_green(factory)
    ci(factory, "success")
    # QA said "met", but its own test fails, so its word does not count.
    task = ci(factory, "failure")
    assert (task["state"], task["repair_attempts"], len(factory.runner.specs)) == (
        "CI_PENDING",
        0,
        2,
    )
    assert "tabs are out of scope" in factory.runner.qa_specs[-1].prompt
    assert ci(factory, "success")["state"] == "REVIEW_PENDING"
    assert "Test files added by QA: none" in factory.gitea.pulls[0]["body"]


def test_lead_asks_a_person_when_a_criterion_is_unclear(factory: Factory) -> None:
    factory.runner.qa_steps = [answer(finding("unclear")), MET]
    factory.runner.lead_steps = [READY, ASK, NOT_A_DEFECT]
    to_green(factory)
    ci(factory, "success")
    task = factory.tick()
    assert task["state"] == "BLOCKED" and "Are tabs whitespace?" in task["reason"]
    factory.engine.retry(task, "rahul", "no, only spaces", False, 0)
    factory.tick()
    assert factory.tick()["state"] == "REVIEW_PENDING"
    assert "no, only spaces" in factory.runner.qa_specs[-1].prompt


def test_discussion_is_bounded(factory: Factory) -> None:
    factory.runner.qa_steps = [NOT_MET]
    factory.runner.lead_steps = [READY, NOT_A_DEFECT]
    to_green(factory)
    ci(factory, "success")
    for _ in range(10):
        factory.tick()
    assert factory.task["state"] == "ESCALATED"
    assert factory.task["discussion_rounds"] == 4
    assert kinds(factory).count("triage") == 4 and kinds(factory).count("qa") == 5


def test_qa_defects_use_the_same_repair_limit(factory: Factory) -> None:
    count = iter(range(100))
    factory.runner.qa_steps = [NOT_MET]
    factory.runner.lead_steps = [READY, FIX_IT]
    to_green(factory, lambda d: write("app.py", f"x = {next(count)}\n")(d))
    for _ in range(20):
        if factory.task["state"] == "ESCALATED":
            break
        ci(factory, "success")
    task = factory.task
    assert (task["state"], task["repair_attempts"]) == ("ESCALATED", 3)
    assert kinds(factory).count("repair") == 3
    assert "collapse inner spaces" in task["reason"]


# Answers and changes that are refused


@pytest.mark.parametrize(
    ("step", "why"),
    [
        (answer("Looks good to me!"), "required JSON object"),
        (answer({"findings": []}), "each criterion"),
        (answer(finding("met", "")), "evidence"),
        (answer(finding("met"), write("app.py", "qa = 1\n")), "app.py: only test files"),
        (answer(finding("met"), write("tests/test_old.py", "")), "a test it did not add"),
        (
            answer(finding("met"), lambda d: (d / "tests/test_name.py").unlink()),
            "tests/test_name.py: QA may not change",
        ),
        (answer(finding("met"), write("tests/conftest.py", "")), "protected"),
    ],
)
def test_unusable_qa_work_is_refused(factory: Factory, step: object, why: str) -> None:
    factory.runner.qa_steps = [step, MET]  # type: ignore[list-item]
    to_green(factory)
    head = factory.task["head_sha"]
    task = ci(factory, "success")
    assert task["state"] == "QUEUED" and why in task["rejection"]
    assert factory.gitea.head(task["branch"]) == head
    task = factory.tick(60)
    assert (task["qa_sha"], task["rejection"]) == (head, "")
    assert why in factory.runner.qa_specs[-1].prompt


def test_a_persons_commit_is_checked_by_qa_too(factory: Factory) -> None:
    factory.runner.qa_steps = [NOT_MET, MET]
    factory.runner.lead_steps = [READY, ASK]
    to_green(factory)
    ci(factory, "success")
    task = factory.tick()
    assert task["state"] == "BLOCKED"
    workspace = factory.workspace
    tree = workspace._git("rev-parse", f"{task['head_sha']}^{{tree}}").strip()
    theirs = workspace.commit(tree, task["head_sha"], "by hand")
    workspace.push(theirs, task["branch"], task["head_sha"])
    task = factory.store.move(task, "QUEUED", reason="t")
    task = factory.store.move(task, "BLOCKED", reason="t", external_sha=theirs)
    task = factory.engine.retry(task, "rahul", "", False, 0)
    assert (task["next_kind"], task["qa_sha"]) == ("qa", None)
    assert factory.tick()["qa_sha"] == theirs
    assert ci(factory, "success")["state"] == "REVIEW_PENDING"
    assert factory.gitea.verdicts[-1][0] == theirs


def test_crash_after_qa_pushed_its_tests_keeps_the_report(factory: Factory) -> None:
    factory.runner.qa_steps = [answer(finding("met"), EXTRA)]
    to_green(factory)
    finish = factory.store.finish

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("disk")

    factory.store.finish = crash  # type: ignore[method-assign, assignment]
    assert ci(factory, "success")["state"] == "RUNNING"
    factory.store.finish = finish  # type: ignore[method-assign]
    factory.restart()
    task = factory.tick()
    assert task["state"] == "CI_PENDING" and task["qa_sha"] == task["head_sha"]
    assert ci(factory, "success")["state"] == "REVIEW_PENDING"
    assert len(factory.runner.qa_specs) == 1


def test_broken_setup_after_qa_is_not_a_defect(factory: Factory) -> None:
    factory.runner.qa_steps = [answer(finding("met"), EXTRA)]
    to_green(factory)
    ci(factory, "success")
    factory.gitea.report(factory.task["head_sha"], "success", CHECK)
    factory.gitea.report(factory.task["head_sha"], "failure", SETUP)
    task = factory.tick()
    assert (task["state"], task["discussion_rounds"]) == ("BLOCKED", 0)


# Reading answers


@pytest.mark.parametrize(
    "text",
    [
        '{"decision": "ready", "message": "go", "files": ["a.py"]}',
        'Here it is:\n```json\n{"decision": "ready", "message": "go", "files": ["a.py"]}\n```\n',
        'I looked.\n\n{"decision": "ready", "message": "go", "files": ["a.py"]}',
    ],
)
def test_answers_are_found_in_a_message(text: str) -> None:
    assert parse(Plan, text) == Plan(decision="ready", message="go", files=["a.py"])


@pytest.mark.parametrize(
    "text", ["", "{", "[]", '{"decision": "merge", "message": "x"}', '{"decision": "ready"}']
)
def test_other_answers_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="required JSON object"):
        parse(Plan, text)


def test_report_covers_each_criterion_once() -> None:
    one = json.dumps(finding("met"))
    assert not parse_report(one, 1).defects
    with pytest.raises(ValueError, match="exactly once"):
        parse_report(one, 2)
    broken = json.dumps(finding("met") | {"other_defects": ["import fails"]})
    assert parse_report(broken, 1).defects == ["import fails"]
