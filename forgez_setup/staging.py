"""A staging site for a project: a whole Frappe Bench in a container of its own.

It is made from the image that CI uses, so both have the same Frappe. The staging service runs
inside it, next to the site. infra/staging/README.md says what is in it and what it can reach.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import time
from pathlib import Path

import httpx
import yaml

from controller.config import Config
from controller.new_project import read_env
from forgez_setup import forge, host, settings
from forgez_setup.host import COMMAND, ETC, HOME, SetupError, run, tree, works, write
from forgez_setup.projects import Project
from staging.config import StagingConfig

FOLDER = ETC / "staging"
# Not /var/lib/forgez-staging, which a staging service that was set up by hand uses.
DATA = Path("/var/lib/forgez-staging-sites")
SOCKETS = Path("/run/forgez/staging")
FIRST_PORT = 3100
SOURCES = (
    "infra/bench",
    "infra/staging/site",
    "staging",
    "controller",
    "adapters",
    "pyproject.toml",
)
READY_MINUTES = 30
STOP_SECONDS = 900  # a deployment that already changes the site goes on to its end
TOKEN = "FORGEZ_STAGING_TOKEN"


def folder(project: Project) -> Path:
    return FOLDER / project.name


def exists(project: Project) -> bool:
    return (folder(project) / "staging.yaml").exists()


def container(project: Project) -> str:
    return f"forgez-staging-{project.name}"


def port(project: Project) -> int:
    """The same number inside and outside, so that the site's own links work in both places."""
    return FIRST_PORT + project.port - 8080


def url(project: Project) -> str:
    return f"http://localhost:{port(project)}"


def release_block(config: Config, staging_url: str) -> str:
    """The checks that run once more on the merged commit. Their names end with the event."""

    def after_merge(names: list[str]) -> list[str]:
        return [re.sub(r"\(pull_request\)$", "(push)", name) for name in names]

    section = {
        "checks": after_merge(config.required_checks),
        "infra_checks": after_merge(config.infra_checks),
        "staging_url": staging_url,
    }
    return yaml.safe_dump({"release": section}, sort_keys=False, width=200)


def service_config(project: Project, gitea: str, present: str = "") -> str:
    """The staging service's config. A person's own changes to the other settings stay."""
    config = project.config()
    known = yaml.safe_load(present) if present else {"smoke_paths": ["/login"]}
    known |= {
        "controller_url": "http://controller",
        "controller_socket": "/run/forgez/controller.sock",
        "gitea": {
            "url": gitea,
            "repo": config.repo,
            "base_branch": config.base_branch,
            "user": f"{project.name}-staging",
            "reviewers": config.gitea.reviewers,
        },
        "data_dir": "/data/service",
        "bench": "/home/frappe/bench",
        "site": f"{project.name}.staging",
        "app": project.app,
        "site_url": url(project),
        "restart": ["supervisorctl", "restart", "bench:*"],
    }
    try:
        StagingConfig.model_validate(known)
    except ValueError as error:
        raise SetupError(f"{folder(project)}/staging.yaml is not valid: {error}") from None
    text = "# Made by the command forgez. It keeps your smoke_paths and limits.\n"
    return text + yaml.safe_dump(known, sort_keys=False)


def _build(project: Project) -> str:
    """The Bench image with a web server and the staging service added. Returns its ID."""
    bench = forge.bench_image(project.runner_config)
    image = f"forgez-staging:{'erpnext' if project.erpnext else 'frappe'}"
    source = hashlib.sha256("".join(map(tree, SOURCES)).encode()).hexdigest()
    label = '{{index .Config.Labels "forgez.staging"}}'
    known = works("docker", "image", "inspect", image)
    if not known or run("docker", "image", "inspect", "--format", label, image).strip() != source:
        options = ["--build-arg", f"BENCH={bench}", "--label", f"forgez.staging={source}"]
        file = HOME / "infra/staging/site/Containerfile"
        run("docker", "build", *options, "--tag", image, "--file", file, HOME)
    return run("docker", "image", "inspect", "--format", "{{.Id}}", image).strip()


def _write_files(project: Project, gitea: str) -> None:
    place = folder(project)
    for path in (FOLDER, place):
        path.mkdir(mode=0o700, exist_ok=True)
    env = place / "staging.env"
    login = f"{project.name}-staging"
    forge.create_robot(login, env, "GITEA_READ_TOKEN", "read:repository")
    api = forge.Api(gitea, read_env(settings.SETUP_ENV)["GITEA_TOKEN"])
    forge.let_in(api, project.config(), login, "read")
    token = read_env(project.env).get(TOKEN) or secrets.token_urlsafe(32)
    settings.save_env(env, **{TOKEN: token})
    password = place / "admin-password"
    if not password.exists():
        write(password, secrets.token_urlsafe(18), 0o600)
    write(place / "link.env", f"CONTROLLER_ADDRESS=127.0.0.1:{project.port}\n")
    # Last, because it is what says that this project has a staging site.
    file = place / "staging.yaml"
    write(file, service_config(project, gitea, file.read_text() if file.exists() else ""))


def _connect_controller(project: Project) -> None:
    """Make the controller offer releases. It restarts only if something changed."""
    token = read_env(folder(project) / "staging.env")[TOKEN]
    changed = read_env(project.env).get(TOKEN) != token
    if changed:
        settings.save_env(project.env, **{TOKEN: token})
    config = project.config()
    if config.release is None:
        block = release_block(config, url(project))
        text = settings.set_section(project.config_file.read_text(), "release", block)
        settings.check_project(text, project.config_file)
        write(project.config_file, text)
        changed = True
    if changed:
        host.start(project.unit("controller"))


def _start(project: Project, image: str) -> None:
    name, place = container(project), folder(project)
    DATA.mkdir(mode=0o700, exist_ok=True)  # its files belong to users who may be people here
    data = DATA / project.name
    data.mkdir(exist_ok=True)
    number = port(project)
    settings_ = {
        "FORGEZ_SITE": f"{project.name}.staging",
        "FORGEZ_APP": project.app,
        "FORGEZ_PORT": str(number),
    }
    options = [part for key, value in settings_.items() for part in ("--env", f"{key}={value}")]
    if not works("docker", "network", "inspect", name):  # so that sites cannot see each other
        run("docker", "network", "create", name)
    options += ["--network", name]
    options += ["--publish", f"127.0.0.1:{number}:{number}", "--memory", "4g"]
    options += ["--pids-limit", "1024"]  # as for CI jobs, which build the same app
    options += ["--volume", f"{data}:/data", "--volume", f"{place}:/etc/forgez-staging:ro"]
    options += ["--volume", f"{SOCKETS / project.name}:/run/forgez:ro"]
    options += ["--security-opt", "no-new-privileges", "--restart", "unless-stopped"]
    options += ["--log-opt", "max-size=10m", "--stop-timeout", str(STOP_SECONDS)]
    files = [(place / file).read_text() for file in ("staging.yaml", "staging.env")]
    wanted = hashlib.sha256(json.dumps([image, *options, *files]).encode()).hexdigest()
    label = '{{index .Config.Labels "forgez.config"}}'
    present = works("docker", "container", "inspect", name)
    if present and run("docker", "inspect", "--format", label, name).strip() == wanted:
        run("docker", "start", name)
        return
    if present:  # what must stay is in DATA, not in the container
        run("docker", "stop", name)
        run("docker", "rm", name)
    elif host.busy("127.0.0.1", number):
        raise SetupError(f"another program uses port {number}, which the staging site needs")
    named = ["--name", name, "--hostname", name, "--label", f"forgez.config={wanted}"]
    run("docker", "run", "--detach", *named, *options, image)


def _status(project: Project, program: str) -> str:
    """What supervisor in the container says about one program, such as RUNNING."""
    ask = ["docker", "exec", container(project), "supervisorctl", "status", program]
    said = subprocess.run(ask, capture_output=True, text=True).stdout
    found = re.search(rf"^{re.escape(program)}\s+([A-Z]+)", said, re.MULTILINE)
    return found[1] if found else ""


def _wait(project: Project) -> None:
    name = container(project)
    end = time.monotonic() + READY_MINUTES * 60
    while not works("docker", "exec", name, "test", "-e", "/run/forgez-ready"):
        failed = _status(project, "prepare") in ("EXITED", "FATAL")
        if failed and not works("docker", "exec", name, "test", "-e", "/run/forgez-ready"):
            log = (DATA / project.name / "prepare.log").read_text(errors="replace")
            said = "\n".join(line[-300:] for line in log.splitlines()[-25:])
            raise SetupError(f"the staging site could not be made:\n{said}")
        if time.monotonic() > end:
            raise SetupError(f"the staging site is not ready. See: {COMMAND} logs {name}")
        time.sleep(2)


def prepare(project: Project) -> None:
    """Make the staging site, or bring it up to date. It is safe to run again."""
    if project.config().release and not exists(project):
        raise SetupError(
            f"{project.config_file} already has a release section that was written by hand, so its"
            " staging site was left alone. Remove the section first if you want one made here"
        )
    image = _build(project)
    _write_files(project, f"http://{forge.address()}:{forge.PORT}")
    _connect_controller(project)
    host.start(f"forgez-staging-link@{project.name}.socket")
    _start(project, image)
    _wait(project)
    password = (folder(project) / "admin-password").read_text()
    login = ("user: Administrator", f"password: {password}")
    forge.add_sign_in(f"Staging site of {project.name}", url(project), *login)


def site_answers(project: Project) -> bool:
    try:
        return httpx.get(f"{url(project)}/api/method/ping", timeout=20, trust_env=False).is_success
    except httpx.HTTPError:
        return False


def service_works(project: Project) -> bool:
    """The service runs, and can reach the controller from inside the container."""
    reach = ["curl", "-fsS", "--max-time", "10", "--unix-socket", "/run/forgez/controller.sock"]
    link = works("docker", "exec", container(project), *reach, "http://controller/healthz")
    return link and _status(project, "staging") == "RUNNING"
