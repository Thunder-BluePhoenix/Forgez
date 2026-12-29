"""The setup command's decisions. The machine itself is not touched here."""

import subprocess
from pathlib import Path

import httpx
import pytest
import yaml

from controller.config import QA_CHECK, Config
from forgez_setup import forge, settings
from forgez_setup.host import SetupError
from forgez_setup.settings import Answers, Discord

ROOT = Path(__file__).parent.parent
URL = forge.URL


def project(answers: Answers, text: str = "") -> tuple[str, Config]:
    text = text or settings.new_project((ROOT / "project.yaml").read_text(), answers.owner)
    text = settings.change_project(text, URL, answers)
    return text, settings.check_project(text)


def test_the_shipped_example_becomes_this_machines_config() -> None:
    _, config = project(Answers("asha", openai_key="k" * 20))
    assert config.gitea.url == URL and config.gitea.reviewers == ["asha"]
    assert config.operators["asha"].token_env == "FORGEZ_TOKEN_ASHA" and len(config.operators) == 1
    assert str(config.data_dir) == "/var/lib/forgez/data"
    assert config.backups and str(config.backups.dir) == "/var/backups/forgez"
    assert {config.roles.lead, config.roles.test_writer, config.roles.qa} == {"openai-key"}
    assert config.roles.developer == "anthropic-key"
    assert config.discord is None


def test_a_second_run_changes_only_what_was_asked() -> None:
    text, _ = project(Answers("asha", openai_key="k" * 20))
    edited = text.replace("max_cost_per_task_usd: 5 ", "max_cost_per_task_usd: 9 ") + "# mine\n"
    same, _ = project(Answers("asha"), edited)
    assert same == edited

    first = Answers("asha", chatgpt=True, discord=Discord("t", 1, 2, 3, 4))
    text, config = project(first, edited)
    assert config.limits.max_cost_per_task_usd == 9 and text.endswith("# mine\n")
    assert config.roles.qa == "openai-subscription"
    assert config.discord and config.discord.users == {4: "asha"}

    first.discord = Discord("t", 1, 20, 3, 4)
    text, config = project(first, text)
    assert config.discord and config.discord.channel_id == 20
    assert text.count("discord:") == 1 and text.endswith("# mine\n")


def test_a_project_file_that_setup_cannot_read_is_refused() -> None:
    with pytest.raises(SetupError, match="by hand"):
        settings.change_project("project: x\n", URL, Answers("asha"))
    with pytest.raises(SetupError, match="not valid"):
        settings.check_project("project: x\n")


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CONTROLLER_ENV", "DISCORD_ENV", "SETUP_ENV"):
        monkeypatch.setattr(settings, name, tmp_path / name)
    return tmp_path


def test_secrets_are_private_and_survive_a_second_run(files: Path) -> None:
    settings.save_secrets(Answers("asha", anthropic_key="a" * 20))
    first = settings.read_env(settings.CONTROLLER_ENV)
    assert settings.CONTROLLER_ENV.stat().st_mode & 0o777 == 0o600
    assert len(first["FORGEZ_TOKEN_ASHA"]) > 30 and len(first["GITEA_WEBHOOK_SECRET"]) > 30
    assert not settings.DISCORD_ENV.exists()

    discord = Discord("bot-token", 1, 2, 3, 4)
    settings.save_secrets(Answers("asha", openai_key="o" * 20, discord=discord, known=first))
    second = settings.read_env(settings.CONTROLLER_ENV)
    assert second == first | {"OPENAI_API_KEY": "o" * 20}
    # The bridge gets the operator's token, and nothing of the controller's.
    assert settings.read_env(settings.DISCORD_ENV) == {
        "DISCORD_BOT_TOKEN": "bot-token",
        "FORGEZ_TOKEN_ASHA": first["FORGEZ_TOKEN_ASHA"],
    }


def test_missing_model_credentials_are_named(files: Path) -> None:
    _, config = project(Answers("asha"))
    assert len(settings.missing_models(config, signed_in=False)) == 2
    settings.save_env(settings.CONTROLLER_ENV, ANTHROPIC_API_KEY="a" * 20)
    assert settings.missing_models(config, signed_in=False) == [
        config.models["openai-subscription"].model
    ]
    assert settings.missing_models(config, signed_in=True) == []

    data = config.model_dump()
    data["models"]["local"] = {"model": "lab/small", "billing": "local"}
    data["routing"] = {"roles": {"developer": {"fallback": ["local", "openai-key"]}}}
    config = type(config).model_validate(
        data
        | {
            "models": data["models"]
            | {"openai-key": {"model": "openai/other", "credential_env": ["OPENAI_API_KEY"]}}
        }
    )
    assert settings.missing_models(config, signed_in=True) == ["openai/other"]


def discord_api(request: httpx.Request) -> httpx.Response:
    if request.headers["Authorization"] != f"Bot {'t' * 30}":
        return httpx.Response(401)
    roles = [
        {"id": "100", "name": "@everyone", "managed": False},
        {"id": "301", "name": "ForgeZ bot", "managed": True},
        {"id": "300", "name": "Forge", "managed": False},
    ]
    answers = {
        "/api/v10/applications/@me": {"id": "500"},
        "/api/v10/channels/200": {"id": "200"},
        "/api/v10/guilds/100": {"owner_id": "400", "roles": roles},
    }
    found = answers.get(request.url.path)
    return httpx.Response(200, json=found) if found else httpx.Response(403)


def answer(monkeypatch: pytest.MonkeyPatch, token: str, *lines: str) -> Discord | None:
    left = iter(lines)
    monkeypatch.setattr("getpass.getpass", lambda _: token)
    monkeypatch.setattr("builtins.input", lambda _: next(left))
    return settings.ask_discord(httpx.Client(transport=httpx.MockTransport(discord_api)))


def test_discord_ids_come_from_a_link_and_a_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    channels = "https://discord.com/channels"
    lines = ["general", f"{channels}/100/999", f"{channels}/100/200", "7", "1", ""]
    assert answer(monkeypatch, "t" * 30, *lines) == Discord("t" * 30, 100, 200, 300, 400)
    shown = capsys.readouterr().out
    assert "client_id=500" in shown and "t" * 30 not in shown
    assert "@everyone" not in shown and "ForgeZ bot" not in shown


def test_an_older_rule_stops_letting_the_owner_skip_the_checks() -> None:
    _, config = project(Answers("asha"))
    rule = {"block_admin_merge_override": False}
    sent: list[tuple[str, str]] = []

    def gitea(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            hook = {"config": {"url": "http://127.0.0.1:8080/webhooks/gitea"}}
            return httpx.Response(200, json=[hook] if "/hooks" in request.url.path else rule)
        sent.append((request.method, request.url.path))
        rule.update(yaml.safe_load(request.content))
        return httpx.Response(200)

    api = forge.Api(URL, "token", httpx.MockTransport(gitea))
    forge.protect(api, config, "secret")
    forge.protect(api, config, "secret")
    assert sent == [("PATCH", f"/api/v1/repos/{config.repo}/branch_protections/main")]
    assert rule == {"block_admin_merge_override": True}


def test_a_wrong_discord_token_leaves_discord_out(monkeypatch: pytest.MonkeyPatch) -> None:
    assert answer(monkeypatch, "x" * 30) is None


def test_main_is_protected_and_the_webhook_is_added_once() -> None:
    _, config = project(Answers("asha"))
    sent: dict[str, dict] = {}
    hooks: list[dict] = []

    def gitea(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path.endswith("/hooks"):
                return httpx.Response(200, json=hooks)
            return httpx.Response(200 if sent else 404, json=sent.get("branch_protections"))
        name = request.url.path.rpartition("/")[2]
        assert name not in sent
        sent[name] = yaml.safe_load(request.content)
        if name == "hooks":
            hooks.append(sent[name])
        return httpx.Response(201)

    api = forge.Api(URL, "token", httpx.MockTransport(gitea))
    forge.protect(api, config, "secret")
    forge.protect(api, config, "secret")
    rule = sent["branch_protections"]
    assert rule["enable_push"] is False and rule["required_approvals"] == 1
    assert rule["merge_whitelist_usernames"] == ["asha"]
    assert rule["block_admin_merge_override"] is True
    assert QA_CHECK in rule["status_check_contexts"] and len(rule["status_check_contexts"]) == 5
    assert sent["hooks"]["config"]["secret"] == "secret"


def test_the_runner_config_names_the_image_to_build(monkeypatch: pytest.MonkeyPatch) -> None:
    config = ROOT / "infra/bench/runner-config.yaml"
    monkeypatch.setattr(forge, "RUNNER_CONFIG", config)
    assert (
        forge.bench_image() == yaml.safe_load(config.read_text())["runner"]["envs"]["FORGEZ_IMAGE"]
    )


def test_the_installers_are_valid() -> None:
    subprocess.run(["sh", "-n", ROOT / "install.sh"], check=True)
    # Windows PowerShell 5.1 reads a file without a mark as an old code page.
    assert (ROOT / "install.ps1").read_text().isascii()


def test_localhost_leads_to_the_port_of_gitea() -> None:
    socket = (ROOT / "infra/host/forgez-gitea.socket").read_text()
    assert f"ListenStream=127.0.0.1:{forge.PORT}\n" in socket
