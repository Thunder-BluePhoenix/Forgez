"""Run the controller: ``python -m controller --config project.yaml``."""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn

from adapters.gitea import GiteaClient
from adapters.notify import LogNotifier
from adapters.omp import OmpRunner
from controller.api import create_app
from controller.check import check_models
from controller.config import access_tokens, load_config, secret
from controller.engine import Engine
from controller.service import claim, configuring, keep_private, notify
from controller.store import Store
from controller.workspace import Workspace

log = logging.getLogger("forgez")

TICK_SECONDS = 1


class Server(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started:
            notify("READY=1")


def main() -> None:
    parser = argparse.ArgumentParser(prog="controller", description="ForgeZ controller")
    parser.add_argument("--config", type=Path, default=Path("project.yaml"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--check-models", action="store_true", help="make one small call per model, then exit"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    keep_private()

    with configuring():
        config = load_config(args.config)
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)
    if args.check_models:
        raise SystemExit(0 if check_models(config, OmpRunner(config.omp)) else 1)

    with configuring():
        token = secret(config.gitea.token_env)
        names = {f"operator {name}": who.token_env for name, who in config.operators.items()}
        names["webhook"] = config.gitea.webhook_secret_env
        if config.release:
            names["staging"] = config.release.token_env
        tokens = access_tokens(names)
        operators = {name: tokens[f"operator {name}"] for name in config.operators}
        webhook_secret, staging_token = tokens["webhook"], tokens.get("staging", "")

    lock = claim(config.data_dir, "controller")

    store = Store(config.data_dir / "forgez.db")
    gitea = GiteaClient(config.gitea.url, config.repo, token)
    workspace = Workspace(
        config.data_dir / "mirror.git", gitea.clone_url, config.gitea.bot_user, token
    )
    workers = ThreadPoolExecutor(config.limits.concurrent_writers, "worker")
    engine = Engine(config, store, gitea, workspace, OmpRunner(config.omp), LogNotifier(), workers)
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(TICK_SECONDS):
            engine.tick()

    # Uvicorn raises the signal again once it has stopped. Its default would end this process
    # before the code below has let running agents go.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    ticker = threading.Thread(target=loop, name="engine")
    ticker.start()
    try:
        app = create_app(config, store, engine, webhook_secret, operators, staging_token)
        Server(uvicorn.Config(app, args.host, args.port, access_log=False)).run()
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        engine.stopping = True
        stop.set()
        ticker.join()
        workers.shutdown()
        lock.close()


if __name__ == "__main__":
    main()
