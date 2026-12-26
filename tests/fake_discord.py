"""A local stand-in for Discord's REST API and gateway, so the real client library is tested.

It keeps what the bridge depends on: threads, messages, nonces and interactions.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from aiohttp import WSMsgType, web


def reply(data: Any, status: int = 200) -> web.Response:
    # The client library compares the content type exactly, so no charset may be added.
    headers = {"Content-Type": "application/json"}
    return web.Response(body=json.dumps(data).encode(), status=status, headers=headers)


GUILD, CHANNEL, ROLE = 100, 200, 300
OTHER_CHANNEL, OTHER_GUILD = 201, 101
RAHUL, BOT, STRANGER = 400, 500, 600
EPHEMERAL = 64
# View, send, attach files, create public threads, send in threads
PERMISSIONS = 1 << 10 | 1 << 11 | 1 << 15 | 1 << 35 | 1 << 38


def user(user_id: int, bot: bool = False) -> dict[str, Any]:
    return {
        "id": str(user_id),
        "username": f"user{user_id}",
        "discriminator": "0",
        "global_name": None,
        "avatar": None,
        "bot": bot,
    }


def role(role_id: int, permissions: int = 0) -> dict[str, Any]:
    return {
        "id": str(role_id),
        "name": f"role{role_id}",
        "permissions": str(permissions),
        "position": 1,
        "color": 0,
        "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
        "hoist": False,
        "managed": False,
        "mentionable": False,
        "flags": 0,
    }


def member(user_id: int, roles: list[int]) -> dict[str, Any]:
    return {
        "user": user(user_id, user_id == BOT),
        "roles": [str(r) for r in roles],
        "joined_at": "2026-01-01T00:00:00+00:00",
        "deaf": False,
        "mute": False,
        "flags": 0,
        "permissions": "0",
    }


def text_channel(channel_id: int) -> dict[str, Any]:
    return {
        "id": str(channel_id),
        "guild_id": str(GUILD),
        "type": 0,
        "name": f"channel{channel_id}",
        "position": 0,
        "permission_overwrites": [],
        "parent_id": None,
        "nsfw": False,
    }


class FakeDiscord:
    def __init__(self) -> None:
        self.commands: list[dict[str, Any]] = []
        self.threads: dict[int, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.replies: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.edits: list[dict[str, Any]] = []
        self.failing = False
        self._next = 1000
        self._socket: web.WebSocketResponse | None = None
        self._sequence = 0
        self.url = ""

    def new_id(self) -> int:
        self._next += 1
        return self._next

    async def __aenter__(self) -> FakeDiscord:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._route)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._runner.cleanup()

    # Server side

    async def _route(self, request: web.Request) -> web.StreamResponse:
        parts = request.path.strip("/").split("/")
        body: dict[str, Any] = {}
        files: dict[str, str] = {}
        if request.content_type == "multipart/form-data":
            form = await request.post()
            body = json.loads(str(form["payload_json"]))
            for value in form.values():
                if isinstance(value, web.FileField):
                    files[value.filename] = value.file.read().decode()
        elif request.can_read_body:
            body = await request.json()
        match [request.method, *parts]:
            case ["GET", "gateway"]:
                return await self._gateway(request)
            case ["GET", "gateway", "bot"]:
                limit = {"total": 9, "remaining": 9, "reset_after": 0, "max_concurrency": 1}
                url = self.url.replace("http", "ws") + "/gateway"
                return reply({"url": url, "shards": 1, "session_start_limit": limit})
            case ["GET", "users", "@me"]:
                return reply(user(BOT, True))
            case ["GET", "oauth2", "applications", "@me"]:
                app = {"id": str(BOT), "name": "ForgeZ", "description": "", "icon": None}
                app |= {"bot_public": False, "bot_require_code_grant": False, "flags": 0}
                return reply(app | {"verify_key": "", "owner": user(RAHUL)})
            case ["PUT", "applications", _, "guilds", _, "commands"]:
                self.commands = list(body)
                return reply([])
            case ["POST", "interactions", _, _, "callback"]:
                if body["type"] != 5:  # 5 only says that a reply will follow
                    self.replies.put_nowait({"type": body["type"], **body["data"]})
                self._deferred = body
                return reply({"interaction": {"id": "1", "type": 2}})
            case ["POST", "webhooks", *_]:
                self.replies.put_nowait(body)
                return reply(self._message(CHANNEL, body))
        if self.failing:
            return reply({"message": "Missing Access", "code": 50001}, status=403)
        match [request.method, *parts]:
            case ["GET", "channels", channel_id] if int(channel_id) == CHANNEL:
                return reply(text_channel(CHANNEL))
            case ["GET", "guilds", _, "threads", "active"]:
                return reply({"threads": list(self.threads.values()), "members": []})
            case ["POST", "channels", parent, "threads"]:
                thread = self.add_thread(body["name"], int(parent))
                return reply(thread, status=201)
            case ["POST", "channels", target, "messages"] if int(target) in {
                CHANNEL,
                *self.threads,
            }:
                return reply(self._store(int(target), body, files))
            case ["PATCH", "channels", target, "messages", message_id]:
                self.edits.append({"channel": int(target), "message": int(message_id), **body})
                return reply(self._message(int(target), body))
        return reply({"message": "Unknown Channel", "code": 10003}, status=404)

    def add_thread(self, name: str, parent: int = CHANNEL, owner: int = BOT) -> dict[str, Any]:
        thread_id = self.new_id()
        self.threads[thread_id] = {
            "id": str(thread_id),
            "guild_id": str(GUILD),
            "parent_id": str(parent),
            "owner_id": str(owner),
            "type": 11,
            "name": name,
            "message_count": 0,
            "member_count": 1,
            "rate_limit_per_user": 0,
            "thread_metadata": {
                "archived": False,
                "auto_archive_duration": 10080,
                "archive_timestamp": "2026-01-01T00:00:00+00:00",
                "locked": False,
            },
        }
        return self.threads[thread_id]

    def _message(self, channel: int, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(self.new_id()),
            "channel_id": str(channel),
            "author": user(BOT, True),
            "content": body.get("content") or "",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
            "components": body.get("components") or [],
        }

    def _store(self, channel: int, body: dict[str, Any], files: dict[str, str]) -> dict[str, Any]:
        assert len(body["content"]) <= 2000
        for known in self.messages:
            if body.get("enforce_nonce") and known["nonce"] == body["nonce"]:
                return self._message(channel, body)
        message = self._message(channel, body)
        self.messages.append({**body, "channel": channel, "files": files, "raw": message})
        return message

    async def _gateway(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_json({"op": 10, "d": {"heartbeat_interval": 40000}})
        async for frame in socket:
            if frame.type is not WSMsgType.TEXT:
                break
            packet = json.loads(frame.data)
            if packet["op"] == 1:
                await socket.send_json({"op": 11})
            elif packet["op"] == 2:
                self.intents = packet["d"]["intents"]
                self._socket = socket
                await self._dispatch("READY", self._ready())
                await self._dispatch("GUILD_CREATE", self._guild())
        return socket

    def _ready(self) -> dict[str, Any]:
        return {
            "v": 10,
            "user": user(BOT, True),
            "guilds": [{"id": str(GUILD), "unavailable": True}],
            "session_id": "s",
            "resume_gateway_url": self.url.replace("http", "ws") + "/gateway",
            "application": {"id": str(BOT), "flags": 0},
        }

    def _guild(self) -> dict[str, Any]:
        return {
            "id": str(GUILD),
            "name": "ForgeZ",
            "owner_id": str(RAHUL),
            "roles": [role(GUILD, PERMISSIONS), role(ROLE)],
            "channels": [text_channel(CHANNEL), text_channel(OTHER_CHANNEL)],
            "threads": [],
            "members": [member(BOT, [])],
            "member_count": 3,
            "emojis": [],
            "stickers": [],
            "features": [],
            "voice_states": [],
            "presences": [],
            "stage_instances": [],
            "guild_scheduled_events": [],
            "soundboard_sounds": [],
            "afk_timeout": 0,
            "verification_level": 0,
            "default_message_notifications": 0,
            "explicit_content_filter": 0,
            "mfa_level": 0,
            "nsfw_level": 0,
            "premium_tier": 0,
            "system_channel_flags": 0,
            "preferred_locale": "en-US",
        }

    async def _dispatch(self, event: str, data: dict[str, Any]) -> None:
        assert self._socket
        self._sequence += 1
        await self._socket.send_json({"op": 0, "s": self._sequence, "t": event, "d": data})

    # What a person does

    async def _interact(
        self, type_: int, data: dict[str, Any], where: int, who: int, roles: list[int], guild: int
    ) -> dict[str, Any]:
        thread = self.threads.get(where)
        channel = thread or text_channel(where)
        interaction = {
            "id": str(self.new_id()),
            "application_id": str(BOT),
            "type": type_,
            "token": "t",
            "version": 1,
            "guild_id": str(guild),
            "guild": {"id": str(guild), "locale": "en-US", "features": []},
            "channel_id": str(where),
            "channel": {**channel, "permissions": "0"},
            "member": member(who, roles),
            "locale": "en-US",
            "app_permissions": "0",
            "entitlements": [],
            "authorizing_integration_owners": {},
            "context": 0,
            "attachment_size_limit": 1,
            **data,
        }
        await self._dispatch("INTERACTION_CREATE", interaction)
        return await asyncio.wait_for(self.replies.get(), 10)

    async def command(
        self,
        name: str,
        where: int = CHANNEL,
        who: int = RAHUL,
        roles: tuple[int, ...] = (ROLE,),
        guild: int = GUILD,
        **options: Any,
    ) -> dict[str, Any]:
        """Send a slash command and return the bot's reply."""
        registered = next(c for c in self.commands if c["name"] == name)
        types = {o["name"]: o["type"] for o in registered["options"]}
        data = {
            "id": "1",
            "name": name,
            "type": 1,
            "guild_id": str(guild),
            "options": [{"name": k, "type": types[k], "value": v} for k, v in options.items()],
        }
        return await self._interact(2, {"data": data}, where, who, list(roles), guild)

    async def submit(
        self, form: dict[str, Any], *values: str, roles: tuple[int, ...] = (ROLE,)
    ) -> dict[str, Any]:
        """Fill in a form the bot opened."""
        rows = [
            {"type": 1, "components": [{**row["components"][0], "value": value}]}
            for row, value in zip(form["components"], values, strict=True)
        ]
        data = {"custom_id": form["custom_id"], "components": rows}
        return await self._interact(5, {"data": data}, CHANNEL, RAHUL, list(roles), GUILD)

    async def press(
        self, message: dict[str, Any], who: int = RAHUL, roles: tuple[int, ...] = (ROLE,)
    ) -> dict[str, Any]:
        """Press the only button on a message."""
        button = message["components"][0]["components"][0]
        data = {"custom_id": button["custom_id"], "component_type": 2}
        extra = {"data": data, "message": message["raw"]}
        return await self._interact(3, extra, message["channel"], who, list(roles), GUILD)

    def posts(self, thread_id: int) -> list[str]:
        return [m["content"] for m in self.messages if m["channel"] == thread_id]
