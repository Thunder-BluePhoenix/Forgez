"""The forms without a controller. Any JavaScript error on a page fails its test."""

import json

from playwright.sync_api import Page

HOSTILE = "Total is < limit <img src=x onerror=alert(1)>"


def insert(desk: Page, **doc: object) -> str:
    """Save a record as Administrator and return its name."""
    return desk.evaluate(
        "async (doc) => (await frappe.db.insert(doc)).name", json.loads(json.dumps(doc))
    )


def make_requirement(desk: Page, project: str) -> str:
    # A project that is not followed is not checked with a controller.
    insert(
        desk,
        doctype="Factory Project",
        project_id=project,
        following=0,
        controller_url="https://forgez.example.com",
        reader_token="none",
    )
    return insert(
        desk,
        doctype="Factory Requirement",
        title="Statements",
        project=project,
        details=HOSTILE,
        criteria=[{"criterion": HOSTILE}, {"criterion": "Runs monthly"}],
    )


def test_a_requirement_shows_its_criteria_as_text(desk: Page) -> None:
    name = make_requirement(desk, "forms")
    desk.goto(f"/desk/factory-requirement/{name}")
    table = desk.locator("[data-fieldname=coverage]")
    table.get_by_text(HOSTILE).wait_for()
    assert table.get_by_text("Not sent yet").count() == 2
    assert table.locator("img").count() == 0

    desk.get_by_role("button", name="Create work order").click()
    desk.get_by_text("Sign in to ForgeZ: forms").wait_for()


def test_the_report_and_the_lists_open(desk: Page) -> None:
    make_requirement(desk, "lists")
    desk.goto("/desk/query-report/Factory Traceability?project=lists")
    desk.locator(".dt-row-1").wait_for()
    assert desk.locator(".dt-scrollable").get_by_text(HOSTILE).count() == 1
    assert desk.locator(".dt-scrollable img").count() == 0
    for doctype in ("factory-work-order", "factory-requirement", "factory-project"):
        desk.goto(f"/desk/{doctype}")
        desk.wait_for_function("cur_list?.page && !cur_list.freeze_on_refresh")
