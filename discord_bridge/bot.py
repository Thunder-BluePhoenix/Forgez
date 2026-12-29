"""The Discord client: checks who is asking, passes commands on, and posts updates.

It reads no chat messages. Only slash commands, one button and one form can
start anything, and each of them is checked again here and in the controller.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import discord
import httpx
from discord import app_commands

from controller.config import Config
from controller.releases import ReleaseState
from controller.service import notify
from controller.states import State
from controller.store import DRAFT_CREATED
from discord_bridge import text
from discord_bridge.client import Controller, Refused
from discord_bridge.links import Links

log = logging.getLogger("forgez.discord")

POLL_SECONDS = 2.0
MAX_POLL_SECONDS = 60.0
BEAT_SECONDS = 60.0
SILENT_SECONDS = 300.0
QUIET = discord.AllowedMentions.none()

Interaction = discord.Interaction[discord.Client]
Work = Callable[[str], Awaitable[str]]


class Bridge(discord.Client):
    def __init__(self, config: Config, controller: Controller, links: Links) -> None:
        # Interactions need no intent. "guilds" (not privileged) lets us resolve roles.
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=QUIET)
        if config.discord is None:
            raise ValueError("the config has no discord section")
        self.settings = config.discord
        self.controller = controller
        self.links = links
        self.tree = app_commands.CommandTree(self)
        self._opening = asyncio.Lock()
        self._feed: asyncio.Task[None] | None = None
        self._beat: asyncio.Task[None] | None = None
        self._silent_since: float | None = None
        self._told_silent = False

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.settings.guild_id)
        add_commands(self, guild)
        self.add_dynamic_items(ApproveButton, ReleaseButton)
        await self.tree.sync(guild=guild)
        self._feed = asyncio.create_task(self._follow())
        self._beat = asyncio.create_task(self._tell_service_manager())
        notify("READY=1")

    async def on_ready(self) -> None:
        log.info("connected to Discord as %s", self.user)
        channel = self.get_channel(self.settings.channel_id)
        if not isinstance(channel, discord.TextChannel):
            log.error("channel %s is not a text channel I can see", self.settings.channel_id)
            return
        granted = channel.permissions_for(channel.guild.me)
        needed = ("view_channel", "send_messages", "create_public_threads", "attach_files")
        for name in (*needed, "send_messages_in_threads"):
            if not getattr(granted, name):
                log.error("missing permission in #%s: %s", channel.name, name)

    async def close(self) -> None:
        for task in (self._feed, self._beat):
            if task:
                task.cancel()
        await super().close()

    @staticmethod
    async def _tell_service_manager() -> None:
        while True:
            notify("WATCHDOG=1")
            await asyncio.sleep(BEAT_SECONDS)

    # Who may do what

    def operator(self, interaction: Interaction) -> str:
        """The controller operator this person acts as, or Refused."""
        settings = self.settings
        channel = interaction.channel
        place = channel.parent_id if isinstance(channel, discord.Thread) else interaction.channel_id
        if interaction.guild_id != settings.guild_id or place != settings.channel_id:
            raise Refused(f"use this in <#{settings.channel_id}> or one of its threads")
        user = interaction.user
        if not isinstance(user, discord.Member) or user.get_role(settings.role_id) is None:
            raise Refused("you do not have the ForgeZ role")
        if user.id not in settings.users:
            raise Refused("you are not listed under discord.users in the ForgeZ config")
        return settings.users[user.id]

    async def answer(self, interaction: Interaction, work: Work, public: bool = False) -> bool:
        """Check the person, do the work, and report it to them. True if it was done."""
        try:
            who = self.operator(interaction)
        except Refused as error:
            log.warning("refused Discord user %s: %s", interaction.user.id, error)
            await interaction.response.send_message(f"Not allowed: {error}.", ephemeral=True)
            return False
        # Discord wants a first response within three seconds; the work may take longer.
        await interaction.response.defer(ephemeral=not public, thinking=True)
        done = False
        try:
            reply = await work(who)
            done = True
        except Refused as error:
            reply = f"Not done: {text.safe(str(error))}"
        except httpx.HTTPError:
            log.exception("the controller call failed")
            reply = "The controller did not answer. Check `/forge_status` before you try again."
        except Exception:
            log.exception("a command failed")
            reply = "Something went wrong here. Check `/forge_status` before you try again."
        await interaction.followup.send(text.fit(reply), ephemeral=not public, suppress_embeds=True)
        return done

    def which(self, interaction: Interaction, given: str | None) -> int:
        """The task a command means: the one it names, or the one whose thread it is in."""
        if given is not None:
            task_id = text.parse_task(given)
            if task_id is None:
                raise Refused("write the task as FZ-001 or 1")
            return task_id
        linked = self.links.task(interaction.channel_id or 0)
        if linked is None:
            raise Refused("name a task, or use this in the task's thread")
        return linked

    # Threads and updates

    @property
    def _people(self) -> str:
        return " ".join(f"<@{user_id}>" for user_id in self.settings.users)

    async def open_thread(self, task: dict[str, Any]) -> int:
        """The task's thread, made now if there is none."""
        async with self._opening:
            known = self.links.thread(task["id"])
            if known:
                return known
            channel = await self.fetch_channel(self.settings.channel_id)
            if not isinstance(channel, discord.TextChannel):
                raise RuntimeError("discord.channel_id is not a text channel")
            # A crash after making the thread leaves one that was never written down.
            thread = next(
                (
                    t
                    for t in await channel.guild.active_threads()
                    if t.parent_id == channel.id
                    and self.user
                    and t.owner_id == self.user.id
                    and t.name.split(" ")[0] == task["key"]
                ),
                None,
            )
            if thread is None:
                thread = await channel.create_thread(
                    name=text.thread_name(task),
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=10080,
                )
            body, attachment = text.card(task)
            options: dict[str, Any] = {}
            if attachment is not None:
                data = io.BytesIO(attachment.encode())
                options["file"] = discord.File(data, f"{task['key']}-scope.md")
            if task["state"] == State.DRAFT:
                options["view"] = approve_view(task)
            await thread.send(
                f"{self._people}\n{body}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
                suppress_embeds=True,
                **options,
            )
            self.links.link(task["id"], thread.id)
            return thread.id

    async def _post(self, entries: list[text.Entry]) -> None:
        last = entries[-1]
        task = await self.controller.get(f"/tasks/{last['task_id']}")
        thread_id = await self.open_thread(task)
        if last["reason"] == DRAFT_CREATED:
            return  # the thread's first post says it
        message = text.update(entries, task)
        changed = last["from_state"] != last["to_state"]
        # Ask for a person only if the task still needs one, not while catching up.
        if changed and task["state"] == last["to_state"] and task["state"] in text.NEEDS_PERSON:
            message = text.fit(f"{self._people} {message}")
        try:
            await self.get_partial_messageable(thread_id).send(
                message,
                # Discord drops a repeat of a recent nonce, if we crash before noting our place.
                nonce=f"forgez-{last['id']}",
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
                suppress_embeds=True,
            )
        except discord.NotFound:
            log.warning("the thread of %s is gone; making a new one", task["key"])
            self.links.unlink(task["id"])
            raise

    async def poll(self) -> None:
        """Post everything that happened since the last look, in order."""
        try:
            await self._poll_alerts()
            await self._poll_tasks()
            await self._poll_releases()
        except (httpx.HTTPError, Refused):
            await self._controller_silent()
            raise
        await self._controller_back()

    async def _say(self, message: str, call: bool = False, **options: Any) -> None:
        """Write in the main channel, for something that belongs to no task."""
        await self.get_partial_messageable(self.settings.channel_id).send(
            text.fit(f"{self._people} {message}" if call else message),
            allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            suppress_embeds=True,
            **options,
        )

    async def _controller_silent(self) -> None:
        """A controller that is down cannot report that itself."""
        now = time.monotonic()
        self._silent_since = self._silent_since or now
        if not self._told_silent and now - self._silent_since >= SILENT_SECONDS:
            await self._say(text.SILENT, call=True)
            self._told_silent = True

    async def _controller_back(self) -> None:
        if self._told_silent:
            await self._say("**Cleared:** the controller answers again.")
        self._silent_since, self._told_silent = None, False

    async def _poll_alerts(self) -> None:
        place = self.links.alert_place
        page = await self.controller.get("/alerts", after=place or 0)
        waiting = {alert["id"] for alert in page["open"]}
        # On a first start, or with a restored database, begin with what is wrong now.
        anew = place is None or page["last_id"] < place
        for alert in page["open"] if anew else page["entries"]:
            await self._say(
                text.alert(alert), call=alert["id"] in waiting, nonce=f"forgez-alert-{alert['id']}"
            )
            self.links.alert_place = alert["id"]
        if anew:
            self.links.alert_place = page["last_id"]

    async def _poll_releases(self) -> None:
        place = self.links.release_place
        page = await self.controller.get("/release-events", after=place or 0)
        if place is None or page["last_id"] < place:
            self.links.release_place = page["last_id"]
            return
        for event in page["entries"]:
            if event["to_state"] in text.RELEASE_NEWS:
                shown = await self.controller.get(f"/releases/{event['release_id']}")
                now = shown["state"] == event["to_state"]
                options: dict[str, Any] = {}
                if now and shown["state"] == ReleaseState.APPROVAL_PENDING:
                    options["view"] = release_view(shown)
                await self._say(
                    text.release_news(event, shown),
                    call=now and event["to_state"] in ("APPROVAL_PENDING", "FAILED"),
                    nonce=f"forgez-release-{event['id']}",
                    **options,
                )
            self.links.release_place = event["id"]

    async def _poll_tasks(self) -> None:
        while True:
            place = self.links.place
            if place is None:
                # First start: begin here instead of replaying history.
                self.links.place = (await self.controller.get("/audit"))["last_id"]
                return
            page = await self.controller.get("/audit", after=place)
            if page["last_id"] < place:
                log.warning(
                    "the controller's database is older than expected; starting from its end"
                )
                self.links.place = page["last_id"]
                return
            if not page["entries"]:
                return
            for group in text.groups(page["entries"]):
                await self._post(group)
                self.links.place = group[-1]["id"]

    async def _follow(self) -> None:
        await self.wait_until_ready()
        delay = POLL_SECONDS
        while not self.is_closed():
            try:
                await self.poll()
                delay = POLL_SECONDS
            except (httpx.HTTPError, Refused, discord.HTTPException) as error:
                delay = min(delay * 2, MAX_POLL_SECONDS)
                log.warning("updates are waiting, next try in %.0f s: %s", delay, error)
            except Exception:
                delay = min(delay * 2, MAX_POLL_SECONDS)
                log.exception("updates are waiting, next try in %.0f s", delay)
            await asyncio.sleep(delay)


def bridge_of(interaction: Interaction) -> Bridge:
    assert isinstance(interaction.client, Bridge)
    return interaction.client


async def approve(bridge: Bridge, who: str, task_id: int, revision: int) -> str:
    task = await bridge.controller.post(who, f"/tasks/{task_id}/approve", {"revision": revision})
    return f"{task['key']} is approved and queued."


class ApproveButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"forgez:approve:(?P<task>\d+):(?P<revision>\d+)",
):
    """Approves the exact revision shown next to it. Works after a restart too."""

    def __init__(self, task_id: int, revision: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Approve",
                style=discord.ButtonStyle.success,
                custom_id=f"forgez:approve:{task_id}:{revision}",
            )
        )
        self.task_id, self.revision = task_id, revision

    @classmethod
    async def from_custom_id(
        cls, interaction: Interaction, item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> ApproveButton:
        return cls(int(match["task"]), int(match["revision"]))

    async def callback(self, interaction: Interaction) -> None:
        bridge = bridge_of(interaction)
        done = await bridge.answer(
            interaction, lambda who: approve(bridge, who, self.task_id, self.revision)
        )
        if done and interaction.message:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException as error:
                # Harmless: the button names a revision that can no longer be approved.
                log.info("could not remove the Approve button: %s", error)


def approve_view(task: dict[str, Any]) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ApproveButton(task["id"], task["revision"]))
    return view


async def approve_release(bridge: Bridge, who: str, release: int, sha: str, note: str = "") -> str:
    body = {"sha": sha, "note": note}
    done = await bridge.controller.post(who, f"/releases/{release}/approve", body)
    return f"{done['key']} is approved for release. Nothing was deployed to production."


class ReleaseButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"forgez:release:(?P<release>\d+):(?P<sha>[0-9a-f]+)",
):
    """Approves the exact commit that the message is about."""

    def __init__(self, release: int, sha: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="Approve release",
                style=discord.ButtonStyle.success,
                custom_id=f"forgez:release:{release}:{sha}",
            )
        )
        self.release, self.sha = release, sha

    @classmethod
    async def from_custom_id(
        cls, interaction: Interaction, item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> ReleaseButton:
        return cls(int(match["release"]), match["sha"])

    async def callback(self, interaction: Interaction) -> None:
        bridge = bridge_of(interaction)
        done = await bridge.answer(
            interaction, lambda who: approve_release(bridge, who, self.release, self.sha)
        )
        if done and interaction.message:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException as error:
                # Harmless: an approved release cannot be approved again.
                log.info("could not remove the Approve button: %s", error)


def release_view(release: dict[str, Any]) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ReleaseButton(release["id"], release["sha"]))
    return view


class TaskForm(discord.ui.Modal, title="New ForgeZ task"):
    name: discord.ui.TextInput[TaskForm] = discord.ui.TextInput(label="Title", max_length=100)
    requirement: discord.ui.TextInput[TaskForm] = discord.ui.TextInput(
        label="Requirement", style=discord.TextStyle.paragraph, max_length=4000
    )
    acceptance: discord.ui.TextInput[TaskForm] = discord.ui.TextInput(
        label="Acceptance criteria, one per line",
        style=discord.TextStyle.paragraph,
        max_length=4000,
    )

    async def on_submit(self, interaction: Interaction) -> None:
        bridge = bridge_of(interaction)

        async def create(who: str) -> str:
            lines = [
                re.sub(r"^\s*[-*]\s+", "", x).strip() for x in self.acceptance.value.split("\n")
            ]
            task = await bridge.controller.post(
                who,
                "/tasks",
                {
                    "title": self.name.value.strip(),
                    "requirement": self.requirement.value.strip(),
                    "acceptance": [line for line in lines if line],
                },
            )
            try:
                thread_id = await bridge.open_thread(task)
            except discord.HTTPException:
                log.exception("could not open a thread for %s", task["key"])
                return f"{task['key']} is saved as a draft. Its thread will follow."
            return f"{task['key']} is a draft. Read and approve it in <#{thread_id}>."

        await bridge.answer(interaction, create)


def add_commands(bridge: Bridge, guild: discord.Object) -> None:
    tree, controller = bridge.tree, bridge.controller

    def task_action(name: str, description: str, path: str, reply: str) -> None:
        """A command that takes only a task and makes one call."""

        async def run(interaction: Interaction, task: str | None = None) -> None:
            async def work(who: str) -> str:
                task_id = bridge.which(interaction, task)
                changed = await controller.post(who, f"/tasks/{task_id}/{path}")
                return reply.format(key=changed["key"], state=changed["state"])

            await bridge.answer(interaction, work)

        described = app_commands.describe(task="FZ-001. Leave empty in the task's thread.")(run)
        tree.command(name=name, description=description, guild=guild)(described)

    task_action(
        "forge_cancel",
        "End a task for good and stop its agent",
        "cancel",
        "{key} is cancelled. An open pull request stays open.",
    )
    task_action(
        "forge_recheck",
        "Read CI again for a blocked task, without running an agent",
        "recheck",
        "{key} is now {state}.",
    )
    task_action(
        "forge_review",
        "Ask the reviewers in Gitea to review; never merges",
        "request-review",
        "Gitea has asked the reviewers to look at {key}.",
    )

    def pause_action(name: str, description: str, path: str, verb: str) -> None:
        async def run(
            interaction: Interaction, task: str | None = None, whole_project: bool = False
        ) -> None:
            async def work(who: str) -> str:
                if whole_project:
                    if task is not None:
                        raise Refused("choose a task or the whole project, not both")
                    await controller.post(who, f"/project/{path}")
                    return f"**{text.safe(who)}** {verb} the whole project."
                changed = await controller.post(
                    who, f"/tasks/{bridge.which(interaction, task)}/{path}"
                )
                return f"{changed['key']} is {verb}."

            # Pausing everything concerns everyone, and no task thread would show it.
            await bridge.answer(interaction, work, public=whole_project)

        described = app_commands.describe(
            task="FZ-001. Leave empty in the task's thread.",
            whole_project="All tasks of the project",
        )(run)
        tree.command(name=name, description=description, guild=guild)(described)

    pause_action(
        "forge_pause", "Stop new agent runs; a run in progress continues", "pause", "paused"
    )
    pause_action("forge_resume", "Allow agent runs again", "resume", "resumed")

    @tree.command(
        name="forge_halt",
        description="Emergency stop: end every agent run now and start no more",
        guild=guild,
    )
    async def forge_halt(interaction: Interaction) -> None:
        async def work(who: str) -> str:
            await controller.post(who, "/project/halt")
            return (
                f"**{text.safe(who)}** made an emergency stop. Every agent run ends now."
                " `/forge_resume` with `whole_project` allows new runs, and `/forge_retry`"
                " continues a stopped task."
            )

        await bridge.answer(interaction, work, public=True)

    @tree.command(name="forge_task", description="Write a new task as a draft", guild=guild)
    async def forge_task(interaction: Interaction) -> None:
        try:
            bridge.operator(interaction)
        except Refused as error:
            await interaction.response.send_message(f"Not allowed: {error}.", ephemeral=True)
            return
        await interaction.response.send_modal(TaskForm())

    @tree.command(
        name="forge_approve", description="Approve a draft's scope and queue it", guild=guild
    )
    @app_commands.describe(task="FZ-001. Leave empty in the task's thread.")
    async def forge_approve(interaction: Interaction, task: str | None = None) -> None:
        async def work(who: str) -> str:
            current = await controller.get(f"/tasks/{bridge.which(interaction, task)}")
            return await approve(bridge, who, current["id"], current["revision"])

        await bridge.answer(interaction, work)

    @tree.command(name="forge_status", description="Show one task, or all open tasks", guild=guild)
    @app_commands.describe(task="FZ-001. Leave empty in a thread, or for the whole list.")
    async def forge_status(interaction: Interaction, task: str | None = None) -> None:
        async def work(_: str) -> str:
            project = await controller.get("/project")
            if task is None and bridge.links.task(interaction.channel_id or 0) is None:
                tasks = await controller.get("/tasks")
                threads = {t["id"]: bridge.links.thread(t["id"]) for t in tasks}
                return text.overview(tasks, project, threads)
            shown = await controller.get(f"/tasks/{bridge.which(interaction, task)}")
            return text.status(shown, bool(project["paused"]))

        await bridge.answer(interaction, work)

    @tree.command(
        name="forge_release",
        description="Show a release, or decide about it; never touches production",
        guild=guild,
    )
    @app_commands.describe(
        action="Leave empty to only look",
        release="R-001. Leave empty for the newest.",
        note="Your reason. A rejection needs one.",
    )
    async def forge_release(
        interaction: Interaction,
        action: Literal["approve", "reject", "retry"] | None = None,
        release: str | None = None,
        note: str = "",
    ) -> None:
        async def work(who: str) -> str:
            if release is None:
                known = await controller.get("/releases")
                if not known:
                    return "There is no release yet. The next merge starts one."
                number = known[0]["id"]
            else:
                number = text.parse_release(release)
                if number is None:
                    raise Refused("write the release as R-001 or 1")
            shown = await controller.get(f"/releases/{number}")
            if action is None:
                return text.release(shown)
            if action == "approve":
                return await approve_release(bridge, who, number, shown["sha"], note)
            body = {"note": note} if action == "reject" else {}
            changed = await controller.post(who, f"/releases/{number}/{action}", body)
            return f"{changed['key']} is now {changed['state']}."

        await bridge.answer(interaction, work)

    @tree.command(
        name="forge_retry", description="Run the agent again on a stopped task", guild=guild
    )
    @app_commands.describe(
        task="FZ-001. Leave empty in the task's thread.",
        note="Extra evidence or instructions for the agent",
        rewrite_tests="Unlock the tests and write them again",
        add_budget_usd="Dollars to add to this task's budget",
    )
    async def forge_retry(
        interaction: Interaction,
        task: str | None = None,
        note: str = "",
        rewrite_tests: bool = False,
        add_budget_usd: app_commands.Range[float, 0, 1000] = 0,
    ) -> None:
        async def work(who: str) -> str:
            changed = await controller.post(
                who,
                f"/tasks/{bridge.which(interaction, task)}/retry",
                {"note": note, "rewrite_tests": rewrite_tests, "add_budget_usd": add_budget_usd},
            )
            return f"{changed['key']} is queued again. Its budget is ${changed['budget_usd']:.2f}."

        await bridge.answer(interaction, work)
