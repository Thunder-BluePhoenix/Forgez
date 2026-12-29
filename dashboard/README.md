# ForgeZ dashboard

A web page for the people who run ForgeZ, made for a phone first. It shows each project's board, what
waits for a person, how each task runs, the evidence for its pull request, and what the agents spend.
From it you can write, approve, pause, retry and cancel tasks, and approve or reject what is on
staging. You cannot merge or deploy to production.

It is a Next.js app that keeps no data. Your browser talks only to it, and it talks to the
controller, which owns every task and decides what each person may do.

## Try it with sample tasks

You need Node 22 or newer and the Python setup from the [main README](../README.md#by-hand).

```sh
python -m tests.demo --port 8080 &          # from the repository's root
cd dashboard && npm ci && npm run build
FORGEZ_CONTROLLERS=pilot=http://127.0.0.1:8080 PORT=3000 npm start
```

Open <http://127.0.0.1:3000> and sign in with `demo-approve`, `demo-work` or `demo-read`.

## Run it with your controller

`FORGEZ_CONTROLLERS` is the only setting: `name=address`, separated by commas for several projects.
A name is only a label in the page's address, so use the project's own name. On a server, follow
[the operating guide](../infra/host/README.md#web-dashboard).

## Who may do what

People sign in with their operator token. Give each person a level under `operators` in the
project's `project.yaml`:

```yaml
operators:
  rahul: FORGEZ_TOKEN_RAHUL # short for access: approve
  asha: { token_env: FORGEZ_TOKEN_ASHA, access: work }
  client: { token_env: FORGEZ_TOKEN_CLIENT, access: read }
```

| Access    | Allows                                                                                                                                   |
| --------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `read`    | See everything in the project                                                                                                            |
| `work`    | Also write drafts; pause, resume, recheck and cancel tasks; ask for a review; try a release again; pause the project or stop every agent |
| `approve` | Also approve a draft, retry a stopped task, add budget, approve or reject a release, and resume the project                              |

- **The controller enforces this**, for the API and Discord as well. The dashboard only leaves out
  buttons that would be refused.
- **Several projects.** One sign-in opens each project whose controller knows the token.
- **Sessions.** The browser gets a session that ends after 14 days or at sign-out, in a cookie that
  scripts cannot read. The token itself is not kept. To end all of a person's sessions, change
  their token and restart the controller.

## Change it

```sh
npm run dev                                 # needs FORGEZ_CONTROLLERS too
npm run typecheck && npm run format
npm run build && npm test                   # real browser, real controller, sample tasks
```

The tests start both servers themselves. Set `PYTHON` if `python` is not the one with ForgeZ
installed, and run `npx playwright install chromium` once.
