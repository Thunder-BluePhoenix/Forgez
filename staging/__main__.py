"""Run the staging service: ``python -m staging --config staging.yaml``."""

from __future__ import annotations

import argparse
import logging
import signal
from collections.abc import Callable
from pathlib import Path

import httpx

from adapters.gitea import GiteaClient
from controller.config import secret
from controller.service import claim, configuring
from controller.workspace import GitError, Workspace
from staging.config import StagingConfig, load
from staging.deploy import Begin, Deployment, Failed, Result
from staging.service import Service


def check(controller: httpx.Client, deployment: Deployment) -> bool:
    """Try each thing the service depends on, and change nothing."""

    def site() -> None:
        deployment.log.parent.mkdir(exist_ok=True)
        deployment.check_site()

    parts: list[tuple[str, Callable[[], object]]] = [
        ("controller", lambda: controller.get("/staging").raise_for_status()),
        ("Gitea", lambda: deployment.gitea.branch(deployment.config.gitea.base_branch)),
        ("repository", deployment.workspace.fetch),
        ("staging site", site),
    ]
    good = True
    for name, attempt in parts:
        try:
            attempt()
        except (httpx.HTTPError, GitError, Failed, OSError) as error:
            good = False
            print(f"FAILED  {name}: {error}")
        else:
            print(f"ok      {name}")
    return good


def main() -> None:
    parser = argparse.ArgumentParser(prog="staging", description="ForgeZ staging service")
    parser.add_argument("--config", type=Path, default=Path("staging.yaml"))
    parser.add_argument("--check", action="store_true", help="test the setup, change nothing, exit")
    text = "put the deployed version into a new Bench that has the same site, then exit"
    parser.add_argument("--rebuild", action="store_true", help=text)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    with configuring():
        config: StagingConfig = load(args.config)
        token, gitea_token = secret(config.token_env), secret(config.gitea.token_env)
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)

    source = config.gitea
    socket = config.controller_socket
    controller = httpx.Client(
        base_url=config.controller_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        trust_env=False,
        transport=httpx.HTTPTransport(uds=str(socket)) if socket else None,
    )
    gitea = GiteaClient(source.url, source.repo, gitea_token)
    workspace = Workspace(config.data_dir / "mirror.git", gitea.clone_url, source.user, gitea_token)

    def deploy(sha: str, name: str, begin: Begin) -> Result:
        return Deployment(config, gitea, workspace, name, begin).run(sha)

    lock = claim(config.data_dir, "staging")
    if args.check:
        trial = Deployment(config, gitea, workspace, "check", lambda *_: None)
        raise SystemExit(0 if check(controller, trial) else 1)
    if args.rebuild:
        try:
            Deployment(config, gitea, workspace, "rebuild", lambda *_: None).rebuild()
        except (Failed, OSError) as error:
            raise SystemExit(f"{error}. The site stays in maintenance mode") from None
        return
    service = Service(config.data_dir, controller, deploy)
    # A deployment that already changes the site goes on to its end.
    signal.signal(signal.SIGTERM, lambda *_: service.stop.set())
    signal.signal(signal.SIGINT, lambda *_: service.stop.set())
    try:
        service.run(config.poll_seconds)
    finally:
        lock.close()


if __name__ == "__main__":
    main()
