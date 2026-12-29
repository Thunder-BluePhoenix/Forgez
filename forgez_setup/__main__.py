"""The command `forgez`: set up, update and check a ForgeZ machine."""

from __future__ import annotations

import argparse
import os
import subprocess
from collections.abc import Callable
from functools import partial

from controller.new_project import read_env
from forgez_setup import forge, host, projects, settings
from forgez_setup import staging as site
from forgez_setup.host import COMMAND, PROJECT, SetupError, say, step
from forgez_setup.staging import exists as has_site


def machine() -> projects.Project:
    """The first project of a machine that the setup command made."""
    first = projects.load()
    if not settings.SETUP_ENV.exists():
        raise SetupError("this machine was set up by hand, see infra/host/README.md")
    return first


def setup(ask: bool, staging: bool) -> None:
    host.LOG.touch(mode=0o600)
    fresh = not settings.SETUP_ENV.exists()
    if fresh and PROJECT.exists():
        raise SetupError(
            f"{PROJECT} was made by hand. Setup would connect it to a new Gitea, so it changed "
            "nothing. Move /etc/forgez away first if you want that."
        )
    host.preflight(fresh)
    has_staging = staging or (PROJECT.exists() and has_site(projects.load()))
    answers = settings.collect(ask and settings.interactive(), has_staging)

    say("\nSetting up ForgeZ. The first time takes 10 to 30 minutes.\n")
    host.ETC.mkdir(exist_ok=True)
    with step("System packages"):
        host.install_packages()
    with step("Agent runner (Oh My Pi)"):
        host.install_omp()
        host.create_user("forgez", host.STATE)
        host.own(host.BACKUPS, "forgez")
    if PROJECT.exists():
        text = PROJECT.read_text()
    else:
        text = settings.new_project((host.HOME / "project.yaml").read_text(), answers.owner)
    text = settings.change_project(text, forge.URL, answers)
    first = projects.Project(settings.check_project(text).project, first=True)
    if answers.chatgpt:
        first.sign_in()
    settings.save_secrets(answers)
    host.write(PROJECT, text)

    address = forge.address()
    url = f"http://{address}:{forge.PORT}"
    with step("Gitea"):
        forge.start_gitea(address, url)
        forge.open_firewall(address)
        forge.create_owner(answers.owner)
    with step(f"Repository {first.config().repo}"):
        projects.connect_gitea(first, url)
    token = read_env(first.env)[settings.token_name(answers.owner)]
    forge.add_sign_in("Dashboard", "http://localhost:3000", f"token: {token}")
    with step("Test environment (Frappe Bench, about 7 GB)"):
        forge.build_bench()
    with step("Web dashboard"):
        host.build_dashboard()
    with step("Services"):
        projects.install_runner(first, url)
        host.install_units()
        for unit in ["forgez-gitea.socket", *first.units(), "forgez-dashboard"]:
            host.start(unit)
        host.run("systemctl", "start", "forgez-backup")
    further = list(projects.others())
    for project in further:
        if project.by_setup:
            with step(f"Project {project.name}"):
                projects.refresh(project, first, url)
    host.restart_running([project.name for project in further if not project.by_setup])
    if further:
        projects.show_in_dashboard(first)
    # What stops here leaves everything above running.
    for project in (first, *further):
        if has_site(project) or (project.first and (staging or answers.staging)):
            prepare_site(project)

    healthy = check()
    missing = first.missing_models()
    if answers.try_models and not missing:
        healthy = first.try_models() and healthy
    say("\nForgeZ is running." if healthy else "\nForgeZ is set up, but see the problems above.")
    say(f"  Dashboard: http://localhost:3000   Gitea: {forge.URL}")
    if has_site(first):
        say(f"  Staging site: {site.url(first)}")
    say(f"  To see your passwords and token: {COMMAND} sign-in")
    if missing:
        say(f"  No task can run until each model has a key or sign-in: {COMMAND} setup")
    say(f"  To add another product: {COMMAND} project add NAME")
    if not healthy:
        raise SystemExit(1)


def prepare_site(project: projects.Project) -> None:
    with step(f"Staging site of {project.name}"):
        site.prepare(project)
    config = project.config()
    api = forge.Api(config.gitea.url, read_env(settings.SETUP_ENV)["GITEA_TOKEN"])
    if "push:" not in forge.workflow(api, config):
        say(f"  Note: {config.repo} does not run its checks after a merge, and staging waits for")
        say(f"  them. Merge the present templates/forge-pilot/{forge.WORKFLOW} into it.")


def add_project(args: argparse.Namespace) -> None:
    first = machine()
    host.LOG.touch(mode=0o600)
    ask = settings.interactive() and not args.no_questions
    wanted = projects.Wanted(
        args.name,
        args.repo or "",
        args.base_branch or "",
        args.app or "",
        args.erpnext,
        args.monthly_budget,
    )
    project = projects.create(wanted, first)
    count = 1 + len(list(projects.others()))
    if host.memory_gb() < 4 * count + 2:
        say(f"Warning: this machine has {host.memory_gb():.0f} GB of memory for {count} products.")
        say("Each may run a test job of up to 4 GB at the same time.")
    discord = settings.connect_discord() if args.discord and ask else None
    staging = args.staging or (ask and not has_site(project) and settings.ask_staging())
    projects.add(project, first, discord, ask)
    if staging or has_site(project):
        prepare_site(project)

    healthy = check()
    config = project.config()
    say(f"\n{project.name} is added." if healthy else "\nIt is added, but see the problems above.")
    say(f"  Repository: {forge.URL}/{config.repo}   Dashboard: http://localhost:3000")
    if has_site(project):
        say(f"  Staging site: {site.url(project)}. For its password: {COMMAND} sign-in")
    api = forge.Api(config.gitea.url, read_env(settings.SETUP_ENV)["GITEA_TOKEN"])
    if not forge.workflow(api, config):
        say(f"  This repository has no {forge.WORKFLOW} yet, so no task can finish. Copy it and")
        say("  AGENTS.md from /opt/forgez/templates/forge-pilot, and change FORGEZ_APP in it.")
    if project.missing_models():
        again = f"{COMMAND} project add {project.name}"
        say(f"  No task can run until each model has a key or sign-in: {again}")
    if not healthy:
        raise SystemExit(1)


def check() -> bool:
    """Print what works and what does not."""
    first = projects.load()
    token = read_env(settings.SETUP_ENV).get("GITEA_TOKEN", "")
    api = forge.Api(first.config().gitea.url, token)
    good = True

    def show(name: str, works: Callable[[], bool], hint: str) -> None:
        nonlocal good
        fine = host.eventually(works)
        good = good and fine
        say(f"   ok {name}" if fine else f"  BAD {name}. Next: {hint}")

    say()
    show("forgez-gitea.socket", partial(host.active, "forgez-gitea.socket"), logs("forgez-gitea"))
    show("forgez-dashboard", partial(host.active, "forgez-dashboard"), logs("forgez-dashboard"))
    hint = "see `bwrap` in /opt/forgez/infra/host/README.md"
    show("Agents' sandbox starts", host.sandbox_works, hint)
    for project in (first, *projects.others()):
        say(f"\n  {project.name}")
        units = project.units()
        if not project.by_setup:  # its runner may be anywhere
            units.remove(project.unit("runner"))
        for unit in units:
            show(unit, partial(host.active, unit), logs(unit))
        show("Controller answers", project.answers, logs(project.unit("controller")))
        if project.by_setup:
            online = partial(forge.runner_online, api, project.config())
            show("Test runner is connected", online, logs(project.unit("runner")))
        if has_site(project):
            hint = logs(site.container(project))
            show("Staging site answers", partial(site.site_answers, project), hint)
            show("Staging service works", partial(site.service_works, project), hint)
        for model in project.missing_models():
            say(f"  not yet: {model} has no key or sign-in, so no task can run")
        if not project.config().discord:
            say("  not yet: Discord is not connected (optional)")
    return good


def logs(unit: str) -> str:
    return f"{COMMAND} logs {unit}"


def show_logs(unit: str) -> None:
    kind = "container" if unit.startswith("forgez-staging-") and "@" not in unit else "unit"
    if kind == "container":
        subprocess.run(["docker", "logs", "--tail", "50", unit])
    else:
        subprocess.run(["journalctl", "--no-pager", "-n", "50", "-u", unit])


def main() -> None:
    parser = argparse.ArgumentParser(prog="forgez", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    text = "set up this machine, or change keys, sign-ins and Discord"
    command = commands.add_parser("setup", help=text)
    text = "ask nothing; take keys from the environment"
    command.add_argument("--no-questions", action="store_true", help=text)
    text = "prepare a staging site too, where each merge is installed"
    command.add_argument("--staging", action="store_true", help=text)
    text = "add another product, or go on with one that stopped"
    command = commands.add_parser("project", help=text)
    command = command.add_subparsers(dest="action", required=True).add_parser("add", help=text)
    command.add_argument("name", help="small letters, digits and hyphens")
    command.add_argument("--repo", help="organization/repository in Gitea, if not named like it")
    command.add_argument("--base-branch", help="if it is not main")
    command.add_argument("--app", help="the Frappe app in it, if not named like the project")
    command.add_argument("--erpnext", action="store_true", help="the app builds on ERPNext")
    command.add_argument("--monthly-budget", type=float, metavar="USD")
    command.add_argument("--staging", action="store_true", help="prepare a staging site too")
    text = "connect a Discord bot and channel of its own; asks for them"
    command.add_argument("--discord", action="store_true", help=text)
    command.add_argument("--no-questions", action="store_true", help="ask nothing")
    commands.add_parser("update", help="get the newest ForgeZ and restart it")
    command = commands.add_parser("check", help="show what works and what does not")
    text = "also make one small paid call to each model"
    command.add_argument("--models", action="store_true", help=text)
    commands.add_parser("sign-in", help="show your passwords and dashboard token")
    command = commands.add_parser("logs", help="show the last messages of a service")
    command.add_argument("unit", nargs="?", default="forgez-controller")
    args = parser.parse_args()
    try:
        if os.geteuid():
            raise SetupError(f"run it as root: {COMMAND} {args.command}")
        os.umask(0o022)  # each project's own user must be able to read its config
        if args.command == "setup":
            setup(not args.no_questions, args.staging)
        elif args.command == "project":
            add_project(args)
        elif args.command == "update":
            projects.load()
            script = str(host.HOME / "install.sh")
            os.execv("/bin/sh", ["sh", script, "--no-questions"])
        elif args.command == "sign-in":
            projects.load()
            say(settings.SIGN_IN.read_text().strip())
        elif args.command == "logs":
            show_logs(args.unit)
        else:
            good = check()
            if args.models:
                good = all([p.try_models() for p in (projects.load(), *projects.others())]) and good
            raise SystemExit(0 if good else 1)
    except SetupError as error:
        raise SystemExit(f"\nForgeZ setup stopped: {error}") from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("\nStopped. Run the same command again to go on.") from None


if __name__ == "__main__":
    main()
