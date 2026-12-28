"""Pytest fixtures for an app's browser tests, on top of those of pytest-playwright."""

from __future__ import annotations

import html
import json
import os
import re
from collections.abc import Iterator
from typing import Any

import pytest
from playwright.sync_api import BrowserContext, Error, Page, Response


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict[str, Any]) -> dict[str, Any]:
    # A test must not depend on another server, or send anything to one.
    rules = "MAP * ~NOTFOUND, EXCLUDE localhost"
    return {**browser_type_launch_args, "args": [f"--host-resolver-rules={rules}"]}


def traceback_in(body: str) -> str:
    """Find the server's traceback in Frappe's error page or in its JSON answer."""
    page = re.findall(r"<pre><code>(.*?)</code></pre>", body, re.DOTALL)
    if page:
        return html.unescape(page[-1])
    try:
        return "\n".join(json.loads(json.loads(body)["exc"]))
    except (ValueError, KeyError, TypeError):
        return body[-2000:]


@pytest.fixture(autouse=True)
def no_errors(context: BrowserContext) -> Iterator[None]:
    """Fail a test during which any page had an uncaught JavaScript error or a server error."""
    errors: list[str] = []
    failed: list[Response] = []
    context.on("weberror", lambda error: errors.append(f"JavaScript: {error.error}"))
    context.on("response", lambda answer: failed.append(answer) if answer.status >= 500 else None)
    yield
    for answer in failed:
        try:
            detail = traceback_in(answer.text())
        except Error:  # the page has moved on, so the browser dropped the body
            detail = "(no longer available)"
        errors.append(f"{answer.status} from {answer.url}\n{detail}")
    if errors:
        pytest.fail("errors during this test:\n" + "\n".join(errors), pytrace=False)


@pytest.fixture
def desk(page: Page) -> Page:
    """A page that is signed in as Administrator and shows the desk."""
    login = page.request.post(
        "/api/method/login",
        form={"usr": "Administrator", "pwd": os.environ["FORGEZ_ADMIN_PASSWORD"]},
    )
    assert login.ok, login.text()
    page.goto("/app")
    page.wait_for_function("window.frappe?.boot && frappe.get_route")
    return page
