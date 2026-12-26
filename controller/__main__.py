"""Run the controller: ``python -m controller --config project.yaml``."""

from __future__ import annotations

import argparse
import fcntl
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn

from adapters.gitea import GiteaClient
from adapters.notify import LogNotifier
from adapters.omp import OmpRunner
from controller.api import create_app
from controller.check import check_models
from controller.config import load_config, secret
from controller.engine import Engine
from controller.store import Store
from controller.workspace import Workspace

TICK_SECONDS = 1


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

    config = load_config(args.config)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.chmod(0o700)
    if args.check_models:
        raise SystemExit(0 if check_models(config, OmpRunner(config.omp)) else 1)

    token = secret(config.gitea.token_env)
    operators = {name: secret(variable) for name, variable in config.operators.items()}
    webhook_secret = secret(config.gitea.webhook_secret_env)

    lock = (config.data_dir / "controller.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"another controller is already using {config.data_dir}") from None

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

    ticker = threading.Thread(target=loop, name="engine")
    ticker.start()
    try:
        app = create_app(config, store, engine, webhook_secret, operators)
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
    finally:
        engine.stopping = True
        stop.set()
        ticker.join()
        workers.shutdown()


if __name__ == "__main__":
    main()
