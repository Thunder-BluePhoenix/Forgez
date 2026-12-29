"""The Discord bridge: the real client library, a local Discord, and the real controller API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import discord
import httpx
import pytest
from discord.gateway import DiscordWebSocket
from discord.http import Route
from yarl import URL

from adapters.omp import RunResult, Status
from controller.api import create_app
from controller.config import Discord
from discord_bridge import bot, text
from discord_bridge.client import Controller
from discord_bridge.links import Links
from tests import test_releases
from tests.conftest import FIX, GREEN, RED, Factory
from tests.fake_discord import (
    CHANNEL,
    EPHEMERAL,
    GUILD,
    OTHER_CHANNEL,
    OTHER_GUILD,
    RAHUL,
    ROLE,
    STRANGER,
    FakeDiscord,
)


class World:
    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.discord = FakeDiscord()
        self.bridge: bot.Bridge

    @asynccontextmanager
    async def bot(self) -> AsyncIterator[bot.Bridge]:
        """One run of the bridge process. Links on disk survive to the next run."""
        settings = Discord(guild_id=GUILD, channel_id=CHANNEL, role_id=ROLE, users={RAHUL: "rahul"})
        config = self.factory.config.model_copy(update={"discord": settings})
        app = create_app(
            config, self.factory.store, self.factory.engine, "s", {"rahul": "rahul-token"}
        )
        controller = Controller("http://c", {"rahul": "rahul-token"}, httpx.ASGITransport(app))
        links = Links(config.data_dir / "discord.db")
        async with bot.Bridge(config, controller, links) as bridge:
            self.bridge = bridge
            running = asyncio.create_task(bridge.start("token"))
            async with asyncio.timeout(10):
                while not bridge.is_ready():
                    if running.done():
                        running.result()
                    await asyncio.sleep(0.01)
            await bridge.poll()  # note where the audit trail starts
            yield bridge
        await asyncio.wait([running])
        links.close()

    async def new_task(self, title: str = "Normalize names") -> int:
        """Fill in the form, and return the new task's thread."""
        form = await self.discord.command("forge_task")
        assert form["type"] == 9
        reply = await self.discord.submit(form, title, "Trim names", "- Blank is rejected\n\n")
        assert "is a draft" in reply["content"]
        return int(reply["content"].split("<#")[1].split(">")[0])


FOLLOW = bot.Bridge._follow
Scenario = Callable[[World], Awaitable[None]]


@pytest.fixture
def play(factory: Factory, monkeypatch: pytest.MonkeyPatch) -> Callable[[Scenario], None]:
    # The tests call poll() themselves, so that each step is deterministic.
    monkeypatch.setattr(bot, "POLL_SECONDS", 3600)
    monkeypatch.setattr(bot.Bridge, "_follow", lambda self: asyncio.sleep(3600))

    def run(scenario: Scenario) -> None:
        async def main() -> None:
            world = World(factory)
            async with world.discord:
                monkeypatch.setattr(Route, "BASE", world.discord.url)
                gateway = URL(world.discord.url.replace("http", "ws")) / "gateway"
                monkeypatch.setattr(DiscordWebSocket, "DEFAULT_GATEWAY", gateway)
                await scenario(world)

        asyncio.run(main())

    return run


def test_a_task_from_form_to_merge(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            assert {c["name"] for c in chat.commands} == {
                "forge_approve",
                "forge_cancel",
                "forge_halt",
                "forge_pause",
                "forge_recheck",
                "forge_release",
                "forge_resume",
                "forge_retry",
                "forge_review",
                "forge_status",
                "forge_task",
            }
            assert chat.intents == discord.Intents(guilds=True).value  # no message access
            thread = await world.new_task()
            assert chat.threads[thread]["name"] == "FZ-001 Normalize names"
            assert factory.task["state"] == "DRAFT"
            assert factory.task["created_by"] == "rahul"
            card = chat.messages[0]
            assert "Trim names" in card["content"] and "Blank is rejected" in card["content"]

            reply = await chat.press(card)
            assert reply["content"] == "FZ-001 is approved and queued."
            async with asyncio.timeout(10):
                while not chat.edits:  # the button goes after the reply
                    await asyncio.sleep(0.01)
            assert chat.edits[-1]["components"] == []
            assert (await chat.press(card))["content"].startswith("Not done: FZ-001 is at revision")

            factory.runner.steps = [RED, GREEN, FIX]
            factory.tick()
            factory.setup_ok()
            factory.ci("failure")
            factory.setup_ok()
            factory.ci("failure")
            factory.setup_ok()
            factory.ci("success")
            await bridge.poll()
            await bridge.poll()
            posts = chat.posts(thread)[1:]
            assert [p.split("`")[1] for p in posts] == [
                "DRAFT → APPROVED → QUEUED",
                "QUEUED → RUNNING",
                "RUNNING → QUEUED",
                "QUEUED → RUNNING",
                "RUNNING → PR_OPEN → RED_PENDING",
                "RED_PENDING → QUEUED",
                "QUEUED → RUNNING",
                "RUNNING → CI_PENDING",
                "CI_PENDING → FIX_REQUIRED → QUEUED",
                "QUEUED → RUNNING",
                "RUNNING → CI_PENDING",
                "CI_PENDING → QUEUED",
                "QUEUED → RUNNING",
                "RUNNING → CI_PENDING",
                "CI_PENDING → REVIEW_PENDING",
            ]
            assert "**Lead → Test writer:** write failing tests for the criteria" in posts[2]
            assert "**QA → You:** review the code and the evidence" in posts[-1]
            assert f"<@{RAHUL}>" in posts[-1] and factory.task["pr_url"] in posts[-1]
            assert not any("<@" in p for p in posts[:-1])

            reply = await chat.command("forge_review", where=thread)
            assert "asked the reviewers" in reply["content"]
            assert factory.gitea.review_requests == [["rahul"]]
            await bridge.poll()
            assert "review of" in chat.posts(thread)[-1]

            factory.gitea.pulls[0] |= {"merged": True, "merged_by": {"login": "rahul"}}
            factory.tick()
            await bridge.poll()
            assert "REVIEW_PENDING → MERGED" in chat.posts(thread)[-1]

    play(scenario)


@pytest.mark.parametrize(
    "caller",
    [
        {"roles": ()},
        {"who": STRANGER},
        {"where": OTHER_CHANNEL},
        {"guild": OTHER_GUILD},
    ],
)
def test_every_command_and_button_is_refused_to_others(
    play: Any, factory: Factory, caller: dict
) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot():
            await world.new_task()
            before = factory.task
            for command in chat.commands:
                names = {option["name"] for option in command["options"]}
                options = dict.fromkeys(names & {"task", "release"}, "1")
                # Discord sends guild commands only from their guild; anything else is dropped.
                if "guild" in caller:
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.05):
                            await chat.command(command["name"], **caller, **options)
                    continue
                reply = await chat.command(command["name"], **caller, **options)
                assert reply["content"].startswith("Not allowed")
                assert reply["flags"] & EPHEMERAL
            if "who" in caller or "roles" in caller:
                reply = await chat.press(chat.messages[0], **caller)
                assert reply["content"].startswith("Not allowed")
            assert factory.task == before

    play(scenario)


def test_role_removed_while_the_form_is_open(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        async with world.bot():
            form = await world.discord.command("forge_task")
            reply = await world.discord.submit(form, "t", "r", "a", roles=())
            assert reply["content"].startswith("Not allowed")
            assert not factory.store.tasks()

    play(scenario)


def test_pause_retry_cancel_and_status(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            thread = await world.new_task()
            assert "name a task" in (await chat.command("forge_pause"))["content"]
            assert "write the task" in (await chat.command("forge_pause", task="x"))["content"]
            assert "no task FZ-009" in (await chat.command("forge_pause", task="9"))["content"]
            assert (await chat.command("forge_pause", where=thread))["content"] == (
                "FZ-001 is paused."
            )
            await bridge.poll()
            assert chat.posts(thread)[-1] == "**rahul**: paused"
            await chat.command("forge_approve", task="fz-001")
            factory.runner.steps = [lambda _: RunResult(Status.OVER_BUDGET, "spent [x](http://e)")]
            assert factory.tick()["state"] == "QUEUED"
            await chat.command("forge_resume", where=thread)

            reply = await chat.command("forge_pause", whole_project=True)
            assert "whole project" in reply["content"]
            assert not reply.get("flags", 0) & EPHEMERAL
            assert factory.tick()["state"] == "QUEUED"
            shown = (await chat.command("forge_status", where=thread))["content"]
            assert "the whole project is paused" in shown
            await chat.command("forge_resume", whole_project=True)

            reply = await chat.command("forge_retry", where=thread)
            assert "only a stopped task" in reply["content"]
            assert factory.tick()["state"] == "ESCALATED"
            await bridge.poll()
            last = chat.posts(thread)[-1]
            assert last.startswith(f"<@{RAHUL}>") and "\\[x](http://e)" in last

            reply = await chat.command("forge_retry", where=thread, note="again", add_budget_usd=2)
            assert "$3.00" in reply["content"]
            assert "`QUEUED`" in (await chat.command("forge_status"))["content"]
            await chat.command("forge_cancel", where=thread)
            assert factory.task["state"] == "CANCELLED"
            assert "No open tasks" in (await chat.command("forge_status"))["content"]
            assert "Not done" in (await chat.command("forge_resume", where=thread))["content"]

    play(scenario)


def test_updates_wait_for_discord_and_survive_a_restart(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            thread = await world.new_task()
            await bridge.poll()
            chat.failing = True
            await chat.press(chat.messages[0])
            with pytest.raises(discord.Forbidden):
                await bridge.poll()
        chat.failing = False
        async with world.bot() as bridge:
            await bridge.poll()
            assert len(chat.posts(thread)) == 2
            # A crash before noting the place sends the same message again.
            bridge.links.place = 1
            await bridge.poll()
            assert len(chat.posts(thread)) == 2
            # The old button still reaches the new process.
            assert "revision" in (await chat.press(chat.messages[0]))["content"]

    play(scenario)


def test_the_loop_keeps_going_after_an_error(
    play: Any, factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            monkeypatch.setattr(bot, "POLL_SECONDS", 0.01)
            chat.failing = True
            factory.submit(RED)
            loop = asyncio.create_task(FOLLOW(bridge))
            async with asyncio.timeout(10):
                while "updates are waiting" not in caplog.text:
                    await asyncio.sleep(0.01)
                chat.failing = False
                while len(chat.messages) < 2:
                    await asyncio.sleep(0.01)
            loop.cancel()
            assert "missing permission" not in caplog.text

    play(scenario)


def test_threads_are_reused_and_replaced(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            # Same name, but a person made it; the bot must not adopt it.
            chat.add_thread("FZ-001 Normalize names", owner=STRANGER)
            mine = int(chat.add_thread("FZ-001 Normalize names")["id"])
            factory.store.create_task("pilot", "Normalize names", "r", ["a"], 1.0, "rahul")
            await bridge.poll()
            assert len(chat.threads) == 2 and len(chat.posts(mine)) == 1

            del chat.threads[mine]
            factory.store.set_paused(1, True, "rahul")
            with pytest.raises(discord.NotFound):
                await bridge.poll()
            await bridge.poll()
            new = bridge.links.thread(1)
            assert new and new != mine
            assert chat.posts(new)[-1] == "**rahul**: paused"

    play(scenario)


def test_first_start_does_not_replay_history(play: Any, factory: Factory) -> None:
    factory.submit(RED)

    async def scenario(world: World) -> None:
        async with world.bot() as bridge:
            await bridge.poll()
            assert not world.discord.messages
            factory.tick()
            await bridge.poll()
            assert len(world.discord.threads) == 1

    play(scenario)


def test_controller_down_is_reported(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        async with world.bot():

            def down(_: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("down")

            world.bridge.controller._http = httpx.AsyncClient(
                base_url="http://c", transport=httpx.MockTransport(down)
            )
            reply = await world.discord.command("forge_status")
            assert "did not answer" in reply["content"]

    play(scenario)


def test_alerts_reach_the_channel(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        chat, store = world.discord, factory.store
        store.add_alert("old", "raised", "over before the bridge started")
        store.add_alert("old", "cleared", "over before the bridge started")
        store.add_alert("disk", "raised", "only 1 GB is free")
        async with world.bot() as bridge:
            await bridge.poll()
            assert chat.posts(CHANNEL) == [f"<@{RAHUL}> **Alert:** only 1 GB is free"]
            store.add_alert("queue", "raised", "tasks wait")
            store.add_alert("queue", "cleared", "tasks wait")
            store.add_alert("disk", "cleared", "only 1 GB is free")
            await bridge.poll()
            # Nobody is called for something that is already over.
            assert chat.posts(CHANNEL)[1:] == [
                "**Alert:** tasks wait",
                "**Cleared:** tasks wait",
                "**Cleared:** only 1 GB is free",
            ]
        async with world.bot() as bridge:
            await bridge.poll()
            assert len(chat.posts(CHANNEL)) == 4

    play(scenario)


def test_a_silent_controller_is_reported_once(
    play: Any, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(world: World) -> None:
        chat = world.discord
        async with world.bot() as bridge:
            working = bridge.controller._http

            def down(_: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("down")

            bridge.controller._http = httpx.AsyncClient(
                base_url="http://c", transport=httpx.MockTransport(down)
            )
            with pytest.raises(httpx.ConnectError):
                await bridge.poll()
            assert not chat.posts(CHANNEL)
            monkeypatch.setattr(bot, "SILENT_SECONDS", 0)
            for _ in range(3):
                with pytest.raises(httpx.ConnectError):
                    await bridge.poll()
            bridge.controller._http = working
            await bridge.poll()
            await bridge.poll()
            assert chat.posts(CHANNEL) == [
                f"<@{RAHUL}> {text.SILENT}",
                "**Cleared:** the controller answers again.",
            ]

    play(scenario)


def test_emergency_stop_from_discord(play: Any, factory: Factory) -> None:
    async def scenario(world: World) -> None:
        async with world.bot():
            reply = await world.discord.command("forge_halt")
            assert "emergency stop" in reply["content"] and not reply["flags"] & EPHEMERAL
            assert factory.store.project("pilot")["halted"] == "emergency stop by rahul"
            shown = (await world.discord.command("forge_status"))["content"]
            assert "No agent runs: emergency stop by rahul" in shown
            await world.discord.command("forge_resume", whole_project=True)
            assert factory.store.project("pilot")["halted"] == ""

    play(scenario)


def test_long_scope_is_attached_in_full() -> None:
    task = {
        "key": "FZ-001",
        "title": "t",
        "created_by": "rahul",
        "state": "DRAFT",
        "requirement": "@everyone " + "x" * 19_000,
        "acceptance": ["y" * 5_000, "last"],
    }
    body, attached = text.card(task)
    assert len(body) < 1900 and "attached" in body
    assert attached and task["requirement"] in attached and "- last" in attached
    task |= {"requirement": "short", "acceptance": ["one"]}
    assert text.card(task)[1] is None


@pytest.mark.parametrize(
    ("given", "task_id"), [("FZ-001", 1), ("fz-12", 12), (" 7 ", 7), ("0", None), ("1; 2", None)]
)
def test_task_names(given: str, task_id: int | None) -> None:
    assert text.parse_task(given) == task_id


def test_a_release_is_announced_and_approved(play: Any, tmp_path: Path) -> None:
    (tmp_path / "releases").mkdir()
    releases = test_releases.World(tmp_path / "releases")

    async def scenario(world: World) -> None:
        chat = world.discord
        world.factory = releases.factory
        async with world.bot() as bridge:
            nothing = await chat.command("forge_release")
            assert nothing["content"].startswith("There is no release yet")
            sha = releases.merge()
            await bridge.poll()
            assert not chat.posts(CHANNEL)  # nobody has to do anything yet
            releases.ci(sha)
            claimed = releases.claim()
            assert claimed
            releases.finish(claimed, checks=[{"name": "Opens /login", "ok": True}])
            await bridge.poll()
            [post] = chat.messages
            assert post["content"].startswith(f"<@{RAHUL}> **R-001** is on staging")
            assert "https://staging.test" in post["content"] and "all passed" in post["content"]

            refused = await chat.command("forge_release", action="reject")
            assert refused["content"].startswith("Not done")
            refused = await chat.press(post, who=STRANGER)
            assert refused["content"].startswith("Not allowed")
            reply = await chat.press(post)
            assert reply["content"].startswith("R-001 is approved for release.")
            shown = await chat.command("forge_release", release="r-1")
            assert "`APPROVED`" in shown["content"]
            await bridge.poll()
            assert "is approved for release" in chat.posts(CHANNEL)[-1]
            assert not chat.posts(CHANNEL)[-1].startswith("<@")

    play(scenario)
