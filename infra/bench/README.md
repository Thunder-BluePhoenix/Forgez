# Frappe Bench test environment

Every CI job gets a new container with its own MariaDB, Redis and Frappe 16 site, and the container
is deleted when the job ends. The job script is part of the image, so a pull request cannot change
it.

| File | Purpose |
| --- | --- |
| `Containerfile` | Ubuntu 26.04, Frappe v16.68.0 pinned by commit, Python 3.14, Node.js 24, MariaDB 11.8 |
| `constraints.txt` | Exact versions of the Python packages in the Bench |
| `ci/run_bench_tests.sh` | Tests one commit; installed at `/opt/forgez/ci/` |
| `ci/report.py` | Decides the result and writes the report |
| `runner-config.yaml` | Settings for the Gitea Runner that serves the `forge-bench` label |

## Set up

Use a Linux machine that holds nothing a job must not reach, with Docker and Gitea Runner.

1. Build the image. It takes a few minutes and about 5 GB.

   ```sh
   docker build -t forge-bench:v16.68.0 -f infra/bench/Containerfile infra/bench
   ```

2. Check it. This runs the real script in real containers, including runs that must fail.

   ```sh
   FORGE_BENCH_IMAGE=forge-bench:v16.68.0 pytest -n 2 tests/bench
   ```

3. Register the runner and start it:

   ```sh
   gitea-runner register --no-interactive -c infra/bench/runner-config.yaml \
     --instance https://gitea.example.com --token "$RUNNER_TOKEN" --name bench-1
   gitea-runner daemon -c infra/bench/runner-config.yaml
   ```

4. Copy `templates/forge-pilot/` into the pilot repository, including its hidden files, and push it
   to `main`. For another app, change `FORGEZ_APP` in `.gitea/workflows/bench.yml`.
5. In Gitea, make both checks required on `main`.

`project.yaml` already has the two check names.

## What a job does

1. **Provision:** start MariaDB and Redis, and refuse a Bench that was already used.
2. **Prepare:** create a site with random passwords, tests on, email muted and the scheduler paused.
   Then delete the database administrator that created it.
3. **Install:** clone the exact commit and install the app, without network access to packages.
4. **Execute:** run the app's tests as a user that cannot see the job's variables.
5. **Report:** print the commit, run ID, test counts, versions and result file hash.

| Exit | Meaning | `bench-test` | `bench-environment` | Controller |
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
- **ERPNext or another app:** not included. Add it to the `Containerfile` at a pinned commit when a
  feature needs it. The job script then also needs to install it on the site.
- **Test data:** create it in the tests, or in a function named in the app's `before_tests` hook. Use
  synthetic data with fixed names only.

## Update the versions

Change the pinned values at the top of the `Containerfile`, empty `constraints.txt` and build. Then
save the new versions, build again and run the tests:

```sh
docker run --rm IMAGE uv pip freeze --python /home/frappe/bench/env/bin/python | grep == > infra/bench/constraints.txt
```

## Limits

- A container shares the machine's kernel. For code you do not trust, use a virtual machine per job.
- Jobs have network access, because Gitea's checkout step needs it. Block private networks and
  production systems for this machine in your firewall.
- The tests run in the same process as the code under test. Code written to deceive could forge a
  passing result, so a person still has to read the change.
- Browser tests and migration tests are not included.
