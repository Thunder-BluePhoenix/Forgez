# Frappe Bench test environment

Every CI job gets a new container with its own MariaDB, Redis and Frappe 16 site, and the container
is deleted when the job ends. The job script is part of the image, so a pull request cannot change
it.

| File | Purpose |
| --- | --- |
| `Containerfile` | Ubuntu 26.04, Frappe v16.68.0 pinned by commit, Python 3.14, Node.js 24, MariaDB 11.8, Chromium, and ERPNext v16.64.1 if you ask for it |
| `constraints.txt` | Exact versions of the Python packages in the Bench |
| `browser-requirements.txt` | Exact versions of the packages that run browser tests |
| `ci/run_bench_tests.sh` | Runs the app's test suite; installed at `/opt/forgez/ci/` like the rest |
| `ci/run_migration_tests.sh` | Migrates a site from the old version of the app to the commit |
| `ci/run_browser_tests.sh` | Runs the app's browser tests against a running site |
| `ci/report.py` | Decides the result and writes the report |
| `runner-config.yaml` | Settings for the Gitea Runner that serves the `forge-bench` label |
| `runner-config-erpnext.yaml` | The same, with the image that includes ERPNext |

## Set up

The [one-command setup](../../README.md#one-command) does this for a single machine. By hand:

Use a Linux machine that holds nothing a job must not reach, with Docker and Gitea Runner.

1. Build the image. It takes a few minutes and about 7 GB.

   ```sh
   docker build -t forge-bench:v16.68.0 -f infra/bench/Containerfile infra/bench
   ```

   For an app that needs ERPNext, build the image that includes it (about 1.5 GB more), and see
   [Apps on ERPNext](#apps-on-erpnext):

   ```sh
   docker build --build-arg APPS=erpnext -t forge-bench-erpnext:v16.64.1 \
     -f infra/bench/Containerfile infra/bench
   ```

2. Check it. This runs the real script in real containers, including runs that must fail.

   ```sh
   FORGE_BENCH_IMAGE=forge-bench:v16.68.0 pytest -n 2 tests/bench
   ```

   Add `FORGE_BENCH_ERPNEXT_IMAGE=forge-bench-erpnext:v16.64.1` to check that image too.

3. Register the runner and start it:

   ```sh
   gitea-runner register --no-interactive -c infra/bench/runner-config.yaml \
     --instance https://gitea.example.com --token "$RUNNER_TOKEN" --name bench-1
   gitea-runner daemon -c infra/bench/runner-config.yaml
   ```

4. Copy `templates/forge-pilot/` into the pilot repository, including its hidden files, and push it
   to `main`. For another app, change `FORGEZ_APP` in `.gitea/workflows/bench.yml`, and write
   `browser_tests/` for it.
5. In Gitea, make all four `(pull_request)` checks required on `main`. The same jobs run once more on
   `main` after each merge, as `(push)` checks, which [releases](../staging/README.md) wait for. The
   first push shows a failed `bench-test`, because the template has no tests yet.

`project.yaml` already has the four check names. To leave a gate out, delete its job from the
workflow, its name from the job `bench-environment`, and its check from `project.yaml` and Gitea.

## The gates

Each gate is a job of its own, with its own container and site. One that fails does not hide another.

| Check | Fails when |
| --- | --- |
| `bench-test` | the app does not install, a test fails, or there are no tests |
| `migration-test` | a site with the old version cannot migrate to the commit, twice, or its data is wrong afterwards |
| `browser-test` | a browser test fails, a page has a JavaScript error or a server error, or there are no browser tests |
| `bench-environment` | one of the others could not judge the commit |

**Migration.** The old version is the commit the branch started from. After a merge it is where `main`
was before. The script installs it, checks
out the new commit and runs `bench migrate`. It then migrates again, because each deployment repeats
the `after_migrate` hooks. The report lists the patches that ran.

To check data, add `migration_tests/test_*.py` at the top of the repository:

```python
import unittest

import frappe


def before_migrate():  # runs on the old version
    frappe.get_doc({"doctype": "Forge Ledger", "title": "  Acme   Ltd "}).insert()


class TestCleanTitle(unittest.TestCase):  # runs after the migration
    def test_old_ledgers_get_a_clean_title(self):
        self.assertEqual(frappe.get_all("Forge Ledger", pluck="clean_title"), ["Acme Ltd"])
```

The file is loaded on both versions, so import new code inside the tests, not at the top. Only files
that the branch adds or changes run. The others belong to migrations that were tested when they were
merged.

**Browser.** Put tests in `browser_tests/test_*.py` at the top of the repository. They use
[Playwright for Python](https://playwright.dev/python/docs/test-runners) with headless Chromium. The
fixture `page` is a visitor, and `desk` is signed in as Administrator. Background jobs and realtime
messages work. The browser cannot reach any address except the site.

## What a job does

1. **Provision:** start MariaDB and Redis, and refuse a Bench that was already used.
2. **Prepare:** create a site with random passwords, tests on, email muted and the scheduler paused.
   Then delete the database administrator that created it.
3. **Install:** clone the exact commit, install the apps it requires, complete the setup wizard with
   synthetic answers, and install the app. Packages must already be in the image.
4. **Execute:** run the gate's tests as a user that cannot see the job's variables.
5. **Report:** print the commit, run ID, test counts, versions and result file hash.

| Exit | Meaning | The gate | `bench-environment` | Controller |
| --- | --- | --- | --- | --- |
| 0 | The tests passed | passes | passes | goes on to review |
| 1 | The commit failed | fails | passes | red step accepted, or a repair starts |
| 2 | The environment failed | fails | fails | stops for a person |

Frappe itself reports success when it finds no tests. The script treats that as a failure, as well
as a run where every test is skipped or the process ends early.

If a test file imports a module the app does not have, Frappe runs no tests at all. The script calls
that exit 1, because it is the normal first step of test-first work. If the missing module belongs to
another package, it is exit 2, because only a person can add packages to the image.

## Add packages and test data

- **Python packages:** add an install line to the `Containerfile`, and the exact versions to
  `constraints.txt`. A package that the app declares but the image lacks gives exit 2.
- **Another app:** add a stage like the one for ERPNext to the `Containerfile`, at a pinned commit.
- **Test data:** create it in the tests, or in a function named in the app's `before_tests` hook. Use
  synthetic data with fixed names only.

## Apps on ERPNext

1. Add `required_apps = ["erpnext"]` to the app's `hooks.py`. The job installs ERPNext on the site
   only for apps that ask for it. An image without it gives exit 2.
2. Start the project's runner with `runner-config-erpnext.yaml`. It has the same label, so the workflow
   stays as it is. Register the runner for this project's repository only, or it takes jobs of projects
   that use the plain image. `forgez project add NAME --erpnext` does both steps for a new app.

The site has one company, "Forge Test Company" (FTC, USD, standard chart of accounts), and no
customers, items or transactions. Use the ERPNext major release that your real site uses. The build
stops if it is not the major release of Frappe.

## Update the versions

Change the pinned values in the `Containerfile`, empty `constraints.txt` and build the image with
ERPNext. The browser's folder name and image must fit the `playwright` version in
`browser-requirements.txt`. Then save the new versions, build again and run the tests:

```sh
docker run --rm ERPNEXT_IMAGE uv pip freeze --python /home/frappe/bench/env/bin/python | grep == > infra/bench/constraints.txt
```

## Limits

- A container shares the machine's kernel. For code you do not trust, use a virtual machine per job.
- Jobs have network access, because Gitea's checkout step needs it. Block private networks and
  production systems for this machine in your firewall.
- The tests run in the same process as the code under test. Code written to deceive could forge a
  passing result, so a person still has to read the change.
- An app that needs its own npm packages must have them in the image, like Python packages.
- The migration starts from the commit before the branch, on a small new site. It does not show how long a large
  site takes, or whether an older release can migrate.
- Browser tests run in Chromium only. A failed one leaves no screenshot.
