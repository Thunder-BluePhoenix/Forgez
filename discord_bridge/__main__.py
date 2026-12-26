"""Run the bridge: ``python -m discord_bridge --config project.yaml``."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
from pathlib import Path

import discord

from controller.config import load_config, secret
from discord_bridge.bot import Bridge
from discord_bridge.client import Controller
from discord_bridge.links import Links


def main() -> None:
    parser = argparse.ArgumentParser(prog="discord_bridge", description="ForgeZ Discord bridge")
    parser.add_argument("--config", type=Path, default=Path("project.yaml"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    config = load_config(args.config)
    if config.discord is None:
        raise SystemExit(f"{args.config} has no discord section")
    settings = config.discord
    token = secret(settings.token_env)
    tokens = {name: secret(config.operators[name]) for name in settings.users.values()}

    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.chmod(0o700)
    lock = (config.data_dir / "discord.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another Discord bridge is already running") from None

    async def run() -> None:
        controller = Controller(settings.controller_url, tokens)
        links = Links(config.data_dir / "discord.db")
        try:
            async with Bridge(config, controller, links) as bridge:
                await bridge.start(token)
        finally:
            await controller.close()
            links.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except discord.LoginFailure:
        raise SystemExit(f"Discord refused the token in {settings.token_env}") from None
    except discord.Forbidden:
        raise SystemExit(
            "Discord refused access. Is the bot in the server, invited with the"
            " applications.commands scope, and is guild_id right?"
        ) from None


if __name__ == "__main__":
    main()
