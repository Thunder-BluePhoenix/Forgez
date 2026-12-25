# Forgez

ForgeZ is an automated software factory. This repository holds its controller, which takes an
approved task through failing tests, an implementation, CI, bounded repairs and human review. It
also holds the [Frappe Bench test environment](infra/bench/README.md) that CI runs in. Agents run in Oh My Pi (OMP) and code lives in Gitea. Discord is not connected yet; you drive the
controller through its HTTP API.

## How a task moves

```
DRAFT -> APPROVED -> QUEUED -> RUNNING -> PR_OPEN -> RED_PENDING     tests must fail here
                       ^                                  |
                       +---- test files are locked -------+
                       |
                       +-> RUNNING -> CI_PENDING -> REVIEW_PENDING -> MERGED (by a person)
                       ^                 |                |
                       +- FIX_REQUIRED --+                |
                       +- CHANGES_REQUESTED --------------+
```

A task that needs a person stops in `BLOCKED` or `ESCALATED`.

- **Expected failure.** The first commit contains only tests. CI must fail on it, and that failure
  uses no repair. If the tests pass, the task stops, because they prove nothing.
- **Locked tests.** After that commit the controller rejects any agent change to a test file. It
  also rejects changes to CI config, `AGENTS.md` and your own `protected_paths`.
- **Review loop.** A "request changes" review from a listed reviewer starts another round.
- **One repair per failure.** CI events are unique by run ID, run attempt and commit. An event only
  tells the controller to look; it decides from the status of the task's current commit.
- **Cancelled is not broken.** Gitea reports a cancelled job as a failed commit status. The
  controller reads the job itself and stops for a person instead of repairing.
- **The agent cannot push.** It works in a throwaway checkout with no Git credentials. The
  controller checks the files, then commits and pushes from its own clone.

## Set up

You need Python 3.13, Git, OMP, a Gitea server with Actions and, on Linux, `bubblewrap`.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
```

1. Edit `project.yaml`. Copy the names in `required_checks` from the status list on a commit.
2. Set the variables named in `.env.example`. Use long random values for the webhook secret and the
   operator token.
3. In Gitea, give the bot write access to the pilot repository only. Protect `main`: no direct
   pushes, required checks, and at least one approval.
4. Add a Gitea webhook to `https://<controller>/webhooks/gitea` with the same secret, content type
   `application/json`, and the events for pull requests, pull request sync, reviews and workflow
   runs.
5. Start it with `python -m controller --config project.yaml`. It listens on `127.0.0.1:8080`, so
   put an HTTPS proxy in front of it if Gitea runs on another machine.

### Models and sign-in

`models` in `project.yaml` maps a name to an exact OMP `provider/model`, and `roles` picks one for
writing tests and one for writing code. There are two ways to sign in, and you can define a profile for each:

- **API key:** list its variable in `credential_env` and set that variable where the controller runs.
- **Subscription:** set `agent_dir` to a directory of its own and log in once, as the controller's
  user:

  ```sh
  export OMP_AUTH_ENCRYPT=false PI_CODING_AGENT_DIR=~/.forgez/openai
  mkdir -p -m 700 "$PI_CODING_AGENT_DIR"
  omp login openai-codex          # on a server without a browser: omp login openai-codex-device
  omp models openai-codex         # the model IDs your plan offers
  ```

  `OMP_AUTH_ENCRYPT=false` is needed because the sandbox cannot reach a desktop keyring. The login
  is then stored unencrypted, so protect that directory like a password.

Use an API key for Anthropic models: Anthropic's terms reserve subscription logins for its own
applications. OpenAI offers plan use in
[open-source tools](https://developers.openai.com/cookbook/articles/sign-in-with-chatgpt), but
[recommends API keys](https://learn.chatgpt.com/docs/auth.md) for automation.

Then make one small real call with each model in use, inside the sandbox:

```sh
python -m controller --config project.yaml --check-models
```

### Sandbox

Agents run under `bubblewrap`. They see the system's programs, their checkout and any paths in
`sandbox.read_only`; they do not see the controller's files or secrets. They do have network access,
and they can read the model credential they run with. With a subscription that is the login itself, not
only a key you can cap and revoke. On macOS there is no `bubblewrap`: set
`mode: none` and `i_accept_no_isolation: true` only for trusted, disposable work.

## Use

```sh
api() { curl -sS -H "Authorization: Bearer $FORGEZ_TOKEN_RAHUL" -H 'Content-Type: application/json' "$@"; }

api localhost:8080/tasks -d '{"title": "Normalize ledger names",
  "requirement": "Trim and collapse whitespace; keep case.",
  "acceptance": ["Blank input raises ValueError"]}'
api localhost:8080/tasks/1/approve -d '{"revision": 1}'
api localhost:8080/tasks/1            # state, attempts, cost and audit trail
```

| Call | Effect |
| --- | --- |
| `POST /tasks/{id}/pause`, `/resume` | Stop or allow new runs. A run in progress continues. |
| `POST /tasks/{id}/cancel` | End the task and kill its agent. The pull request stays open. |
| `POST /tasks/{id}/recheck` | Read CI again for a blocked task, after you reran or fixed it. |
| `POST /tasks/{id}/retry` | Run the agent again. Takes `note`, `rewrite_tests` and `add_budget_usd`. |

If you push to a task's branch, the task stops. `recheck` or `retry` then accepts your commit,
including any change you made to the tests.

State is in `var/forgez.db`, and each run's output is in `var/runs/`. Back up the database.

## Known limits

- The controller cannot tell *why* the first tests fail. The Bench workflow reports a broken
  environment as its own check, listed in `infra_checks`. Read the tests during review.
- If the controller is killed during a run, that run's cost is not counted.
- One controller process serves one repository.

## Tests

```sh
pytest -n auto && ruff check . && mypy
```

The tests that run a real Bench are skipped unless you build its image. See
[infra/bench/README.md](infra/bench/README.md).
