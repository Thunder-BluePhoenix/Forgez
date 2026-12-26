from playwright.sync_api import Page, expect


def test_login_page(page: Page) -> None:
    page.goto("/login")
    expect(page.get_by_role("textbox", name="Password")).to_be_visible()


def test_desk_opens_with_the_app_installed(desk: Page) -> None:
    assert "forge_pilot" in desk.evaluate("Object.keys(frappe.boot.versions)")
    desk.goto("/app/user")
    expect(desk.get_by_role("link", name="Administrator")).to_be_visible()
