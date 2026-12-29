# Operate ForgeZ on a server

These systemd units keep the controller, the Discord bridge and the web dashboard running, and back
up the databases every day. They need Linux with systemd 254 or newer and Python 3.13 or newer. Ubuntu 26.04 has both.

| File | Purpose |
| --- | --- |
| `forgez-controller.service` | The controller and its agents |
| `forgez-discord.service` | The Discord bridge |
| `forgez-dashboard.service` | The web dashboard |
| `forgez-runner.service` | The CI runner, if the one command set up this machine |
| `forgez-gitea.socket`, `.service` | Gitea on `localhost:3001`, if the one command set up this machine |
| `forgez-backup.service`, `.timer` | A daily backup of both databases |
| `forgez-controller@`, `forgez-discord@`, `forgez-backup@` | The same for [each further project](#several-projects) |
| `forgez-slots.conf` | How many agents may run at a time in all projects together |

## One command

`install.sh` in the root of this repository does all the steps on this page, and installs Gitea and
its runner too. It is for a new machine: it stops if `/etc/forgez/project.yaml` was made by hand.

| What | Where |
| --- | --- |
| Your Gitea password and dashboard token | `/etc/forgez/sign-in.txt`, only for root |
| Settings and secrets | `/etc/forgez/` |
| Gitea, in the container `forgez-gitea` | `/var/lib/forgez-gitea/` |
| The output of each setup command | `/var/log/forgez-setup.log` |

- **Run it again at any time.** It keeps your edits to `project.yaml`, your secrets and your data, and
  does only what is missing. It restarts the services, which puts a running task back in the queue.
- **Only this machine can open it.** The dashboard is on `localhost:3000` and Gitea on
  `localhost:3001`. From another computer, open an SSH tunnel with
  `ssh -L 3000:localhost:3000 -L 3001:localhost:3001 SERVER`, or see
  [Web dashboard](#web-dashboard) for a proxy.
- **CI shares the machine.** Jobs run code that agents wrote, in containers without extra rights.
  They can reach the network and Gitea's sign-in page, but not the controller. Use a machine that
  holds nothing else of value. For a stronger wall, put the runner on
  [a machine of its own](../bench/README.md#set-up).
- **Gitea is not in the daily backup.** See [how to back it up](#back-up-and-restore).
- **Nobody can skip the checks.** Gitea refuses a merge without green CI, QA and an approval, also from
  you as its administrator. For an emergency, turn that off under **Branches** in the repository's
  settings. The next `forgez setup` or `forgez update` turns it on again.
- **Without a terminal**, `--no-questions` takes `FORGEZ_OWNER`, `ANTHROPIC_API_KEY` and
  `OPENAI_API_KEY` from the environment: `curl ... | sudo -E bash -s -- --no-questions`.

### On a Mac or Windows

ForgeZ needs systemd, `bubblewrap` and Linux containers. So the same command makes an Ubuntu 26.04 just
for ForgeZ, and everything on this page is inside it.

| | macOS | Windows |
| --- | --- | --- |
| Ubuntu runs in | A virtual machine made with [Lima](https://lima-vm.io) | WSL, as the distribution `ForgeZ` |
| It takes | 4 processors, 8 GB of memory, up to 80 GB of disk | Up to half of the memory, unless your `.wslconfig` says otherwise |
| Starts | When you log in | When you sign in |
| Open a shell in it | `LIMA_HOME=~/.forgez/vm ~/.forgez/lima-*/bin/limactl shell forgez` | `wsl -d ForgeZ` |

- **Agents cannot see your files.** No folder of the Mac is shared. In WSL, the Windows drives and
  Windows programs are turned off for this distribution. WSL is still a weaker wall than a separate
  machine, because all distributions share one kernel.
- **It stops when the computer sleeps.** Tasks go on when it wakes up. For work around the clock, use a
  server.
- **To remove it with all its data**, first copy what you need. On a Mac: `forgez stop`, then
  `LIMA_HOME=~/.forgez/vm ~/.forgez/lima-*/bin/limactl delete forgez`. On Windows:
  `wsl --unregister ForgeZ`.

## Set up by hand

ForgeZ also needs Git and `bubblewrap`. Run these as root, from a clone of this repository.

1. Create the user and its directories, and install the code:

   ```sh
   useradd --system --home-dir /var/lib/forgez --shell /usr/sbin/nologin forgez
   install -d -o forgez -g forgez -m 700 /var/lib/forgez /var/backups/forgez
   install -d /etc/forgez
   git clone . /opt/forgez
   python3 -m venv /opt/forgez/.venv
   /opt/forgez/.venv/bin/pip install '/opt/forgez[discord]'
   ```

2. Copy `project.yaml` to `/etc/forgez/`. In it, set `data_dir: /var/lib/forgez/data` and uncomment
   `backups`. Install OMP outside `/home`, which the service cannot see. If it is not under `/usr`,
   list it in `sandbox.read_only`.
3. Write the secrets, one `NAME=value` per line, to files that only root can read. systemd passes
   them to the service.
   - `/etc/forgez/controller.env`: everything in `.env.example` except the Discord token.
   - `/etc/forgez/discord.env`: `DISCORD_BOT_TOKEN` and the operator tokens.

   ```sh
   chmod 600 /etc/forgez/*.env
   ```

4. If a model uses a subscription, log in as the service's user. `~` is `/var/lib/forgez`:

   ```sh
   sudo -u forgez -H env OMP_AUTH_ENCRYPT=false \
     PI_CODING_AGENT_DIR=/var/lib/forgez/.forgez/openai omp login openai-codex-device
   ```

5. Install and start the units. Leave out `forgez-discord` if you do not use Discord.

   ```sh
   cp infra/host/*.service infra/host/*.timer /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now forgez-controller forgez-discord forgez-backup.timer
   systemctl start forgez-backup          # the first backup, now
   ```

6. Check that agents can run in their sandbox inside the service:

   ```sh
   systemd-run --pipe --wait --uid=forgez --working-directory=/opt/forgez \
     -p EnvironmentFile=/etc/forgez/controller.env \
     /opt/forgez/.venv/bin/python -m controller --config /etc/forgez/project.yaml --check-models
   ```

   This makes one small paid call per model. If `bwrap` reports `setting up uid map: Permission
   denied`, the system does not allow it to create user namespaces, which Ubuntu restricts with
   AppArmor. Allow it for `bwrap` with an AppArmor profile, not for every program.

## Web dashboard

It needs Node 22 or newer, outside `/home`. As root:

```sh
cd /opt/forgez/dashboard && npm ci && npm run build
cp /opt/forgez/infra/host/forgez-dashboard.service /etc/systemd/system/
systemctl edit forgez-dashboard        # if your project or its port is not the one in the unit
systemctl daemon-reload && systemctl enable --now forgez-dashboard
```

In `systemctl edit`, set your own projects:

```ini
[Service]
Environment=FORGEZ_CONTROLLERS=migratez=http://127.0.0.1:8080,adhyayan=http://127.0.0.1:8081
```

It listens on `127.0.0.1:3000`. To reach it from a phone, put an HTTPS proxy in front of it, for
example Caddy, which also passes on Gitea's webhooks:

```
forgez.example.com {
	handle /webhooks/* {
		reverse_proxy 127.0.0.1:8080
	}
	handle {
		reverse_proxy 127.0.0.1:3000
	}
}
```

Another proxy must send `X-Forwarded-Proto` and the public host name, or commands are refused and the
cookie is not limited to HTTPS. Keep port 3000 and the controller's port closed to the outside. If
only you use it, a private network such as a VPN is safer than a public address.

After an update of ForgeZ, build again and run `systemctl restart forgez-dashboard`.

## Several projects

Each further product gets a controller of its own, with its own Linux user, database, secrets, bot
account, budget and backups. No project can read another's files, and a stop, a crash or a spent
budget in one does not touch the others. The dashboard shows them all.

1. Copy the units. Set how many agents this machine can run at a time, one line for each in
   `forgez-slots.conf`:

   ```sh
   cp infra/host/*@.* /etc/systemd/system/ && systemctl daemon-reload
   cp infra/host/forgez-slots.conf /etc/tmpfiles.d/
   systemd-tmpfiles --create /etc/tmpfiles.d/forgez-slots.conf
   ```

   Set `agent_slots: /run/forgez/agents` in the `project.yaml` of the first project and restart it.
   New projects copy that. Free slots go to whichever project asks first, so keep
   `concurrent_writers` below the number of slots, or one project can take them all.

2. Write the new project's files, as root in `/opt/forgez`:

   ```sh
   .venv/bin/python -m controller.new_project adhyayan --repo products/adhyayan \
     --from /etc/forgez/project.yaml --monthly-budget 50 --app /root/adhyayan
   ```

   It takes the models, limits and checks from the first project. It also copies people's operator
   tokens, so that one sign-in opens both, and the model keys. For a separate bill, or to revoke
   one project alone, give each project its own keys. `--app` writes a new Frappe app from the
   template, ready to push. For an app that exists, leave `--app` out, or use it to get
   `.gitea/workflows/bench.yml` and `AGENTS.md` to copy.

3. Follow the steps it prints. They create the user, the bot, the webhook and the services. If a
   model uses a subscription, log in once more as `forgez-NAME`, with
   `/var/lib/forgez-NAME/.forgez/openai` as the directory.

4. Give the project a CI runner of its own: register it with a token from the settings of the
   project's repository in Gitea, not with one for all of Gitea. It then takes no other project's
   jobs. A project you trust less belongs on a runner on another machine.

5. For Discord, create a second app and bot, and give the project its own channel. Two projects
   cannot share a bot, because each bridge refuses commands from other channels. Add a `discord`
   section with `controller_url: http://127.0.0.1:PORT`, write `discord.env` next to the project's
   `controller.env`, and start `forgez-discord@NAME`.

The rest of this page applies to each project, with its own names: `forgez-controller@NAME`,
`/etc/forgez/projects/NAME/`, `/var/lib/forgez-NAME/` and `/var/backups/forgez-NAME/`. An emergency
stop covers one project. To stop them all, run `systemctl stop 'forgez-controller*'`.

## How it behaves

- **Crash or kill:** systemd ends what is left of the agents and starts the controller again after 5
  seconds. If it keeps failing, the delay grows to 5 minutes. The interrupted task runs again.
- **Hang:** the engine reports in as it works. After 10 minutes of silence systemd restarts it.
- **Stop or restart:** running agents end and their tasks go back in the queue. No run is counted as
  a failure.
- **Wrong config or missing secret:** the service stops with status 78 and the reason in its log. Fix
  it, then `systemctl restart` it.

Logs: `journalctl -u forgez-controller -f`. For an uptime check from another machine, watch
`GET /healthz`. ForgeZ cannot report that its whole machine is off.

## Alerts

Each alert is sent once when it starts and once when it has been over for 5 minutes. It goes to
Discord and to the log. The limits are under `alerts` in `project.yaml`.

| Alert | What ForgeZ does itself | What to check |
| --- | --- | --- |
| Tasks wait for an agent | Nothing | The reason in the message; long runs under `leases` in `/metrics` |
| Agent run stopped, not recovered | Asks Gitea whether its commit arrived, then queues the task | Whether Gitea answers |
| CI has not finished | Reads the status every 30 seconds, and stops the task after `ci_timeout_minutes` | The runner in Gitea |
| Disk, memory or load | Starts no new agent | Old containers and files on this machine |
| Something keeps failing | Keeps trying. Starts no agent while Gitea is away | The error in the message |
| This month's budget does not cover a task | Starts no run of that task | Raise `max_cost_per_month_usd` and restart, or wait for the next month |
| Bridge stopped reading | Keeps all updates for later | `systemctl status forgez-discord` |
| Staging service stopped asking for work | Offers the release until the service returns | `systemctl status forgez-staging` on its machine |
| `main` has a commit nobody listed merged | Does not send it to staging | Who can push to `main` in Gitea |
| Old or missing backup | Nothing | `systemctl status forgez-backup` |

A task that uses up its repairs or its budget stops and asks for a person in its own thread.
The machine limits cover only this machine. Watch a separate CI runner there.

## Security incident

1. `/forge_halt` in Discord, or `POST /project/halt`. Every agent ends and none starts. Old agent
   output is no longer deleted.
2. Revoke what an agent or a thief could use: the bot's token in Gitea, the model keys or login, and
   the Discord token. Stopping ForgeZ does not make a stolen key useless.
3. Keep the evidence. Run `systemctl start forgez-backup`, then copy the archive, `/var/lib/forgez/data/runs`
   and the output of `journalctl -u forgez-controller` to another machine.
4. When it is safe, put new secrets in place, restart the services, and run `/forge_resume` with
   `whole_project`. Tasks that were running need `/forge_retry`.

## Back up and restore

The daily archive holds both databases and `project.yaml`, with checksums. It does not hold secrets,
OMP logins or agent output. It does hold task text and CI output, so treat it as private. Copy
`/var/backups/forgez` to another machine, and back up Gitea as well. If the one command set up this
machine, this stops Gitea for a few seconds. ForgeZ waits for it and goes on by itself, but a CI job
that runs at that moment may fail:

```sh
docker stop forgez-gitea
(umask 077 && tar -C /var/lib -czf /var/backups/forgez-gitea-$(date -u +%Y%m%dT%H%M%SZ).tar.gz forgez-gitea)
docker start forgez-gitea
```

The archive holds all code, and secrets such as password hashes. To restore it, stop Gitea, move
`/var/lib/forgez-gitea` away, unpack the archive in `/var/lib` as root and start Gitea. For another
Gitea, use [its own procedure](https://docs.gitea.com/administration/backup-and-restore/).

Make a backup before each update of ForgeZ. An update may add columns to the database.

To restore, use only an archive that you know. The checksums find damage, not tampering.

```sh
systemctl stop forgez-controller forgez-discord
recovery() {
  systemd-run --pipe --wait --uid=forgez --working-directory=/opt/forgez \
    -p EnvironmentFile=/etc/forgez/controller.env \
    /opt/forgez/.venv/bin/python -m controller.recovery "$@" --config /etc/forgez/project.yaml
}
recovery restore /var/backups/forgez/forgez-20261226T000000Z.tar.gz
recovery reconcile
systemctl start forgez-controller forgez-discord
```

- `restore` moves the present databases to `replaced-<time>` in the data directory, and holds all
  agent runs.
- `reconcile` compares each open task with its branch and pull request in Gitea. Merged tasks become
  `MERGED`. A task that does not match stops, with what to do next as its reason. It changes nothing
  in Gitea and is safe to repeat.
- Tasks created after the backup are lost, but their numbers are not used again. What tasks spent
  after the backup is lost too, so their budgets look less used than they are.

Then look at the stopped tasks, and allow runs again with `/forge_resume` and `whole_project`, or
`POST /project/resume`.

## Recovery drill

Do this on a test repository after the first setup and after each larger change.

1. **Kill a run.** While a task is `RUNNING`:
   `systemctl kill -s KILL --kill-whom=main forgez-controller`. The task must still show in
   `/forge_status`, its attempt must be `lost`, and it must run again.
2. **Repeat an event.** In the webhook's settings in Gitea, redeliver a `workflow_run` delivery for a
   failed run, twice. The task must still have one repair.
3. **Send old news.** In Gitea, rerun the CI job of an older commit so that it passes. The task must not
   move to `REVIEW_PENDING`.
4. **Fail repeatedly.** Approve a task whose criteria contradict each other. It must end in
   `ESCALATED`, and no agent may start after that.
5. **Restore.** Restore a ForgeZ backup and a Gitea backup on a separate machine without access to the
   real Gitea, and run `reconcile` there. Every open task must be listed as matching or stopped.

## First real run

The automatic tests and the drill above use a stand-in for the models and for Discord. Do these steps
once with the real ones. They need your accounts, and the task costs up to `max_cost_per_task_usd`.

1. **Models.** `sudo forgez check --models` makes one small call to each model in the agents' sandbox. Each
   line must start with `ok`.
2. **Discord.** `/forge_status` must answer you. Then use it from an account without the ForgeZ role, and
   from another channel. Both must be refused.
3. **One task.** Use `/forge_task` in the channel:
   - Title: `Normalize ledger names`
   - Requirement: `Add normalize_name(value) in forge_pilot/normalize.py. It cleans a ledger name.`
   - Criteria, one per line: `Spaces at both ends are removed`, `Spaces inside become one`,
     `Upper and lower case stay as they are`, `A blank name raises ValueError`

   A thread for the task must open. Approve the task there.
4. **The loop.** In the thread, CI must fail on the first commit and pass on a later one. The task must
   then reach `REVIEW_PENDING` with a finding from QA for each criterion.
5. **Review.** Open the pull request in Gitea. Read the tests first, then the change and the job logs.
   Before you approve, **Merge** must be blocked. Approve and merge it. The thread must say `MERGED`.
6. **Costs.** Compare the cost on the dashboard's Usage page with what the providers show for that hour.
