"""The staging service's own config. It shares nothing with the controller's: no secret, no file."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import Field, field_validator

from controller.config import Strict


class Source(Strict):
    """Where the code comes from. The account needs read access only."""

    url: str
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    base_branch: str = "main"
    user: str
    token_env: str = "GITEA_READ_TOKEN"
    # Only a merge by one of these people goes to staging, whatever the controller says.
    reviewers: list[str] = Field(min_length=1)


class StagingConfig(Strict):
    controller_url: str = Field(pattern=r"^https?://")
    # Reach the controller through this Unix socket, for a service that cannot see its port.
    controller_socket: Path | None = None
    token_env: str = "FORGEZ_STAGING_TOKEN"
    gitea: Source
    data_dir: Path
    bench: Path
    site: str = Field(pattern=r"^[\w.-]+$")
    app: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    # Where the site answers. The checks open these paths as a visitor.
    site_url: str = Field(pattern=r"^https?://")
    smoke_paths: list[str] = ["/login"]
    # Makes the site's processes load the new code.
    restart: list[str] = Field(min_length=1)
    step_minutes: int = Field(30, ge=1)
    keep_backups: int = Field(10, ge=1)
    poll_seconds: int = Field(10, ge=1)

    @field_validator("data_dir", "bench")
    @classmethod
    def _absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("write the whole path, from /")
        return value

    @field_validator("smoke_paths")
    @classmethod
    def _paths(cls, value: list[str]) -> list[str]:
        if not all(path.startswith("/") for path in value):
            raise ValueError("each path starts with /")
        return value


def load(path: Path) -> StagingConfig:
    return StagingConfig.model_validate(yaml.safe_load(path.read_text()))
