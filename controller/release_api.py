"""The part of the HTTP API about releases: for people, and for the staging service."""

# No "from __future__ import annotations" here, for the same reason as in api.py.

import hmac
import json
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from controller.config import Access
from controller.releases import Releases, view

EVENT_PAGE = 100

Line = Annotated[str, Field(max_length=2000)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApproveRelease(Body):
    sha: str
    note: Line = ""


class RejectRelease(Body):
    note: Line = Field(min_length=1)


class Leased(Body):
    lease: str


class Step(Leased):
    step: str = Field(max_length=200)


class StagingCheck(Body):
    name: str = Field(max_length=200)
    ok: bool
    detail: Line = ""


class Finish(Leased):
    ok: bool
    reason: Line
    artifact_sha256: str = Field("", pattern=r"^([0-9a-f]{64})?$")
    backup: Line = ""
    checks: list[StagingCheck] = Field([], max_length=100)
    patches: list[Line] = Field([], max_length=1000)


def add_release_routes(
    app: FastAPI,
    releases: Releases,
    need: Callable[[Access], Callable[[str], str]],
    staging_token: str,
) -> None:
    store = releases.store

    Reader = Annotated[str, Depends(need(Access.READ))]
    Worker = Annotated[str, Depends(need(Access.WORK))]
    Approver = Annotated[str, Depends(need(Access.APPROVE))]

    def staging_service(authorization: Annotated[str, Header()] = "") -> None:
        """Not an operator: this token opens nothing else, and no operator's token opens this."""
        given = authorization.removeprefix("Bearer ").encode()
        if not staging_token or not hmac.compare_digest(given, staging_token.encode()):
            raise HTTPException(401, "unknown staging token")
        releases.staging_seen_at = releases.clock()

    @app.get("/releases")
    def index(_: Reader) -> list[dict[str, Any]]:
        return [view(release) for release in store.all()]

    @app.get("/releases/{release_id}")
    def show(release_id: int, _: Reader) -> dict[str, Any]:
        settings = releases.settings
        return {
            **view(store.get(release_id)),
            "staging_url": settings.staging_url if settings else None,
            "events": store.events(release_id),
        }

    @app.get("/release-events")
    def events(_: Reader, after: int | None = None) -> dict[str, Any]:
        """Like ``/audit``, for releases."""
        return {
            "last_id": store.last_event_id(),
            "entries": [] if after is None else store.events_after(after, EVENT_PAGE),
        }

    @app.post("/releases/{release_id}/approve")
    def approve(release_id: int, body: ApproveRelease, who: Approver) -> dict[str, Any]:
        return view(releases.approve(release_id, body.sha, who, body.note.strip()))

    @app.post("/releases/{release_id}/reject")
    def reject(release_id: int, body: RejectRelease, who: Approver) -> dict[str, Any]:
        return view(releases.reject(release_id, who, body.note.strip()))

    @app.post("/releases/{release_id}/retry")
    def retry(release_id: int, who: Worker) -> dict[str, Any]:
        return view(releases.retry(release_id, who))

    @app.get("/staging", dependencies=[Depends(staging_service)])
    def hello() -> dict[str, str]:
        """For the staging service's own setup check."""
        return {"project": releases.config.project}

    @app.post("/staging/claim", dependencies=[Depends(staging_service)])
    def claim() -> dict[str, Any]:
        """The next release for staging, if there is one."""
        release = store.claim()
        if release is None:
            return {"release": None}
        return {
            "release": {"id": release["id"], "sha": release["sha"], "lease": release["lease_token"]}
        }

    @app.post(
        "/staging/{release_id}/step", status_code=204, dependencies=[Depends(staging_service)]
    )
    def step(release_id: int, body: Step) -> None:
        store.step(release_id, body.lease, body.step)

    @app.post(
        "/staging/{release_id}/finish", status_code=204, dependencies=[Depends(staging_service)]
    )
    def finish(release_id: int, body: Finish) -> None:
        store.finish(
            release_id,
            body.lease,
            body.ok,
            body.reason,
            artifact_sha256=body.artifact_sha256,
            backup=body.backup,
            checks=json.dumps([check.model_dump() for check in body.checks]),
            patches=json.dumps(body.patches),
        )
