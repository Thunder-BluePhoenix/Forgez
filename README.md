# Forgez

ForgeZ is an automated software factory. This repository holds its controller, which takes an
approved task through failing tests, an implementation, CI, bounded repairs, an independent QA check
and human review. It also holds the [Frappe Bench test environment](infra/bench/README.md) that CI
runs in. Agents run in Oh My Pi (OMP) and code lives in Gitea. You drive it from Discord, a
[web dashboard](dashboard/README.md) or its HTTP API.

## How a task moves

```
DRAFT -> APPROVED -> QUEUED -> RUNNING (lead confirms the criteria)
                       |
                       +-> RUNNING -> PR_OPEN -> RED_PENDING     tests must fail here
                       ^                             |
                       +---- test files are locked --+
                       |
                       +-> RUNNING -> CI_PENDING -> REVIEW_PENDING -> MERGED (by a person)
                       ^                 |                |
                       +- QA's turn -----+                |
                       +- FIX_REQUIRED --+                |
                       +- CHANGES_REQUESTED --------------+
```

Only a commit that QA has checked and CI has passed can reach `REVIEW_PENDING`.

A task that needs a person stops in `BLOCKED` or `ESCALATED`.

- **Expected failure.** The first commit contains only tests. CI must fail on it, and that failure
  uses no repair. If the tests pass, the task stops, because they prove nothing.
- **Locked tests.** After that commit the controller rejects any agent change to a test file. It
  also rejects changes to CI config, `AGENTS.md` and your own `protected_paths`.
- **QA before people.** See [Who does what](#who-does-what).
- **Review loop.** A "request changes" review from a listed reviewer starts another round.
- **Repairs that change nothing.** If two repairs in a row leave exactly the same failure in the CI
  log, the task stops for a person before the repair limit.
- **One repair per failure.** CI events are unique by run ID, run attempt and commit. An event only
  tells the controller to look; it decides from the status of the task's current commit.
- **Cancelled is not broken.** Gitea reports a cancelled job as a failed commit status. The
  controller reads the job itself and stops for a person instead of repairing.
- **The agent cannot push.** It works in a throwaway checkout with no Git credentials. The
  controller checks the files, then commits and pushes from its own clone.

## Who does what

| Role | Work | May change |
| --- | --- | --- |
| Lead | Confirms the criteria before work starts. Rules on each defect QA reports. | Nothing; it only has read tools |
| Test writer | Writes the failing tests. | Test files |
| Developer | Implements, and repairs defects. | Anything but tests and protected paths |
| QA | Checks each green commit against every criterion and adds tests for missing cases. | Its own test files |

- **QA is independent.** Its model must differ from the developer's, and it is not shown the lead's
  brief. It must give a result and evidence for every criterion, or its run does not count.
- **CI has the last word.** QA's tests are pushed and run in CI. If QA says a commit is good but its
  own test fails, the commit does not pass. After that the developer cannot change QA's tests.
- **A defect goes to the lead first.** The lead sends it to the developer, returns a wrong report to
  QA, or stops the task with a question for you. Answer with `retry` and a note; every later run sees
  what you wrote.
- **The discussion is bounded.** `discussion_rounds` caps how often QA may report a problem, and a fix
  uses one of the `repair_attempts`. At either limit the task is `ESCALATED`. A person's "request
  changes" or `retry` starts both counts again.
- **Evidence for you.** QA's findings are in the pull request's description. The commit gets the
  status `ForgeZ / QA`, and a new commit needs a new one.

Agents do not talk to each other. They answer in a fixed form, the controller checks the answer, and
only the controller starts the next run. Each handoff is in the audit trail and the Discord thread.

## Set up

You need Python 3.13, Git, OMP, a Gitea server with Actions and, on Linux, `bubblewrap`.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
```

1. Edit `project.yaml`. Copy the names in `required_checks` from the status list on a commit. List the
   ones that run tests in `test_checks` too: at least one must fail on the commit that adds the tests.
2. Set the variables named in `.env.example`. Use long random values for the webhook secret and the
   operator token.
3. In Gitea, give the bot write access to the pilot repository only. Protect `main`: no direct
   pushes, at least one approval, and your CI checks plus `ForgeZ / QA` as required checks. Do not add
   `ForgeZ / QA` to `required_checks` in `project.yaml`.
4. Add a Gitea webhook to `https://<controller>/webhooks/gitea` with the same secret, content type
   `application/json`, and the events for pull requests, pull request sync, reviews and workflow
   runs.
5. Start it with `python -m controller --config project.yaml`. It listens on `127.0.0.1:8080`, so
   put an HTTPS proxy in front of it if Gitea runs on another machine.

To keep it running on a server, with restarts, alerts and backups, follow
[the operating guide](infra/host/README.md).

### Models and sign-in

`models` in `project.yaml` maps a name to an exact OMP `provider/model`, and `roles` picks one for each
role. There are two ways to sign in, and you can define a profile for each:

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

## Project knowledge

With a `knowledge` section in `project.yaml`, each agent can look up what the project already knows
before it decides something. Next to its checkout it gets a read-only directory:

- `requirements/`: each merged work order, with its criteria, the lead's and people's decisions, what
  QA checked, and the files it changed.
- `documents/`: text files from the `folders` you list. Listing a folder approves it.
- `links.md`: one line for each file, with the work orders that changed it, its tests, the files that
  use it and the documents that name it.

The prompt also names the items closest to the work order. The agent searches the rest with its
normal tools.

- **The right version.** An agent sees only what is part of the commit it works on. Unmerged and
  cancelled work is never included, and a work order that was reverted says so.
- **Where it comes from.** Each work order names who approved and merged it, and the commit. Each
  document has its checksum. `knowledge.md` in the run's output is what the agent was pointed to.
- **Who sees it.** `roles` limits a folder to some agents. The provider of their model receives the
  text, so list only what may go there. `access` limits it for people.
- **Secrets stay out.** Files with names like `.env` or `site_config.json`, and anything with text that
  looks like a key or a password, are left out as a whole. `GET /knowledge` lists them with the
  reason. The check knows common formats, not every secret, so do not list a folder that holds some.
  It also does not remove a secret that is in the repository: agents see their whole checkout.

Only text files are read, so export Word and PDF files to Markdown or text first. The index is made in
memory for each run and is not stored. If it cannot be made, the run goes on without it. An alert
follows if that keeps happening.

## Discord

The bridge in `discord_bridge/` is a separate process. It holds the bot token, passes commands to the
controller's API, and posts each task's progress in a thread of its own. It cannot read chat
messages, and nothing it does can merge a pull request.

### Set up

You need a Discord server that you manage and a text channel for ForgeZ, for example
`#factory-control`.

1. **Create the app** in the [Developer Portal](https://discord.com/developers/applications). On
   **Installation**, set the install link to **None**. On **Bot**, turn **Public Bot** off, so only
   you can add it. Leave the privileged intents off.
2. **Get the token** with **Reset Token** on the **Bot** page. Discord shows it once. Put it in the
   bridge's environment as `DISCORD_BOT_TOKEN`, never in Git or in chat.
3. **Invite the bot** with this link, using the application ID from **General Information**:

   ```
   https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=309237681152
   ```

   It asks for five permissions: View Channels, Send Messages, Attach Files, Create Public Threads
   and Send Messages in Threads. If the channel is private, also add the bot to the channel.
4. **Create a role** for the people who may give commands, and give it to yourself.
5. **Copy the IDs.** Turn on **Developer Mode** in Discord's settings under **Advanced**. Then
   right-click the server, the channel, the role and your own name, and choose **Copy ID**. Fill in
   the `discord` section of `project.yaml`.
6. **Start it** next to the running controller. It also needs the operator tokens of the people
   listed under `discord.users`, but no Gitea or model credentials:

   ```sh
   pip install -e '.[discord]'
   python -m discord_bridge --config project.yaml
   ```

   Then try `/forge_status` in the channel.

### Commands

| Command | Effect |
| --- | --- |
| `/forge_task` | Opens a form, saves a draft and opens its thread. |
| `/forge_approve` | Approves the draft and queues it. The thread's **Approve** button does the same. |
| `/forge_status` | Shows one task, or all open tasks. |
| `/forge_pause`, `/forge_resume` | Stop or allow new runs, for a task or the `whole_project`. |
| `/forge_halt` | Emergency stop: ends every agent run now and starts no more. |
| `/forge_cancel` | Ends the task and stops its agent. |
| `/forge_retry` | Runs the agent again on a stopped task, with an optional note and extra budget. |
| `/forge_recheck` | Reads CI again for a blocked task. |
| `/forge_review` | Asks the reviewers in Gitea to review a commit that passed CI. |

In a task's thread you can leave the task out. Elsewhere, name it, as in `task: FZ-001`.

- **Who may use it.** Every command, button and form needs the right server and channel, the role,
  and an entry in `discord.users`. That entry also decides whose name goes in the audit trail.
- **Outages.** Updates wait while Discord or the bridge is down, and arrive in order afterwards. The
  first start begins with new events and does not replay old ones.
- **Alerts.** They go to the channel itself and mention the people in `discord.users`. The bridge also
  says when the controller has not answered for five minutes.

## HTTP API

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
| `POST /tasks/{id}/request-review` | Ask the reviewers in Gitea to look at a commit that passed CI. |
| `POST /project/pause`, `/resume` | The same as for a task, for every task. |
| `POST /project/halt` | Emergency stop: end every run now, and start none until `/project/resume`. |
| `GET /metrics` | Queue, leases, CI age, machine, delivery and backup age, now. |
| `GET /report` | Each task's duration, first-pass CI, repairs, review time, cost and tokens. |
| `GET /alerts?after={id}` | Open alerts, and those raised and cleared after that one. |
| `GET /knowledge` | What the project knows on the base branch, and what was left out and why. |
| `GET /knowledge/search?q={words}` | The closest work orders, files and documents. Takes `kind` and `limit`. |
| `GET /knowledge/items/{id}` | One of them, with its text, origin and links. |
| `POST /sessions`, `DELETE /sessions/current` | Trade an operator token for a 14-day session token, and end it. |
| `GET /tasks/{id}/pull` | The checks, files and reviews that Gitea has for the task's pull request. |
| `GET /healthz` | `200` while the engine moves, else `503`. Needs no token. |
| `GET /audit?after={id}` | Every task's audit entries after that one, in order. |
| `POST /tasks/{id}/retry` | Run the agent again on a blocked or escalated task. Takes `note`, `rewrite_tests` and `add_budget_usd`. |

If you push to a task's branch, the task stops. `recheck` or `retry` then accepts your commit,
including any change you made to the tests.

State is in `var/forgez.db`, and each run's output is in `var/runs/`. To back up and restore the
database, see [the operating guide](infra/host/README.md#back-up-and-restore).

Each operator has an access level: `read`, `work` or `approve`. See
[who may do what](dashboard/README.md#who-may-do-what). A command above it is answered with `403`.
The `/knowledge` calls need `work`, because they show source code.

## Known limits

- QA's findings are a model's judgement. CI proves the tests, not that QA thought of every case.
- The controller cannot tell *why* the first tests fail. The Bench workflow reports a broken
  environment as its own check, listed in `infra_checks`. Read the tests during review.
- If the controller is killed during a run, only the model calls that had finished are counted.
- One controller process serves one repository.
- Links between files come from Python imports, dotted names and paths in documents. JavaScript
  imports are not followed.

## Tests

```sh
pytest -n auto && ruff check . && mypy
```

The tests that run a real Bench are skipped unless you build its image. See
[infra/bench/README.md](infra/bench/README.md).
