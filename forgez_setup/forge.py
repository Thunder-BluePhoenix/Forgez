"""Gitea, its repository and its CI runner on this machine."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

from controller.config import QA_CHECK, Config
from controller.new_project import new_app, read_env
from forgez_setup.host import (
    ETC,
    HOME,
    SetupError,
    as_user,
    busy,
    create_user,
    own,
    run,
    tree,
    works,
    write,
)
from forgez_setup.settings import SETUP_ENV, SIGN_IN, save_env

GITEA_IMAGE = (
    "gitea/gitea:28.5.0-rootless"
    "@sha256:90653821ae0010ec43d8cc186521dc4a967f24c48b28cece3200468e5409da06"
)
RUNNER_IMAGE = (
    "gitea/runner:6.2.1@sha256:cb9bf40fc1909f1443920a6970ebfa084a1285f2df0cbef884018a373ef0bbf0"
)
CONTAINER = "forgez-gitea"
PORT = 3001
# The address for people and the controller. See infra/host/forgez-gitea.service.
URL = f"http://localhost:{PORT}"
ADDRESS_ENV = ETC / "gitea.env"
DATA = Path("/var/lib/forgez-gitea")
RUNNER = Path("/usr/local/bin/gitea-runner")
RUNNER_HOME = Path("/var/lib/forgez-runner")
# The runners of further projects. They share one user, which may use Docker.
RUNNER_HOMES = Path("/var/lib/forgez-runners")
RUNNER_CONFIG = "runner-config.yaml"
ERPNEXT_RUNNER_CONFIG = "runner-config-erpnext.yaml"
WORKFLOW = ".gitea/workflows/bench.yml"
PILOT = "forge_pilot"
EVENTS = [
    "pull_request",
    "pull_request_sync",
    "pull_request_review_approved",
    "pull_request_review_rejected",
    "pull_request_review_comment",
    "workflow_run",
]


def address() -> str:
    """Docker's own address on this machine. CI containers can reach it, other machines cannot."""
    format = "{{(index .IPAM.Config 0).Gateway}}"
    found = run("docker", "network", "inspect", "bridge", "--format", format).strip()
    if not re.fullmatch(r"[\d.]+", found):
        raise SetupError("Docker's default network has no address")
    return found


def start_gitea(host: str, url: str) -> None:
    write(ADDRESS_ENV, f"GITEA_ADDRESS={host}:{PORT}\n")
    settings = {
        "server__HTTP_ADDR": host,
        "server__HTTP_PORT": str(PORT),
        "server__ROOT_URL": f"{URL}/",
        "server__DISABLE_SSH": "true",
        "security__INSTALL_LOCK": "true",
        "service__DISABLE_REGISTRATION": "true",
        "service__REQUIRE_SIGNIN_VIEW": "true",
        "webhook__ALLOWED_HOST_LIST": "loopback",
    }
    options = [part for k, v in settings.items() for part in ("--env", f"GITEA__{k}={v}")]
    options += ["--volume", f"{DATA}/data:/var/lib/gitea", "--volume", f"{DATA}/config:/etc/gitea"]
    # The host's network, so that webhooks reach the controller without opening its port.
    options += ["--network", "host", "--restart", "unless-stopped"]
    wanted = hashlib.sha256(json.dumps([GITEA_IMAGE, *options]).encode()).hexdigest()
    label = '{{index .Config.Labels "forgez.config"}}'
    exists = works("docker", "container", "inspect", CONTAINER)
    if exists and run("docker", "inspect", "--format", label, CONTAINER).strip() == wanted:
        run("docker", "start", CONTAINER)
    else:
        run("docker", "pull", GITEA_IMAGE)
        if exists:  # its data is in DATA, not in the container
            run("docker", "rm", "--force", CONTAINER)
        elif busy(host, PORT):
            raise SetupError(f"another program uses port {PORT}, which Gitea needs")
        # Gitea runs as user 1000, which may be a person here, so only root may enter DATA.
        DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
        DATA.chmod(0o700)
        for name in ("data", "config"):
            (DATA / name).mkdir(mode=0o700, exist_ok=True)
            shutil.chown(DATA / name, 1000, 1000)
        named = ["--name", CONTAINER, "--label", f"forgez.config={wanted}"]
        run("docker", "run", "--detach", *named, *options, GITEA_IMAGE)
    for _ in range(60):
        try:
            if httpx.get(f"{url}/api/healthz", trust_env=False, timeout=5).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise SetupError(f"Gitea did not start. See: docker logs {CONTAINER}")


def open_firewall(host: str) -> None:
    """Let CI containers reach Gitea if ufw is on. Docker takes its networks from this range."""
    if not shutil.which("ufw") or "Status: active" not in run("ufw", "status"):
        return
    rule = ["from", "172.16.0.0/12", "to", host, "port", str(PORT), "proto", "tcp"]
    run("ufw", "allow", *rule)


def gitea(*command: str) -> str:
    base = ["docker", "exec", CONTAINER, "gitea", "--config", "/etc/gitea/app.ini"]
    return run(*base, *command, private=True)


def _found(output: str, pattern: str) -> str:
    match = re.search(pattern, output)
    if not match:
        raise SetupError("Gitea answered in a form this setup does not know")
    return match[1]


def _create(login: str, *options: str) -> str:
    """Create an account and return its password."""
    account = ["--username", login, "--email", f"{login}@forgez.invalid"]
    secret = ["--random-password", "--random-password-length", "24", "--must-change-password=false"]
    output = gitea("admin", "user", "create", *account, *secret, *options)
    return _found(output, r"generated random password is '(.+)'")


def _token(login: str, scopes: str) -> str:
    name = f"forgez-{int(time.time())}"
    options = ["--username", login, "--token-name", name, "--scopes", scopes, "--raw"]
    return _found(gitea("admin", "user", "generate-access-token", *options), r"\b([0-9a-f]{40})\b")


def accounts() -> set[str]:
    return {line.split()[1] for line in gitea("admin", "user", "list").splitlines()[1:]}


def create_owner(owner: str) -> None:
    """The owner's account, and the setup's own token for it."""
    if owner not in accounts():
        password = _create(owner, "--admin")
        write(SIGN_IN, f"Gitea\n  {URL}\n  user: {owner}\n  password: {password}\n", 0o600)
    if not read_env(SETUP_ENV).get("GITEA_TOKEN"):
        save_env(SETUP_ENV, GITEA_TOKEN=_token(owner, "all"))


def create_robot(login: str, env: Path, variable: str, scopes: str) -> None:
    """An account for a program, and its token in the file that the program reads."""
    if login not in accounts():
        _create(login)
    if not read_env(env).get(variable):
        save_env(env, **{variable: _token(login, scopes)})


def create_bot(config: Config, env: Path) -> None:
    scopes = "write:repository,write:issue"
    create_robot(config.gitea.bot_user, env, config.gitea.token_env, scopes)


class Api:
    """Gitea's API as the owner."""

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self.http = httpx.Client(
            base_url=f"{url}/api/v1",
            headers={"Authorization": f"token {token}"},
            timeout=30,
            transport=transport,
            trust_env=False,
        )

    def find(self, path: str) -> Any:
        """The answer, or None if there is no such thing."""
        response = self.http.get(path)
        return None if response.status_code == 404 else self._checked(response).json()

    def send(self, method: str, path: str, **body: Any) -> None:
        self._checked(self.http.request(method, path, json=body))

    @staticmethod
    def _checked(response: httpx.Response) -> httpx.Response:
        if response.is_error:
            path = response.request.url.path
            raise SetupError(f"Gitea refused {path}: {response.status_code} {response.text[:300]}")
        return response


def create_repository(api: Api, config: Config) -> None:
    organization, name = config.repo.split("/")
    if api.find(f"/orgs/{organization}") is None:
        api.send("POST", "/orgs", username=organization, visibility="private")
    if api.find(f"/repos/{config.repo}") is None:
        options = {"private": True, "default_branch": config.base_branch}
        api.send("POST", f"/orgs/{organization}/repos", name=name, **options)
    let_in(api, config, config.gitea.bot_user, "write")


def let_in(api: Api, config: Config, login: str, permission: str) -> None:
    api.send("PUT", f"/repos/{config.repo}/collaborators/{login}", permission=permission)


def workflow(api: Api, config: Config) -> str:
    """The CI workflow on the base branch, or nothing if there is none."""
    path = f"/repos/{config.repo}/contents/{WORKFLOW}?ref={config.base_branch}"
    found = api.find(path)
    return base64.b64decode(found["content"]).decode() if found else ""


def push_template(
    url: str, config: Config, owner: str, token: str, app: str = PILOT, erpnext: bool = False
) -> None:
    """Fill the new repository with the pilot app, or with a new app made from it."""
    login = base64.b64encode(f"{owner}:{token}".encode()).decode()
    env = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {login}",
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    for role in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{role}_NAME": owner, f"GIT_{role}_EMAIL": f"{owner}@forgez.invalid"}
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch, "app")
        template = HOME / "templates/forge-pilot"
        if app == PILOT:
            shutil.copytree(template, folder)
        else:
            new_app(app, folder, config.base_branch, erpnext, template)
        run("git", "init", "-q", "-b", config.base_branch, cwd=folder)
        run("git", "add", "--all", cwd=folder)
        run("git", "commit", "-q", "-m", f"Start {app}", cwd=folder, env=env)
        run("git", "push", f"{url}/{config.repo}.git", config.base_branch, cwd=folder, env=env)


def protect(api: Api, config: Config, webhook_secret: str, port: int = 8080) -> None:
    """Only a person can merge, and only what CI and QA have passed."""
    repo = f"/repos/{config.repo}"
    if api.find(f"{repo}/branch_protections/{config.base_branch}") is None:
        api.send(
            "POST",
            f"{repo}/branch_protections",
            rule_name=config.base_branch,
            enable_push=False,
            required_approvals=1,
            dismiss_stale_approvals=True,
            block_on_rejected_reviews=True,
            enable_merge_whitelist=True,
            merge_whitelist_usernames=config.gitea.reviewers,
            enable_status_check=True,
            status_check_contexts=[*config.required_checks, *config.infra_checks, QA_CHECK],
        )
    webhook = f"http://127.0.0.1:{port}/webhooks/gitea"
    hooks = api.find(f"{repo}/hooks?limit=50") or []
    if not any(hook["config"].get("url") == webhook for hook in hooks):
        settings = {"url": webhook, "content_type": "json", "secret": webhook_secret}
        hook = {"type": "gitea", "active": True, "events": EVENTS, "config": settings}
        api.send("POST", f"{repo}/hooks", **hook)


def bench_image(runner_config: str = RUNNER_CONFIG) -> str:
    """The image that the runner's label names."""
    text = (HOME / "infra/bench" / runner_config).read_text()
    labels = yaml.safe_load(text)["runner"]["labels"]
    return str(labels[0]).split("docker://", 1)[1]


def build_bench(runner_config: str = RUNNER_CONFIG) -> None:
    image, source = bench_image(runner_config), tree("infra/bench")
    label = '{{index .Config.Labels "forgez.source"}}'
    if works("docker", "image", "inspect", image):
        if run("docker", "image", "inspect", "--format", label, image).strip() == source:
            return
    folder = HOME / "infra/bench"
    options = ["--label", f"forgez.source={source}", "--tag", image]
    if "erpnext" in image:
        options += ["--build-arg", "APPS=erpnext"]
    run("docker", "build", *options, "--file", folder / "Containerfile", folder)


def install_runner(
    config: Config,
    url: str,
    home: Path = RUNNER_HOME,
    runner_config: str = RUNNER_CONFIG,
    name: str = "forgez",
) -> None:
    """A runner takes the jobs of one repository only."""
    if RUNNER_IMAGE.split("@")[0].split(":")[1] not in _version():
        run("docker", "pull", RUNNER_IMAGE)
        copy = run("docker", "create", RUNNER_IMAGE).split()[-1]
        try:
            run("docker", "cp", f"{copy}:/usr/local/bin/gitea-runner", RUNNER)
        finally:
            run("docker", "rm", copy)
        RUNNER.chmod(0o755)
    create_user("forgez-runner", RUNNER_HOME, "docker")
    own(home, "forgez-runner")
    registration = home / ".runner"
    if registration.exists():
        known = json.loads(registration.read_text())
        if known["address"] != url:  # Docker has a new address since the last run
            registration.write_text(json.dumps(known | {"address": url}, indent=2))
        return
    token = _found(
        gitea("actions", "generate-runner-token", "--scope", config.repo), r"(\w{30,})\s*$"
    )
    options = [
        "--no-interactive",
        "--config",
        str(HOME / "infra/bench" / runner_config),
        "--instance",
        url,
        "--token",
        token,
    ]
    register = [str(RUNNER), "register", *options, "--name", name]
    run(*as_user("forgez-runner", home, *register), private=True)


def _version() -> str:
    return run(RUNNER, "--version") if RUNNER.exists() else ""


def runner_online(api: Api, config: Config) -> bool:
    found = api.find(f"/repos/{config.repo}/actions/runners") or {}
    return any(runner["status"] != "offline" for runner in found.get("runners") or [])


def add_sign_in(title: str, *lines: str) -> None:
    """Add how to sign in to something, once."""
    present = SIGN_IN.read_text() if SIGN_IN.exists() else ""
    if title not in present.splitlines():
        text = "".join(f"  {line}\n" for line in lines)
        write(SIGN_IN, f"{present}\n{title}\n{text}".lstrip(), 0o600)
