# Software Factory

A [Frappe](https://frappe.io) 16 app for the people who decide what ForgeZ builds. They write
requirements on a Frappe site, send them to ForgeZ, and see for each criterion what was done and what
proves it.

The [web dashboard](../../dashboard/README.md) shows how the agents' work goes, one task at a time.
This app adds what comes before and after a task:

- **Requirements** with a project, a priority, a date and acceptance criteria. One requirement can
  become several work orders, each with some of its criteria.
- **Traceability**: a report with one line per criterion, from the requirement to the approval, the
  pull request, CI and QA. It can be exported and printed.
- **Frappe's own tools** on all of it: roles, user permissions per project, lists, saved filters,
  reports and notifications.

## Who owns what

ForgeZ keeps working when this site is down, and nothing here can disagree with it for long.

| Record | Owner |
| --- | --- |
| Factory Project: customer, notes | This site |
| Address of each controller | The site's configuration, on its server |
| Factory Requirement | This site |
| Factory Work Order, Agent Run, Approval, Audit Event | The controller |
| Factory CI Result | Gitea, through the controller |
| Factory Model Policy | `project.yaml`, through the controller |

The site copies the controller's records every minute. Nobody can change a copy, not even
Administrator. A button such as **Approve** asks the controller and changes nothing here; the copy
follows at the next sync. If the copies are lost or the controller was restored from a backup, the
next sync puts them right.

A work order keeps the text it was sent with. While one is open, its requirement's text is locked. If
you change a criterion later, it counts as not done until another work order meets it.

## Set up

You need a Frappe 16 site whose server can reach the controller, and its scheduler and workers
running. ERPNext may be on the same site.

1. Install the app:

   ```sh
   git clone https://github.com/Thunder-BluePhoenix/Forgez.git ~/forgez
   cp -r ~/forgez/apps/software_factory apps/software_factory     # in the Bench folder
   bench pip install -e apps/software_factory
   grep -qx software_factory sites/apps.txt || printf '\nsoftware_factory\n' >> sites/apps.txt
   bench --site SITE install-app software_factory
   bench restart
   ```

2. Add an operator for the site to the project's `project.yaml`, with read access only. Set its
   variable to a new long random value and restart the controller:

   ```yaml
   operators:
     rahul: FORGEZ_TOKEN_RAHUL
     frappe: {token_env: FORGEZ_TOKEN_FRAPPE, access: read}
   ```

3. On the site's server, say which controller each project has. The names are those in `project.yaml`:

   ```sh
   bench --site SITE set-config -p forgez_controllers '{"forge-pilot": "https://forgez.example.com"}'
   bench restart
   ```

   People's sign-ins go to this address, so nobody can change it from a browser, whatever their role.
4. On the site, add a **Factory Project** with the project's name and that token. Saving it checks the
   connection.
5. Give people a role: **Factory Viewer** reads, **Factory User** also writes requirements, and
   **Factory Manager** also manages projects. To limit someone to some projects, give them user
   permissions for those.

The controller listens on `127.0.0.1` only. If the site runs on another machine, put an HTTPS proxy in
front of the controller. Connect only one site to a controller.

After an update of ForgeZ, copy the folder again, then run `bench --site SITE migrate` and
`bench restart`.

## Act in ForgeZ

The first time you press a button such as **Create work order** or **Approve**, the site asks for your
own ForgeZ token, the one for the dashboard. It trades the token for a session of 14 days and keeps only
that, encrypted. So the controller decides what you may do, by your
[access level](../../dashboard/README.md#who-may-do-what), and its audit trail names you and not the
site.

A Frappe role never gives access in ForgeZ. It decides what someone can read on this site.

## Limits

- Copies are up to a minute old, or older if the site's workers stop. A work order then says so. An
  approval is refused if the task has changed since you saw it.
- CI results are read once a minute, so a check that ran on a commit for a shorter time can be missing.
- Whoever runs the site's server can decrypt the sessions on it, and act as those people until they end.
- Releases to staging are not here. Use the dashboard.
- To stop following a project, turn off **Follow this project**. A project with work orders cannot be
  deleted.

## Tests

`pytest tests/test_frappe_app.py` checks the app against the real controller API. The tests in
`software_factory/tests` need a site. This runs them in the
[Bench image](../../infra/bench/README.md), together with a test in a browser:

```sh
FORGE_BENCH_IMAGE=forge-bench:v16.68.0 pytest -n 2 tests/bench/test_software_factory.py
```
