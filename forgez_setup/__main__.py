"""The command `forgez`: set up, update and check a ForgeZ machine."""

from __future__ import annotations

import argparse
import os
import subprocess
from collections.abc import Callable
from functools import partial

import httpx

from controller.config import Config
from forgez_setup import forge, host, settings
from forgez_setup.host import COMMAND, PROJECT, SetupError, say, step

LOGIN = host.STATE / ".forgez/openai"
SERVICES = [
    "forgez-gitea.socket",
    "forgez-controller",
    "forgez-runner",
    "forgez-dashboard",
    "forgez-backup.timer",
]


def omp(*command: str) -> list[str]:
    """OMP as the controller's user, with the login that the agents use."""
    env = {"OMP_AUTH_ENCRYPT": "false", "PI_CODING_AGENT_DIR": str(LOGIN)}
    return host.as_user("forgez", host.STATE, host.OMP, *command, **env)


def signed_in() -> bool:
    return LOGIN.is_dir() and host.works(*omp("token", "openai-codex", "--list"))


def sign_in() -> None:
    host.own(LOGIN.parent, "forgez")
    host.own(LOGIN, "forgez")
    say("\nSign in to ChatGPT with the link and code below.\n")
    if subprocess.run(omp("login", "openai-codex-device")).returncode or not signed_in():
        say("The sign-in did not finish. Everything else goes on, and you can run setup again.")


def try_models() -> bool:
    say("\nOne small call to each model, in the agents' sandbox:")
    unit = ["systemd-run", "--quiet", "--pipe", "--wait", "--uid=forgez"]
    unit += [f"--working-directory={host.HOME}"]
    unit += ["-p", f"EnvironmentFile={settings.CONTROLLER_ENV}"]
    check = [str(host.PYTHON), "-m", "controller", "--config", str(PROJECT), "--check-models"]
    return not subprocess.run([*unit, *check]).returncode


def controller_answers() -> bool:
    try:
        url = "http://127.0.0.1:8080/healthz"
        return httpx.get(url, timeout=5, trust_env=False).is_success
    except httpx.HTTPError:
        return False


def load() -> Config:
    if not PROJECT.exists():
        raise SetupError(f"ForgeZ is not set up on this machine yet. Run: {COMMAND} setup")
    return settings.check_project(PROJECT.read_text())


def setup(ask: bool) -> None:
    host.LOG.touch(mode=0o600)
    first = not settings.SETUP_ENV.exists()
    if first and PROJECT.exists():
        raise SetupError(
            f"{PROJECT} was made by hand. Setup would connect it to a new Gitea, so it changed "
            "nothing. Move /etc/forgez away first if you want that."
        )
    host.preflight(first)
    answers = settings.collect(ask and settings.interactive())

    say("\nSetting up ForgeZ. The first time takes 10 to 30 minutes.\n")
    host.ETC.mkdir(exist_ok=True)
    with step("System packages"):
        host.install_packages()
    with step("Agent runner (Oh My Pi)"):
        host.install_omp()
        host.create_user("forgez", host.STATE)
        host.own(host.BACKUPS, "forgez")
    if answers.chatgpt:
        sign_in()
    settings.save_secrets(answers)

    address = forge.address()
    url = f"http://{address}:{forge.PORT}"
    if PROJECT.exists():
        text = PROJECT.read_text()
    else:
        text = settings.new_project((host.HOME / "project.yaml").read_text(), answers.owner)
    text = settings.change_project(text, forge.URL, answers)
    config = settings.check_project(text)
    host.write(PROJECT, text)

    with step("Gitea"):
        forge.start_gitea(address, url)
        forge.open_firewall(address)
        forge.create_accounts(answers.owner, config.gitea.bot_user)
    known = settings.read_env(settings.CONTROLLER_ENV)
    token = settings.read_env(settings.SETUP_ENV)["GITEA_TOKEN"]
    api = forge.Api(url, token)
    with step(f"Repository {config.repo}"):
        forge.create_repository(api, config)
        if api.find(f"/repos/{config.repo}")["empty"]:
            forge.push_template(url, config, answers.owner, token)
        forge.protect(api, config, known["GITEA_WEBHOOK_SECRET"])
    forge.save_dashboard_token(known[settings.token_name(answers.owner)])
    with step("Test environment (Frappe Bench, about 7 GB)"):
        forge.build_bench()
    with step("Web dashboard"):
        host.build_dashboard()
    with step("Services"):
        forge.install_runner(config, url)
        host.install_units()
        for unit in SERVICES + (["forgez-discord"] if config.discord else []):
            host.start(unit)
        host.restart_projects()
        host.run("systemctl", "start", "forgez-backup")

    healthy = check()
    missing = settings.missing_models(config, signed_in())
    if answers.try_models and not missing:
        healthy = try_models() and healthy
    say("\nForgeZ is running." if healthy else "\nForgeZ is set up, but see the problems above.")
    say(f"  Dashboard: http://localhost:3000   Gitea: {forge.URL}")
    say(f"  To see your password and token: {COMMAND} sign-in")
    if missing:
        say(f"  No task can run until each model has a key or sign-in: {COMMAND} setup")
    if not healthy:
        raise SystemExit(1)


def check() -> bool:
    """Print what works and what does not."""
    config = load()
    token = settings.read_env(settings.SETUP_ENV).get("GITEA_TOKEN", "")
    api = forge.Api(config.gitea.url, token)

    def runner() -> bool:
        try:
            return forge.runner_online(api, config)
        except httpx.HTTPError:
            return False

    units = SERVICES + (["forgez-discord"] if config.discord else [])
    checks: list[tuple[str, Callable[[], bool], str]] = [
        (unit, partial(host.active, unit), f"{COMMAND} logs {unit}") for unit in units
    ]
    checks += [
        ("Controller answers", controller_answers, f"{COMMAND} logs forgez-controller"),
        ("Test runner is connected", runner, f"{COMMAND} logs forgez-runner"),
        (
            "Agents' sandbox starts",
            host.sandbox_works,
            "see `bwrap` in /opt/forgez/infra/host/README.md",
        ),
    ]
    say()
    good = True
    for name, works, hint in checks:
        fine = host.eventually(works)
        good = good and fine
        say(f"   ok {name}" if fine else f"  BAD {name}. Next: {hint}")
    for model in settings.missing_models(config, signed_in()):
        say(f"  not yet: {model} has no key or sign-in, so no task can run")
    if not config.discord:
        say("  not yet: Discord is not connected (optional)")
    return good


def main() -> None:
    parser = argparse.ArgumentParser(prog="forgez", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    text = "set up this machine, or change keys, sign-ins and Discord"
    command = commands.add_parser("setup", help=text)
    text = "ask nothing; take keys from the environment"
    command.add_argument("--no-questions", action="store_true", help=text)
    commands.add_parser("update", help="get the newest ForgeZ and restart it")
    command = commands.add_parser("check", help="show what works and what does not")
    text = "also make one small paid call to each model"
    command.add_argument("--models", action="store_true", help=text)
    commands.add_parser("sign-in", help="show your Gitea password and dashboard token")
    command = commands.add_parser("logs", help="show the last messages of a service")
    command.add_argument("unit", nargs="?", default="forgez-controller")
    args = parser.parse_args()
    try:
        if os.geteuid():
            raise SetupError(f"run it as root: {COMMAND} {args.command}")
        if args.command == "setup":
            setup(ask=not args.no_questions)
        elif args.command == "update":
            load()
            script = str(host.HOME / "install.sh")
            os.execv("/bin/sh", ["sh", script, "--no-questions"])
        elif args.command == "sign-in":
            load()
            say(settings.SIGN_IN.read_text().strip())
        elif args.command == "logs":
            subprocess.run(["journalctl", "--no-pager", "-n", "50", "-u", args.unit])
        else:
            good = check()
            if args.models:
                good = try_models() and good
            raise SystemExit(0 if good else 1)
    except SetupError as error:
        raise SystemExit(f"\nForgeZ setup stopped: {error}") from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("\nStopped. Run the same command again to go on.") from None


if __name__ == "__main__":
    main()
