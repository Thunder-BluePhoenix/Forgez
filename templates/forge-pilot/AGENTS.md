# ForgeZ pilot engineering rules

- Work only within the approved scope and this repository.
- Ask the lead when an acceptance criterion is unclear.
- Add a regression test before changing behavior.
- Preserve existing tests; do not weaken assertions.
- Use no secrets, customer data, production access or deployments.
- Do not change trusted CI, security policy or reviewers.
- Report exact commands, the commit and the test evidence.
- Never merge `main` or claim that an unverified test passed.
- Stop and escalate on budget, policy or repeated failure.

## This app

- It targets Frappe 16 and Python 3.14. The Python package is `forge_pilot/`.
- Put tests in `test_*.py` files inside the package. Use `unittest.TestCase` for plain functions and
  `frappe.tests.IntegrationTestCase` when a test needs the database.
- If the change has a patch or changes a DocType, test it in `migration_tests/test_*.py`. An optional
  `before_migrate()` function creates data on the old version. `unittest.TestCase` classes check it
  after the migration. Import new code inside the tests only.
- If the change is visible in a browser, test it in `browser_tests/test_*.py` with Playwright for
  Python. The fixture `page` is a visitor and `desk` is signed in as Administrator.
- CI has no way to install packages. Use what Frappe already includes.
