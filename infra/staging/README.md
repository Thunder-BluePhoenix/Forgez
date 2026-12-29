# Release to staging

After a person merges, ForgeZ tests the merged commit again, deploys it to a staging site, checks it
there and waits for a person to approve it. Nothing here deploys to production, and agents have no
part in it.

```
a reviewer merges -> CHECKING -> READY -> DEPLOYING -> APPROVAL_PENDING -> APPROVED or REJECTED
                        |                     |
                        +------ FAILED <------+
```

| State | What happens |
| --- | --- |
| `CHECKING` | CI runs the Bench gates on the merged commit itself |
| `READY` | The staging service takes it when it is free |
| `DEPLOYING` | Backup, new code, migration, restart and checks on staging |
| `APPROVAL_PENDING` | It is on staging. A person tries it, then approves or rejects it |
| `FAILED` | The reason says what went wrong and how staging was left |
| `SUPERSEDED` | A newer merge took its place |

Decide in the dashboard under **Releases**, with the button in Discord or `/forge_release`, or with
`POST /releases/{id}/approve`. An approval names the exact commit, and needs `approve` access.

## Who can do what

- **The staging service** is a separate process with its own user, token and config. Only it can
  reach the staging site. Its token can take a release and report on it, and nothing else.
- **The controller** has no access to staging. It offers a commit, and the service then asks Gitea
  itself whether a listed reviewer merged it.
- **Agents** have none of these credentials.
- **Production** is up to you. See [After the approval](#after-the-approval).

## One command

On a machine that the [one-command setup](../../README.md#one-command) made, this prepares everything,
with a new site:

```sh
sudo forgez setup --staging                  # for the first product
sudo forgez project add adhyayan --staging   # for a new or present other one
```

The site is at `http://localhost:3100`, or 3101 for the second product and so on. `forgez sign-in` shows
its password. From then on, **each merge by a listed reviewer is installed there**.

The site is a whole Bench in a container, `forgez-staging-NAME`, with its own database, web server and
background jobs. It is made from the image that CI uses, so both have the same Frappe and ERPNext. It
sends no emails, and the setup wizard is already filled in with a made-up company.

| What | Where |
| --- | --- |
| The site, its database, backups, artifacts and logs | `/var/lib/forgez-staging-sites/NAME/` |
| Settings and tokens | `/etc/forgez/staging/NAME/`. Your `smoke_paths` and limits in `staging.yaml` stay |
| What runs in it | `docker exec forgez-staging-NAME supervisorctl status` |
| Its messages | `forgez logs forgez-staging-NAME` |

- **What merged code can reach there:** the site, the network, Gitea's sign-in page and, through one
  socket, its own project's controller. It cannot reach other projects, or files of this machine.
  The container may use 4 GB of memory and 1024 processes and threads.
- **After an update of ForgeZ or Frappe,** `forgez update` makes a new container, installs the deployed
  version of the app in it and migrates the site. The data stays. If that fails, the site stays in
  maintenance mode, and `forgez logs forgez-staging-NAME` says why.
- **It is not in the daily backup.** Its own backup before each deployment is on the same disk.
- **To remove it,** delete `release` from the project's `project.yaml` and restart its controller. Then
  run this, and delete the two directories in the table:

  ```sh
  docker rm -f forgez-staging-NAME && docker network rm forgez-staging-NAME
  systemctl disable --now forgez-staging-link@NAME.socket
  ```

## Set up by hand

You need a Bench with one site that is only for staging, with the same Frappe and ERPNext versions as
the CI image. It can be on another machine than ForgeZ. Use made-up or cleaned data in it, because
code that was just merged runs there.

1. **CI after a merge.** Copy the present `templates/forge-pilot/.gitea/workflows/bench.yml` to your
   repository. It now also runs on `main`.
2. **Mark the site.** The service refuses a site without this mark, and a Bench with a second site:

   ```sh
   bench --site staging.example.com set-config forgez_staging 1
   ```

3. **Gitea.** Create an account `forgez-staging` with read access to the repository, and a token for
   it with the scope `read:repository`.
4. **The controller.** Uncomment `release` in `project.yaml`, and add `FORGEZ_STAGING_TOKEN` with a
   long random value to its secrets. Restart it.
5. **The staging machine.** As root, with Python 3.13 or newer:

   ```sh
   git clone https://github.com/Thunder-BluePhoenix/Forgez /opt/forgez
   python3 -m venv /opt/forgez/.venv && /opt/forgez/.venv/bin/pip install /opt/forgez
   install -d /etc/forgez && cp /opt/forgez/infra/staging/staging.yaml /etc/forgez/
   cp /opt/forgez/infra/staging/forgez-staging.service /etc/systemd/system/
   install -m 600 /dev/null /etc/forgez/staging.env
   ```

   If ForgeZ already runs on this machine, only the two `cp` lines and the last one are needed. Fill
   in `staging.yaml`. Put the same `FORGEZ_STAGING_TOKEN` in `staging.env`, and Gitea's token as
   `GITEA_READ_TOKEN`. In the unit, check `User` and `PATH`.

   On another machine, the service must reach the controller through HTTPS or a private network.
   Pass on only the addresses under `/staging`.
6. **Try it.** This changes nothing on the site:

   ```sh
   systemctl daemon-reload
   systemd-run --pipe --wait --uid=frappe --working-directory=/opt/forgez \
     -p EnvironmentFile=/etc/forgez/staging.env -p StateDirectory=forgez-staging \
     -E PATH="$PATH" /opt/forgez/.venv/bin/python -m staging --config /etc/forgez/staging.yaml --check
   systemctl enable --now forgez-staging
   ```

If the newest commit on `main` is a merge by a listed reviewer, it is released right away. Otherwise
the next merge is the first release.

## What a deployment does

1. **Check the commit:** it is on `main`, a listed reviewer merged it, and it contains what staging
   has now.
2. **Make the artifact:** one tar file of the commit, kept in `artifacts/`. Staging installs the app
   from this file. Its SHA-256 is part of the release.
3. **Back up** the database, and test that the file can be read.
4. **Install:** maintenance mode on, the app's code replaced, its Python and Node packages installed,
   its assets built.
5. **Migrate** with `bench migrate`, or `bench install-app` the first time. Then restart, and
   maintenance mode off.
6. **Check:** the app is installed, every patch ran, and the site answers on `smoke_paths`.

The folder `apps/<app>` belongs to the service. What was there before the first deployment is kept in
`replaced/`. Later changes made there by hand are lost. Each command's output is in `logs/`.

`/project/pause` and the emergency stop also hold back new deployments.

## When it fails

- **Before the migration,** the old code is put back and the site opens again.
- **From the migration on,** nothing is put back, because old code may not work on a changed database.
  The site stays in maintenance mode, in which Frappe lets people read but not write. The release
  names the backup from just before.
- **If the service or its machine stops** in the middle, the release fails and says at which step. It
  does not start again by itself.

Usually you fix the cause with a new task. Its merge continues from where staging stands. To repeat
the same commit, use **Try again on staging**.

To go back to the data from before, on the staging machine:

```sh
bench --site staging.example.com --force restore /var/lib/forgez-staging/backups/R-012-.../...-database.sql.gz
```

If the one command made the site, run this in the container instead:

```sh
docker exec -it forgez-staging-NAME bash
mariadb -e 'DROP DATABASE staging; CREATE DATABASE staging'
zcat /data/service/backups/R-012-.../...-database.sql.gz | mariadb staging
```

The first way asks for the password of the database administrator, and needs the program `file` (`apt install
file`). Both throw away everything that was entered on staging after that backup. They restore the
database only: the backup does not hold uploaded files, and the code and maintenance mode stay as they
are until the next deployment.

**No release can promise a way back.** Reinstalling old code does not undo what a patch did to the
data, and restoring a backup loses what people entered since. Prefer changes that old code can also
work with, and try the restore before you need it.

## After the approval

An approval is a record: who approved which commit and which artifact, and when. A person then takes
it to production:

1. Compare the file with the release: `sha256sum artifacts/<app>-<commit>.tar`. Or deploy the same
   commit from Gitea.
2. Read the patches that the release lists. They will run on real data, which is larger and less tidy
   than staging.
3. Make a backup of production and copy it to another machine. Know how long a restore takes.
4. Deploy with the procedure you use now, and check it.

## Limits

- Merged code runs as the same user as the staging service. Code written to deceive could read the
  service's two tokens or fake a passing check. It still could not approve a release or change the
  repository.
- The checks open a few pages. They do not replace trying the change yourself.
- One staging site for each controller. A new merge replaces what is on staging, also while someone
  still looks at it. Pause the project to hold it back.
- Artifacts are kept until you delete them, and the last 10 database backups (`keep_backups`).
