"""The projects on this machine, and how to add one more."""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx

from controller.config import Config
from controller.new_project import name_ok, next_port, read_env, write_project
from forgez_setup import forge, host, settings
from forgez_setup.host import COMMAND, ETC, PROJECT, SetupError, say, step

PROJECTS = ETC / "projects"
SLOTS = Path("/etc/tmpfiles.d/forgez-slots.conf")
AGENT_SLOTS = "/run/forgez/agents"
DASHBOARD = host.UNITS / "forgez-dashboard.service.d"
FIRST_PORT = 8080
APP = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Project:
    """Where a project has its files, and what its services are called."""

    name: str
    first: bool = False

    @property
    def folder(self) -> Path:
        return ETC if self.first else PROJECTS / self.name

    @property
    def config_file(self) -> Path:
        return self.folder / "project.yaml"

    @property
    def env(self) -> Path:
        return self.folder / "controller.env"

    @property
    def discord_env(self) -> Path:
        return self.folder / "discord.env"

    @property
    def user(self) -> str:
        return "forgez" if self.first else f"forgez-{self.name}"

    @property
    def state(self) -> Path:
        return Path("/var/lib", self.user)

    @property
    def login(self) -> Path:
        return self.state / ".forgez/openai"

    @property
    def port(self) -> int:
        return FIRST_PORT if self.first else int(read_env(self.env)["FORGEZ_PORT"])

    @property
    def made(self) -> dict[str, str]:
        """What setup decided for a further project. Empty if a person made it by hand."""
        return {} if self.first else read_env(self.folder / "setup.env")

    @property
    def by_setup(self) -> bool:
        return self.first or bool(self.made)

    @property
    def app(self) -> str:
        return self.made.get("FORGEZ_APP", forge.PILOT)

    @property
    def runner_config(self) -> str:
        return self.made.get("FORGEZ_RUNNER_CONFIG", forge.RUNNER_CONFIG)

    @property
    def erpnext(self) -> bool:
        return self.runner_config == forge.ERPNEXT_RUNNER_CONFIG

    def unit(self, kind: str) -> str:
        return f"forgez-{kind}" if self.first else f"forgez-{kind}@{self.name}"

    def units(self) -> list[str]:
        services = ["controller", "runner"] + (["discord"] if self.config().discord else [])
        return [*map(self.unit, services), f"{self.unit('backup')}.timer"]

    def config(self) -> Config:
        return settings.check_project(self.config_file.read_text(), self.config_file)

    def answers(self) -> bool:
        try:
            url = f"http://127.0.0.1:{self.port}/healthz"
            return httpx.get(url, timeout=5, trust_env=False).is_success
        except httpx.HTTPError:
            return False

    # Models

    def _omp(self, *command: str) -> list[str]:
        """OMP as the controller's user, with the login that the agents use."""
        env = {"OMP_AUTH_ENCRYPT": "false", "PI_CODING_AGENT_DIR": str(self.login)}
        return host.as_user(self.user, self.state, host.OMP, *command, **env)

    def signed_in(self) -> bool:
        check = self._omp("token", "openai-codex", "--list")
        return self.login.is_dir() and host.works(*check)

    def sign_in(self) -> None:
        host.own(self.login.parent, self.user)
        host.own(self.login, self.user)
        say(f"\nSign in to ChatGPT for {self.name} with the link and code below.\n")
        login = self._omp("login", "openai-codex-device")
        if subprocess.run(login).returncode or not self.signed_in():
            say("The sign-in did not finish. The rest goes on, and you can run this command again.")

    def missing_models(self) -> list[str]:
        return settings.missing_models(self.config(), read_env(self.env), self.signed_in())

    def try_models(self) -> bool:
        say(f"\nOne small call to each model of {self.name}, in the agents' sandbox:")
        unit = ["systemd-run", "--quiet", "--pipe", "--wait", f"--uid={self.user}"]
        unit += [f"--working-directory={host.HOME}", "-p", f"EnvironmentFile={self.env}"]
        check = [str(host.PYTHON), "-m", "controller", "--config", str(self.config_file)]
        return not subprocess.run([*unit, *check, "--check-models"]).returncode


def load() -> Project:
    """The project that the setup command made."""
    if not PROJECT.exists():
        raise SetupError(f"ForgeZ is not set up on this machine yet. Run: {COMMAND} setup")
    return Project(settings.check_project(PROJECT.read_text()).project, first=True)


def others() -> Iterator[Project]:
    for file in sorted(PROJECTS.glob("*/project.yaml")):
        yield Project(file.parent.name)


def connect_gitea(project: Project, url: str) -> None:
    """The project's bot, its repository with an app in it, and the rules for that repository."""
    config = project.config()
    setup = read_env(settings.SETUP_ENV)
    api = forge.Api(url, setup["GITEA_TOKEN"])
    forge.create_bot(config, project.env)
    forge.create_repository(api, config)
    if api.find(f"/repos/{config.repo}")["empty"]:
        login = setup["OWNER"], setup["GITEA_TOKEN"]
        forge.push_template(url, config, *login, project.app, project.erpnext)
    secret = read_env(project.env)[config.gitea.webhook_secret_env]
    forge.protect(api, config, secret, project.port)


def install_runner(project: Project, url: str) -> None:
    if project.first:
        forge.install_runner(project.config(), url)
    else:
        home = forge.RUNNER_HOMES / project.name
        forge.install_runner(project.config(), url, home, project.runner_config, project.name)


def fill_keys(project: Project, first: Project) -> None:
    """Give a project the model keys that it lacks and the first project has."""
    own, known = read_env(project.env), read_env(first.env)
    profiles = project.config().models.values()
    names = {name for profile in profiles for name in profile.credential_env}
    found = {name: known[name] for name in names if not own.get(name) and known.get(name)}
    if found:
        settings.save_env(project.env, **found)


def share_machine(first: Project) -> None:
    """Limit how many agents run at a time in all projects together."""
    if not SLOTS.exists():  # a person may have changed the number
        host.write(SLOTS, (host.HOME / "infra/host/forgez-slots.conf").read_text())
    host.run("systemd-tmpfiles", "--create", SLOTS)
    if first.config().agent_slots:
        return
    text = first.config_file.read_text()
    line = f"agent_slots: {AGENT_SLOTS}\n"
    changed, found = re.subn(r"^# agent_slots:.*\n", line, text, count=1, flags=re.MULTILINE)
    text = changed if found else f"{text.rstrip()}\n\n{line}"
    settings.check_project(text)
    host.write(first.config_file, text)
    host.start(first.unit("controller"))


def show_in_dashboard(first: Project) -> None:
    shown = [p for p in (first, *others()) if p.first or read_env(p.env).get("FORGEZ_PORT")]
    places = [f"{p.name}=http://127.0.0.1:{p.port}" for p in shown]
    text = f"[Service]\nEnvironment=FORGEZ_CONTROLLERS={','.join(places)}\n"
    # "systemctl edit" writes override.conf, which comes after this file and so wins.
    file = DASHBOARD / "forgez-projects.conf"
    if file.exists() and file.read_text() == text:
        return
    DASHBOARD.mkdir(exist_ok=True)
    host.write(file, text)
    host.run("systemctl", "daemon-reload")
    host.start("forgez-dashboard")
    mine = DASHBOARD / "override.conf"
    if mine.exists() and "FORGEZ_CONTROLLERS" in mine.read_text():
        say(f"  {mine} has its own list of projects, so add this one there:\n  {places[-1]}")


@dataclass
class Wanted:
    name: str
    repo: str = ""
    branch: str = ""
    app: str = ""
    erpnext: bool = False
    monthly: float | None = None


def _refuse_differences(project: Project, wanted: Wanted) -> None:
    """A second run goes on with what is there. It does not quietly ignore a changed option."""
    config = project.config()
    pairs = (
        ("--repo", wanted.repo, config.repo),
        ("--base-branch", wanted.branch, config.base_branch),
        ("--app", wanted.app, project.app),
        ("--erpnext", wanted.erpnext, project.erpnext),
        ("--monthly-budget", wanted.monthly, config.limits.max_cost_per_month_usd),
    )
    for option, asked, present in pairs:
        if asked and asked != present:
            raise SetupError(
                f"{project.name} exists already with another {option}: {present or 'none'}."
                f" Nothing was changed. You can edit limits in {project.config_file}"
            )


def _free_port() -> int:
    port = next_port(PROJECTS)
    while host.busy("127.0.0.1", port):
        port += 1
    return port


def create(wanted: Wanted, first: Project) -> Project:
    """Write a new project's files, or find the ones from an earlier run."""
    project = Project(wanted.name)
    if not name_ok(wanted.name) or wanted.name == first.name:
        raise SetupError(
            f"{wanted.name!r} cannot be a project's name. Use up to 24 small letters, digits and"
            " single hyphens, starting with a letter, and no name that ForgeZ uses itself"
        )
    if project.folder.exists():
        if not project.by_setup:
            raise SetupError(f"{project.folder} was made by hand, so nothing was changed")
        _refuse_differences(project, wanted)
        return project

    app = wanted.app or wanted.name.replace("-", "_")
    if not APP.fullmatch(app):
        raise SetupError(f"{app!r} is not the name of a Frappe app")
    base = first.config()
    repo = wanted.repo or f"{base.repo.split('/')[0]}/{wanted.name}"
    taken = {p.config().repo.lower(): p.name for p in (first, *others())}
    if repo.lower() in taken:
        raise SetupError(f"{repo} belongs to {taken[repo.lower()]} already")
    per_task = base.limits.max_cost_per_task_usd
    if wanted.monthly is not None and wanted.monthly < per_task:
        raise SetupError(f"no task could start: one may cost up to {per_task:g} USD")
    PROJECTS.mkdir(exist_ok=True)
    # Complete before it gets its name, so that a run which stops here leaves nothing half made.
    with tempfile.TemporaryDirectory(dir=ETC, prefix=".new-project-") as scratch:
        into = Path(scratch)
        try:
            write_project(
                wanted.name,
                repo,
                first.config_file,
                into,
                _free_port(),
                wanted.branch or "main",
                wanted.monthly,
            )
        except ValueError as error:
            raise SetupError(f"these options do not make a valid project: {error}") from None
        runner = forge.ERPNEXT_RUNNER_CONFIG if wanted.erpnext else forge.RUNNER_CONFIG
        text = f"FORGEZ_APP={app}\nFORGEZ_RUNNER_CONFIG={runner}\n"
        host.write(into / wanted.name / "setup.env", text)
        (into / wanted.name).rename(project.folder)
    return project


def add_discord(project: Project, found: settings.Discord, owner: str) -> None:
    block = settings.discord_block(found, owner, project.port)
    text = settings.set_section(project.config_file.read_text(), "discord", block)
    settings.check_project(text, project.config_file)
    people = {k: v for k, v in read_env(project.env).items() if k.startswith("FORGEZ_TOKEN")}
    settings.save_env(project.discord_env, DISCORD_BOT_TOKEN=found.token, **people)
    host.write(project.config_file, text)


def refresh(project: Project, first: Project, url: str) -> None:
    """Bring a further project up to date after an update or a change of the first one."""
    fill_keys(project, first)
    forge.build_bench(project.runner_config)
    install_runner(project, url)
    for unit in project.units():
        host.start(unit)


def add(project: Project, first: Project, discord: settings.Discord | None, ask: bool) -> None:
    """Every step after its files. Each one does only what is missing."""
    url = f"http://{forge.address()}:{forge.PORT}"
    say(f"\nAdding {project.name}.\n")
    with step("Its own user and settings"):
        host.install_units()
        host.create_user(project.user, project.state)
        host.own(Path("/var/backups", project.user), project.user)
        share_machine(first)
        fill_keys(project, first)
        if discord:
            add_discord(project, discord, read_env(settings.SETUP_ENV)["OWNER"])
    plans = [m for m in project.config().used_models.values() if m.billing == "subscription"]
    if ask and plans and not project.signed_in():
        project.sign_in()  # a login cannot be copied, because each use of it can replace it
    with step(f"Repository {project.config().repo}"):
        connect_gitea(project, url)
    size = "with ERPNext, 10 minutes the first time" if project.erpnext else "Frappe Bench"
    with step(f"Test environment ({size})"):
        forge.build_bench(project.runner_config)
        install_runner(project, url)
    with step("Services"):
        for unit in project.units():
            host.start(unit)
        host.run("systemctl", "start", project.unit("backup"))
        show_in_dashboard(first)
