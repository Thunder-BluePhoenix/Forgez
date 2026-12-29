from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from controller.config import (
    Access,
    Config,
    MissingSecret,
    ModelProfile,
    Sandbox,
    access_tokens,
    load_config,
)
from controller.policy import matches
from staging.config import load as load_staging
from tests.conftest import make_config


def test_shipped_example_is_valid() -> None:
    config = load_config(Path(__file__).parent.parent / "project.yaml")
    assert config.roles.test_writer != config.roles.developer


@pytest.mark.parametrize(
    "change",
    [
        {"test_checks": ["not required"]},
        {"required_checks": []},
        {"roles": {"lead": "lead", "test_writer": "gpt", "developer": "unknown", "qa": "qa"}},
        {"gitea": {"url": "http://g", "bot_user": "bot", "reviewers": ["bot"]}},
        {"surprise": 1},
        {"roles": {"lead": "lead", "test_writer": "gpt", "developer": "coder", "qa": "coder"}},
        {"routing": {"roles": {"developer": {"fallback": ["unknown"]}}}},
        {"routing": {"roles": {"developer": {"fallback": ["coder"]}}}},
        {"routing": {"roles": {"developer": {"fallback": ["qa"]}}}},
        {"routing": {"roles": {"reviewer": {"fallback": ["gpt"]}}}},
        {"required_checks": ["Bench / test (pull_request)", "ForgeZ / QA"]},
        {"discord": {"guild_id": 1, "channel_id": 2, "role_id": 3, "users": {4: "unknown"}}},
        {"discord": {"guild_id": 1, "channel_id": 2, "role_id": 3, "users": {}}},
        {"operators": {"rahul": {"token_env": "A", "access": "admin"}}},
    ],
)
def test_unsafe_config_is_refused(tmp_path: Path, change: dict) -> None:
    good = make_config(tmp_path).model_dump()
    with pytest.raises(ValidationError):
        Config.model_validate(good | change)


def test_qa_cannot_be_the_developer_through_another_provider(tmp_path: Path) -> None:
    config = make_config(tmp_path).model_dump()
    config["models"]["qa"]["model"] = "openrouter/anthropic/developer"
    with pytest.raises(ValidationError, match="different model"):
        Config.model_validate(config)


def test_fuzzy_model_and_implicit_no_sandbox_are_refused() -> None:
    with pytest.raises(ValidationError):
        ModelProfile(model="opus")
    with pytest.raises(ValidationError):
        Sandbox(mode="none")


def test_an_operator_has_full_access_unless_told_otherwise(tmp_path: Path) -> None:
    given = {"rahul": "A", "guest": {"token_env": "B", "access": "read"}}
    config = Config.model_validate(make_config(tmp_path).model_dump() | {"operators": given})
    operators = config.operators
    assert operators["rahul"].token_env == "A" and operators["rahul"].access is Access.APPROVE
    assert operators["guest"].access is Access.READ


def test_the_example_configs_are_valid() -> None:
    """Also the release section, which is commented out until there is a staging site."""
    root = Path(__file__).parents[1]
    text = (root / "project.yaml").read_text()
    start, end = text.index("# release:"), text.index("# Uncomment to use the Discord bridge")
    section = "".join(line.removeprefix("# ") for line in text[start:end].splitlines(True))
    config = Config.model_validate(yaml.safe_load(text + section))
    assert config.release and all(name.endswith("(push)") for name in config.release.checks)
    staging = load_staging(root / "infra/staging/staging.yaml")
    assert staging.token_env == config.release.token_env
    assert (staging.gitea.repo, staging.gitea.reviewers) == (config.repo, config.gitea.reviewers)


@pytest.mark.parametrize(
    "path",
    [
        ".agents/SYSTEM.md",
        ".agent/rules/x.md",
        "app/.omp/RULES.md",
        ".gitmodules",
        ".mcp.json",
        "app/pytest.toml",
        ".gitea/workflows/bench.yml",
    ],
)
def test_what_steers_agents_and_tests_is_always_protected(tmp_path: Path, path: str) -> None:
    assert matches(path, make_config(tmp_path).all_protected)


def test_tokens_must_be_long_and_different(monkeypatch: pytest.MonkeyPatch) -> None:
    names = {"operator a": "TOKEN_A", "webhook": "HOOK"}
    monkeypatch.setenv("TOKEN_A", "a" * 16)
    monkeypatch.setenv("HOOK", "short")
    with pytest.raises(MissingSecret, match="HOOK needs at least 16"):
        access_tokens(names)
    monkeypatch.setenv("HOOK", "a" * 16)
    with pytest.raises(MissingSecret, match="must differ"):
        access_tokens(names)
    monkeypatch.setenv("HOOK", "b" * 16)
    assert access_tokens(names) == {"operator a": "a" * 16, "webhook": "b" * 16}


@pytest.mark.parametrize("host", ["https://pypi.org", "*.example.com", "a b", "x:port"])
def test_a_host_for_the_sandbox_is_only_a_name(host: str) -> None:
    with pytest.raises(ValidationError):
        Sandbox(hosts=[host])
