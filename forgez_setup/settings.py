"""What a person has to decide, and the files it ends up in."""

from __future__ import annotations

import getpass
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

from controller.config import Config
from controller.new_project import read_env
from forgez_setup import host
from forgez_setup.host import COMMAND, ETC, PROJECT, STATE, SetupError, say, write

CONTROLLER_ENV = ETC / "controller.env"
DISCORD_ENV = ETC / "discord.env"
# The setup's own Gitea token. Only root can read it, and root can make one at any time.
SETUP_ENV = ETC / "setup.env"
SIGN_IN = ETC / "sign-in.txt"

OWNER = re.compile(r"[a-z][a-z0-9]{1,30}")
KEY = re.compile(r"[\w.-]{20,}", re.ASCII)
CHANNEL = re.compile(r"https://(?:\w+\.)?discord\.com/channels/(\d+)/(\d+)/?")
DISCORD_API = "https://discord.com/api/v10"
# View Channels, Send Messages, Attach Files, Create Public Threads, Send Messages in Threads
PERMISSIONS = 309237681152
STAGING_MEMORY_GB = 7.5
OPENAI_ROLES = ("lead", "test_writer", "qa")


@dataclass
class Discord:
    token: str
    guild: int
    channel: int
    role: int
    user: int


@dataclass
class Answers:
    owner: str
    anthropic_key: str = ""
    openai_key: str = ""
    chatgpt: bool = False
    discord: Discord | None = None
    try_models: bool = False
    staging: bool = False
    # Who may sign in already, so that a second run changes nothing for them.
    known: dict[str, str] = field(default_factory=dict)


def save_env(path: Path, **values: str) -> None:
    """Add or change values, and keep the others."""
    merged = read_env(path) | values
    write(path, "".join(f"{name}={value}\n" for name, value in merged.items()), 0o600)


def token_name(owner: str) -> str:
    return f"FORGEZ_TOKEN_{owner.upper()}"


def ask(question: str, default: str = "", secret: bool = False) -> str:
    hint = f" [{default}]" if default else ""
    prompt = f"{question}{hint}: "
    return (getpass.getpass(prompt) if secret else input(prompt)).strip() or default


def ask_key(name: str, present: bool) -> str:
    while True:
        skip = "keep the present one" if present else "skip"
        key = ask(f"{name} (hidden as you type, Enter to {skip})", secret=True)
        if not key or KEY.fullmatch(key):
            return key
        say("That does not look like a key. Paste only the key itself.")


def ask_yes(question: str, default: bool) -> bool:
    return ask(f"{question} (y/n)", "y" if default else "n").lower().startswith("y")


def ask_discord(http: httpx.Client) -> Discord | None:
    """Get the IDs from Discord itself, so that a person only copies a token and a link."""
    say("\nDiscord: create an app at https://discord.com/developers/applications. On its")
    say("Installation page set the install link to None. On its Bot page turn Public Bot off,")
    say("then press Reset Token and copy the token.")
    token = ask_key("Bot token", present=False)
    if not token:
        return None
    http.headers["Authorization"] = f"Bot {token}"

    def get(path: str) -> httpx.Response:
        return http.get(f"{DISCORD_API}{path}")

    app = get("/applications/@me")
    if app.status_code == 401:
        say("Discord does not accept this token, so Discord is left out for now.")
        return None
    app.raise_for_status()
    say("\nInvite the bot to your server with this link:")
    say(
        f"  https://discord.com/oauth2/authorize?client_id={app.json()['id']}"
        f"&scope=bot+applications.commands&permissions={PERMISSIONS}"
    )
    say("Create a role for the people who may give commands, and give it to yourself.")
    while True:
        link = ask("Then right-click the channel for ForgeZ, choose Copy Link, and paste it here")
        if not link:
            return None
        match = CHANNEL.fullmatch(link)
        if not match:
            say("That is not a link to a channel. It starts with https://discord.com/channels/")
            continue
        guild, channel = map(int, match.groups())
        if get(f"/channels/{channel}").is_success:
            break
        say("The bot cannot see that channel yet. Invite it, or add it to the private channel.")
    server = get(f"/guilds/{guild}").raise_for_status().json()
    roles = [r for r in server["roles"] if int(r["id"]) != guild and not r["managed"]]
    if not roles:
        say("The server has no role yet. Create one and run setup again to add Discord.")
        return None
    for number, role in enumerate(roles, 1):
        say(f"  {number}. {role['name']}")
    while True:
        choice = ask("Number of the role that may give commands")
        if choice.isdigit() and 1 <= int(choice) <= len(roles):
            break
    while True:
        user = ask("Your Discord user ID (the default is the server's owner)", server["owner_id"])
        if user.isdigit():
            return Discord(token, guild, channel, int(roles[int(choice) - 1]["id"]), int(user))


def connect_discord() -> Discord | None:
    agent = {"User-Agent": "DiscordBot (ForgeZ setup, 1.0)"}
    with httpx.Client(headers=agent, timeout=20) as http:
        try:
            return ask_discord(http)
        except httpx.HTTPError as error:
            say(f"Discord did not answer as expected, so it is left out for now: {error}")
            return None


def collect(interactive: bool, has_staging: bool) -> Answers:
    """Ask everything at the start, so that nobody has to wait for a question."""
    known = read_env(CONTROLLER_ENV)
    before = read_env(SETUP_ENV)
    login = STATE / ".forgez/openai"
    owner = before.get("OWNER") or os.environ.get("FORGEZ_OWNER", "")
    if not interactive:
        answers = Answers(
            owner=owner or "owner",
            anthropic_key=os.environ.get("ANTHROPIC_API_KEY", ""),
            openai_key=os.environ.get("OPENAI_API_KEY", ""),
            known=known,
        )
        if not OWNER.fullmatch(answers.owner):
            raise SetupError("FORGEZ_OWNER must be 2 to 31 small letters and digits")
        for key in (answers.anthropic_key, answers.openai_key):
            if key and not KEY.fullmatch(key):
                raise SetupError("a model key in the environment does not look like a key")
        return answers

    say(f"\nA few questions first. You can skip any key and add it later with: {COMMAND} setup\n")
    login_name = re.sub(r"[^a-z0-9]", "", os.environ.get("SUDO_USER", "").lower())
    suggestion = login_name if OWNER.fullmatch(login_name) else ""
    while not OWNER.fullmatch(owner):
        owner = ask("Your name, for signing in (small letters and digits)", suggestion)
    answers = Answers(owner, known=known)
    answers.anthropic_key = ask_key("Anthropic API key", bool(known.get("ANTHROPIC_API_KEY")))

    present = "keep" if login.is_dir() or known.get("OPENAI_API_KEY") else "skip"
    say("\nOpenAI: 1. sign in with a ChatGPT plan   2. use an API key")
    choice = ask("1 or 2", present)
    if choice == "1":
        answers.chatgpt = True
    elif choice == "2":
        answers.openai_key = ask_key("OpenAI API key", bool(known.get("OPENAI_API_KEY")))

    has = "is set up already. Change it" if DISCORD_ENV.exists() else "is optional. Connect it now"
    if ask_yes(f"\nDiscord {has}?", False):
        answers.discord = connect_discord()
    if not has_staging:
        answers.staging = ask_staging()
    answers.try_models = ask_yes("\nMake one small paid call to each model at the end?", True)
    return answers


def ask_staging() -> bool:
    say("\nA staging site is a Frappe site of your own on this machine. Each change that you merge")
    say("is installed there, so that you can try it before you approve it. It needs about")
    say("1 GB of memory, and more while it installs a change.")
    return ask_yes("Set one up?", host.memory_gb() >= STAGING_MEMORY_GB)


def save_secrets(answers: Answers) -> None:
    """Write each secret as soon as it exists, so that a second run can go on from there."""
    save_env(SETUP_ENV, OWNER=answers.owner)
    token = token_name(answers.owner)
    new = {
        "GITEA_WEBHOOK_SECRET": answers.known.get("GITEA_WEBHOOK_SECRET", secrets.token_hex(32)),
        token: answers.known.get(token, secrets.token_urlsafe(32)),
    }
    if answers.anthropic_key:
        new["ANTHROPIC_API_KEY"] = answers.anthropic_key
    if answers.openai_key:
        new["OPENAI_API_KEY"] = answers.openai_key
    save_env(CONTROLLER_ENV, **new)
    if answers.discord:
        save_env(DISCORD_ENV, DISCORD_BOT_TOKEN=answers.discord.token)
    if DISCORD_ENV.exists():
        people = {k: v for k, v in read_env(CONTROLLER_ENV).items() if k.startswith("FORGEZ_TOKEN")}
        save_env(DISCORD_ENV, **people)


def _swap(pattern: str, new: str, text: str) -> str:
    changed, count = re.subn(pattern, lambda _: new, text, count=1, flags=re.MULTILINE)
    if not count:
        raise SetupError(f"{PROJECT} has no line like {pattern!r}, so set it up by hand")
    return changed


def new_project(example: str, owner: str) -> str:
    """The shipped project.yaml, with this machine's values in place of the examples."""
    text = _swap(r"^  reviewers: \[.*?\] *", f"  reviewers: [{owner}]  ", example)
    text = _swap(r"^base_branch: main$", f"base_branch: main\ndata_dir: {STATE}/data", text)
    text = _swap(r"^  rahul: FORGEZ_TOKEN_RAHUL$", f"  {owner}: {token_name(owner)}", text)
    text = _swap(r"^# Uncomment on the machine that runs ForgeZ\. ", "# ", text)
    block = re.search(r"^# backups:\n(?:#   .*\n)+", text, re.MULTILINE)
    if not block:
        raise SetupError("the shipped project.yaml has no backups section")
    return text.replace(block[0], re.sub(r"^# ", "", block[0], flags=re.MULTILINE))


def change_project(text: str, url: str, answers: Answers) -> str:
    """Change only what this run was asked to, so that a person's own edits stay."""
    text = _swap(r"^  url: .*$", f"  url: {url}", text)
    if answers.chatgpt or answers.openai_key:
        profile = "openai-subscription" if answers.chatgpt else "openai-key"
        for role in OPENAI_ROLES:
            pattern = rf"^  {role}: openai-(?:subscription|key)\b"
            text = re.sub(pattern, f"  {role}: {profile}", text, flags=re.MULTILINE)
    if answers.discord:
        text = set_section(text, "discord", discord_block(answers.discord, answers.owner, 8080))
    return text


def discord_block(found: Discord, owner: str, port: int) -> str:
    return (
        f"discord:\n  guild_id: {found.guild}\n  channel_id: {found.channel}\n"
        f"  role_id: {found.role}\n  users:\n    {found.user}: {owner}\n"
        f"  controller_url: http://127.0.0.1:{port}\n"
    )


def set_section(text: str, name: str, block: str) -> str:
    """Put a section in the place of the present one or of the example, or at the end."""
    present = rf"^{name}:.*\n(?: .*\n)*"
    example = rf"^# Uncomment .*\n(?:# .*\n)*?# {name}:.*\n(?:#   .*\n)*"
    for pattern in (present, example):
        if re.search(pattern, text, re.MULTILINE):
            return _swap(pattern, block, text)
    return f"{text.rstrip()}\n\n{block}"


def check_project(text: str, file: Path = PROJECT) -> Config:
    try:
        return Config.model_validate(yaml.safe_load(text))
    except (ValueError, yaml.YAMLError) as error:
        raise SetupError(f"{file} is not valid: {error}") from None


def missing_models(config: Config, known: dict[str, str], signed_in: bool) -> list[str]:
    """The models in use that still have no key or login."""
    missing = []
    for profile in config.used_models.values():
        if profile.credential_env:
            ready = all(known.get(variable) for variable in profile.credential_env)
        else:
            ready = signed_in or profile.billing == "local"
        if not ready:
            missing.append(profile.model)
    return missing


def interactive() -> bool:
    return sys.stdin.isatty()
