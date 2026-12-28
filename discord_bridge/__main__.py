"""Run the bridge: ``python -m discord_bridge --config project.yaml``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import NoReturn

import discord

from controller.config import load_config, secret
from controller.service import EXIT_CONFIG, claim, configuring
from discord_bridge.bot import Bridge
from discord_bridge.client import Controller
from discord_bridge.links import Links


def refuse(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(EXIT_CONFIG)


def main() -> None:
    parser = argparse.ArgumentParser(prog="discord_bridge", description="ForgeZ Discord bridge")
    parser.add_argument("--config", type=Path, default=Path("project.yaml"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    with configuring():
        config = load_config(args.config)
        if config.discord is None:
            refuse(f"{args.config} has no discord section")
        settings = config.discord
        token = secret(settings.token_env)
        tokens = {
            name: secret(config.operators[name].token_env) for name in settings.users.values()
        }
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)
    lock = claim(config.data_dir, "discord")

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
        refuse(f"Discord refused the token in {settings.token_env}")
    except discord.Forbidden:
        refuse(
            "Discord refused access. Is the bot in the server, invited with the"
            " applications.commands scope, and is guild_id right?"
        )
    finally:
        lock.close()


if __name__ == "__main__":
    main()
