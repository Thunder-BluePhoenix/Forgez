"""HTTP surface: the signed Gitea webhook and the operator API.

Webhook handlers only store the event. They never start work.
"""

# No "from __future__ import annotations" here: FastAPI could not resolve the
# local Operator alias, and would read the caller's identity from the query.

import hashlib
import hmac
import json
import logging
import time
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from adapters.gitea import normalize, signature_ok
from controller.config import Config
from controller.engine import Engine
from controller.report import report
from controller.service import STALL_SECONDS
from controller.store import Conflict, NotFound, Store, Task, task_key

log = logging.getLogger("forgez.api")

MAX_WEBHOOK_BYTES = 1_000_000
AUDIT_PAGE = 100


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewTask(Body):
    title: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")
    requirement: str = Field(min_length=1, max_length=20_000)
    acceptance: list[str] = Field(min_length=1, max_length=50)


class Approve(Body):
    revision: int


class Retry(Body):
    note: str = Field("", max_length=20_000)
    rewrite_tests: bool = False
    add_budget_usd: float = Field(0, ge=0, allow_inf_nan=False)


def view(task: Task) -> dict[str, Any]:
    return {**task, "key": task_key(task["id"]), "acceptance": json.loads(task["acceptance"])}


def create_app(
    config: Config, store: Store, engine: Engine, webhook_secret: str, operators: dict[str, str]
) -> FastAPI:
    """``operators`` maps a caller's name to the token they must send."""
    app = FastAPI(title="ForgeZ controller", docs_url=None, redoc_url=None, openapi_url=None)

    def operator(authorization: Annotated[str, Header()] = "") -> str:
        given = authorization.removeprefix("Bearer ").encode()
        for name, token in operators.items():
            if hmac.compare_digest(given, token.encode()):
                return name
        raise HTTPException(401, "unknown operator token")

    Operator = Annotated[str, Depends(operator)]

    @app.exception_handler(Conflict)
    def _conflict(_: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(NotFound)
    def _not_found(_: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        """No sign-in, for an uptime check. The engine must be moving, not only this server."""
        if time.monotonic() - engine.beat > STALL_SECONDS:
            raise HTTPException(503, "the engine has stopped")
        return {"status": "ok"}

    @app.post("/webhooks/gitea", status_code=202)
    async def gitea_webhook(
        request: Request,
        x_gitea_signature: Annotated[str, Header()] = "",
        x_gitea_delivery: Annotated[str, Header()] = "",
        x_gitea_event_type: Annotated[str, Header()] = "",
    ) -> dict[str, str]:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WEBHOOK_BYTES:
                raise HTTPException(413, "payload too large")
        if not signature_ok(webhook_secret, body, x_gitea_signature):
            raise HTTPException(401, "bad signature")
        if not x_gitea_delivery:
            raise HTTPException(400, "missing delivery ID")
        digest = hashlib.sha256(body).hexdigest()
        try:
            payload = json.loads(body)
            if payload["repository"]["full_name"].lower() != config.repo.lower():
                raise HTTPException(403, "unknown repository")
            event = normalize(x_gitea_event_type, config.repo, payload, digest)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise HTTPException(400, "unexpected payload") from error
        if event is None:
            return {"status": "ignored"}
        fresh = store.add_event(
            "gitea", x_gitea_delivery, event.dedupe_key, event.type, event.payload, digest
        )
        return {"status": "stored" if fresh else "duplicate"}

    @app.post("/tasks", status_code=201)
    def create(new: NewTask, who: Operator) -> dict[str, Any]:
        return view(
            store.create_task(
                config.project,
                new.title,
                new.requirement,
                new.acceptance,
                config.limits.max_cost_per_task_usd,
                who,
            )
        )

    @app.get("/tasks")
    def index(_: Operator) -> list[dict[str, Any]]:
        return [view(task) for task in store.tasks()]

    @app.get("/tasks/{task_id}")
    def show(task_id: int, _: Operator) -> dict[str, Any]:
        attempts = [
            {k: v for k, v in attempt.items() if k != "lease_token"}
            for attempt in store.attempts(task_id)
        ]
        return {**view(store.task(task_id)), "attempts": attempts, "audit": store.audit(task_id)}

    @app.post("/tasks/{task_id}/approve")
    def approve(task_id: int, body: Approve, who: Operator) -> dict[str, Any]:
        return view(store.approve(task_id, body.revision, who))

    @app.post("/tasks/{task_id}/retry")
    def retry(task_id: int, body: Retry, who: Operator) -> dict[str, Any]:
        return view(
            engine.retry(
                store.task(task_id), who, body.note, body.rewrite_tests, body.add_budget_usd
            )
        )

    @app.post("/tasks/{task_id}/recheck")
    def recheck(task_id: int, who: Operator) -> dict[str, Any]:
        return view(engine.recheck(store.task(task_id), who))

    @app.post("/tasks/{task_id}/pause")
    def pause(task_id: int, who: Operator) -> dict[str, Any]:
        return view(store.set_paused(task_id, True, who))

    @app.post("/tasks/{task_id}/resume")
    def resume(task_id: int, who: Operator) -> dict[str, Any]:
        return view(store.set_paused(task_id, False, who))

    @app.post("/tasks/{task_id}/request-review")
    def request_review(task_id: int, who: Operator) -> dict[str, Any]:
        try:
            return view(engine.request_review(store.task(task_id), who))
        except httpx.HTTPError as error:
            raise HTTPException(502, f"Gitea did not accept the request: {error}") from error

    @app.post("/tasks/{task_id}/cancel")
    def cancel(task_id: int, who: Operator) -> dict[str, Any]:
        return view(store.cancel(task_id, who))

    @app.get("/project")
    def project(_: Operator) -> dict[str, Any]:
        return store.project(config.project)

    @app.post("/project/pause")
    def pause_project(who: Operator) -> dict[str, Any]:
        log.info("%s paused the project", who)
        return store.set_project_paused(config.project, True)

    @app.post("/project/resume")
    def resume_project(who: Operator) -> dict[str, Any]:
        log.info("%s resumed the project", who)
        return store.set_project_paused(config.project, False)

    @app.post("/project/halt")
    def halt_project(who: Operator) -> dict[str, Any]:
        engine.halt(who)
        return store.project(config.project)

    @app.get("/metrics")
    def metrics(_: Operator) -> dict[str, Any]:
        return engine.monitor.measures()

    @app.get("/report")
    def task_report(_: Operator) -> dict[str, Any]:
        return report(store)

    @app.get("/alerts")
    def alerts(_: Operator, after: int | None = None) -> dict[str, Any]:
        """Alerts raised and cleared after an ID, in order, and those that are open now."""
        return {
            "last_id": store.last_alert_id(),
            "open": store.open_alerts(),
            "entries": [] if after is None else store.alerts_after(after, AUDIT_PAGE),
        }

    @app.get("/audit")
    def audit(
        _: Operator,
        after: int | None = None,
        x_forgez_client: Annotated[str, Header()] = "",
    ) -> dict[str, Any]:
        """Entries after an ID, in order. Without ``after``, only where the trail ends now."""
        if x_forgez_client == "discord" and after is not None:
            engine.monitor.bridge_read(after)
        return {
            "last_id": store.last_audit_id(),
            "entries": [] if after is None else store.audit_after(after, AUDIT_PAGE),
        }

    return app
