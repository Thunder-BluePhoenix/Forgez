"""Typed project configuration.

Secrets never live here. The config names environment variables, and the
process environment holds the values.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Paths no agent may change, whatever the project config says. They steer CI or
# the agent itself, so an edit here could switch off the checks on that agent.
ALWAYS_PROTECTED = (
    ".gitea/**",
    ".github/**",
    ".omp/**",
    ".claude/**",
    "**/AGENTS.md",
    "**/CLAUDE.md",
    "**/.gitattributes",
    "**/conftest.py",
    "**/pytest.ini",
    "**/tox.ini",
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# The commit status that carries QA's verdict in Gitea.
QA_CHECK = "ForgeZ / QA"


class Limits(Strict):
    repair_attempts: int = Field(3, ge=0)
    review_rounds: int = Field(4, ge=0)
    # How often QA may report a defect before a person has to decide.
    discussion_rounds: int = Field(4, ge=0)
    run_failures: int = Field(3, ge=1)
    concurrent_writers: int = Field(1, ge=1)
    max_minutes_per_attempt: int = Field(30, ge=1)
    max_cost_per_task_usd: float = Field(gt=0)
    max_changed_files: int = Field(50, ge=1)
    ci_timeout_minutes: int = Field(60, ge=1)
    lease_seconds: int = Field(60, ge=5)
    reconcile_seconds: int = Field(30, ge=1)
    # Stop early when this many repairs in a row left exactly the same failure.
    repeated_failures: int = Field(2, ge=1)
    # Agent output under data_dir/runs is deleted after this many days.
    keep_run_days: int = Field(30, ge=1)


class ModelProfile(Strict):
    model: str
    credential_env: list[str] = []
    # OMP's own state directory. Set it to use a login made with `omp login`
    # instead of an API key, or to supply a models.yml.
    agent_dir: Path | None = None
    thinking: str | None = None

    @field_validator("agent_dir")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        value = value.expanduser()
        if not value.is_absolute():
            raise ValueError("agent_dir must be an absolute path or start with ~")
        return value

    @field_validator("model")
    @classmethod
    def _exact(cls, value: str) -> str:
        provider, _, model = value.partition("/")
        if not provider or not model:
            raise ValueError(
                "use the exact provider/model id; fuzzy names can change model silently"
            )
        return value


class Roles(Strict):
    lead: str
    test_writer: str
    developer: str
    qa: str


class Sandbox(Strict):
    mode: Literal["bubblewrap", "none"] = "bubblewrap"
    read_only: list[Path] = []
    # Must be set to run agents with no isolation from the controller's files.
    i_accept_no_isolation: bool = False

    @model_validator(mode="after")
    def _explicit(self) -> Sandbox:
        if self.mode == "none" and not self.i_accept_no_isolation:
            raise ValueError("sandbox.mode 'none' also needs i_accept_no_isolation: true")
        return self


class Omp(Strict):
    command: list[str] = ["omp"]
    tools: list[str] = ["read", "write", "edit", "bash", "grep", "glob"]
    sandbox: Sandbox = Sandbox()


class Alerts(Strict):
    """When to call a person. The three resource limits also hold back new agent runs."""

    queue_minutes: int = Field(default=10, ge=1)
    # Longer than a normal CI run, shorter than limits.ci_timeout_minutes.
    ci_minutes: int = Field(default=30, ge=1)
    failing_minutes: int = Field(default=5, ge=1)
    min_free_disk_gb: float = Field(default=5, ge=0)
    min_free_memory_mb: int = Field(default=1024, ge=0)
    max_load_per_cpu: float = Field(default=4, gt=0)


class Backups(Strict):
    dir: Path
    keep: int = Field(default=14, ge=1)
    max_age_hours: int = Field(default=36, ge=1)


class Gitea(Strict):
    url: str
    bot_user: str
    token_env: str = "GITEA_BOT_TOKEN"
    webhook_secret_env: str = "GITEA_WEBHOOK_SECRET"
    # Gitea logins whose "request changes" reviews start another round.
    reviewers: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _bot_is_not_reviewer(self) -> Gitea:
        if self.bot_user in self.reviewers:
            raise ValueError("the bot account cannot be a reviewer")
        return self


class Access(StrEnum):
    """What a person may do in this project. Each level includes the ones before it."""

    READ = "read"
    # Write drafts and handle tasks, including every way to stop one.
    WORK = "work"
    # Decide what agents may do and spend: approve, retry, and lift a project-wide stop.
    APPROVE = "approve"

    def allows(self, needed: Access) -> bool:
        levels = list(Access)
        return levels.index(self) >= levels.index(needed)


class Operator(Strict):
    token_env: str
    access: Access = Access.APPROVE


RoleName = Literal["lead", "test_writer", "developer", "qa"]


class KnowledgeFolder(Strict):
    """Documents from outside the repository that agents may use. Listing one approves it."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    path: Path
    # The agents that may see it. Their model's provider then gets its text.
    roles: list[RoleName] = ["lead", "test_writer", "developer", "qa"]
    # What a person needs to find it through the API.
    access: Access = Access.WORK

    @field_validator("name")
    @classmethod
    def _not_the_repo(cls, value: str) -> str:
        if value == "repo":
            raise ValueError("'repo' stands for the repository; choose another name")
        return value


class Knowledge(Strict):
    """What agents can look up besides their checkout. See README.md."""

    # Files of the repository to leave out. Agents still see them in their checkout.
    exclude: list[str] = []
    folders: list[KnowledgeFolder] = []

    @model_validator(mode="after")
    def _names(self) -> Knowledge:
        if len({folder.name for folder in self.folders}) < len(self.folders):
            raise ValueError("two knowledge folders have the same name")
        return self


class Discord(Strict):
    """Settings for the Discord bridge. The controller itself does not use them."""

    guild_id: int
    # Commands work in this channel and its threads. Each task gets a thread here.
    channel_id: int
    # A person needs this role and an entry in ``users``.
    role_id: int
    # Discord user ID -> the name under ``operators`` they act as.
    users: dict[int, str] = Field(min_length=1)
    token_env: str = "DISCORD_BOT_TOKEN"
    controller_url: str = "http://127.0.0.1:8080"


class Config(Strict):
    project: str
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    base_branch: str = "main"
    data_dir: Path = Path("var")
    gitea: Gitea
    # Commit-status contexts, exactly as Gitea shows them on a commit.
    required_checks: list[str] = Field(min_length=1)
    # The required checks that run tests. At least one must fail on the red commit.
    test_checks: list[str] = Field(min_length=1)
    # Environment setup checks. A failure here is never treated as a code defect.
    infra_checks: list[str] = []
    test_paths: list[str] = Field(min_length=1)
    protected_paths: list[str] = []
    limits: Limits
    models: dict[str, ModelProfile]
    roles: Roles
    omp: Omp = Omp()
    # API caller name -> their token's environment variable and what they may do.
    operators: dict[str, Operator] = Field(min_length=1)
    discord: Discord | None = None
    alerts: Alerts = Alerts()
    backups: Backups | None = None
    knowledge: Knowledge | None = None

    @field_validator("operators", mode="before")
    @classmethod
    def _short_operator(cls, value: Any) -> Any:
        """``rahul: VARIABLE`` is short for full access with the token in that variable."""
        if not isinstance(value, dict):
            return value
        return {k: {"token_env": v} if isinstance(v, str) else v for k, v in value.items()}

    @model_validator(mode="after")
    def _references(self) -> Config:
        if not set(self.test_checks) <= set(self.required_checks):
            raise ValueError("every one of test_checks must also be in required_checks")
        if QA_CHECK in (*self.required_checks, *self.infra_checks):
            raise ValueError(f"{QA_CHECK!r} is set by ForgeZ after CI, so it cannot wait for it")
        for profile in self.roles.model_dump().values():
            if profile not in self.models:
                raise ValueError(f"role uses unknown model profile {profile!r}")
        # The same model reached through another provider is still the same model.
        qa, developer = (
            self.models[profile].model.rpartition("/")[2]
            for profile in (self.roles.qa, self.roles.developer)
        )
        if qa == developer:
            raise ValueError("roles.qa must use a different model from roles.developer")
        for name in self.discord.users.values() if self.discord else ():
            if name not in self.operators:
                raise ValueError(f"discord.users names unknown operator {name!r}")
        return self

    @property
    def all_protected(self) -> tuple[str, ...]:
        return ALWAYS_PROTECTED + tuple(self.protected_paths)


def load_config(path: Path) -> Config:
    config = Config.model_validate(yaml.safe_load(path.read_text()))
    root = path.resolve().parent
    changed: dict[str, Any] = {"data_dir": root / config.data_dir}
    if config.backups:
        folder = root / config.backups.dir
        changed["backups"] = config.backups.model_copy(update={"dir": folder})
    if config.knowledge:
        folders = []
        for item in config.knowledge.folders:
            path, data = (root / item.path.expanduser()).resolve(), changed["data_dir"].resolve()
            if path.is_relative_to(data) or data.is_relative_to(path):
                raise ValueError(f"knowledge folder {item.name!r} overlaps data_dir")
            folders.append(item.model_copy(update={"path": path}))
        changed["knowledge"] = config.knowledge.model_copy(update={"folders": folders})
    return config.model_copy(update=changed)


class MissingSecret(RuntimeError):
    pass


def secret(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise MissingSecret(f"environment variable {name} is not set")
    return value
