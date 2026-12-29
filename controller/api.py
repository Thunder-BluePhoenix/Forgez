"""HTTP surface: the signed Gitea webhook and the operator API.

Webhook handlers only store the event. They never start work.
"""

# No "from __future__ import annotations" here: FastAPI could not resolve local
# aliases such as Reader, and would read the caller's identity from the query.

import hashlib
import hmac
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Callable
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from adapters.gitea import normalize, signature_ok
from adapters.omp import activity
from controller.config import QA_CHECK, Access, Config
from controller.engine import Engine
from controller.knowledge import Hit, Index, ItemKind, KnowledgeError
from controller.release_api import add_release_routes
from controller.report import report
from controller.service import STALL_SECONDS
from controller.store import Conflict, NotFound, Store, Task, task_key
from controller.workspace import GitError

log = logging.getLogger("forgez.api")

MAX_WEBHOOK_BYTES = 1_000_000
AUDIT_PAGE = 100
SESSION_PREFIX = "fzs_"
SESSION_SECONDS = 14 * 86400


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewTask(Body):
    title: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")
    requirement: str = Field(min_length=1, max_length=20_000)
    acceptance: list[str] = Field(min_length=1, max_length=50)
    # The caller's own name for it. A second request with the same one gets the first one's task.
    reference: str = Field("", max_length=200)


class Approve(Body):
    revision: int


class Retry(Body):
    note: str = Field("", max_length=20_000)
    rewrite_tests: bool = False
    add_budget_usd: float = Field(0, ge=0, allow_inf_nan=False)


def view(task: Task) -> dict[str, Any]:
    parsed = {name: json.loads(task[name]) for name in ("acceptance", "files")}
    return {**task, **parsed, "key": task_key(task["id"])}


def hit_view(hit: Hit) -> dict[str, Any]:
    return {
        "id": hit.item.id,
        "kind": hit.item.kind,
        "title": hit.item.title,
        "source": hit.item.source,
        "heading": hit.heading,
        "lines": hit.lines,
        "snippet": hit.snippet,
        "because": hit.because,
    }


def create_app(
    config: Config,
    store: Store,
    engine: Engine,
    webhook_secret: str,
    operators: dict[str, str],
    staging_token: str = "",
) -> FastAPI:
    """``operators`` maps a caller's name to the token they must send."""
    app = FastAPI(title="ForgeZ controller", docs_url=None, redoc_url=None, openapi_url=None)

    def token_owner(authorization: Annotated[str, Header()] = "") -> str:
        given = authorization.removeprefix("Bearer ").encode()
        for name, token in operators.items():
            if hmac.compare_digest(given, token.encode()):
                return name
        raise HTTPException(401, "unknown operator token")

    def session_digest(name: str, session: str) -> str:
        """Keyed with the operator's token, so replacing that token also ends their sessions."""
        return hmac.new(operators[name].encode(), session.encode(), hashlib.sha256).hexdigest()

    def caller(authorization: Annotated[str, Header()] = "") -> str:
        """Whoever sent an operator token, or a session token made with one."""
        given = authorization.removeprefix("Bearer ")
        if given.startswith(SESSION_PREFIX):
            for name in operators:
                if store.session(session_digest(name, given), name):
                    return name
            raise HTTPException(401, "the session has ended")
        return token_owner(authorization)

    def need(access: Access) -> Callable[[str], str]:
        def check(who: Annotated[str, Depends(caller)]) -> str:
            has = config.operators[who].access
            if not has.allows(access):
                raise HTTPException(
                    403,
                    f"{who} has {has} access to {config.project}, and this needs {access} access",
                )
            return who

        return check

    Reader = Annotated[str, Depends(need(Access.READ))]
    Worker = Annotated[str, Depends(need(Access.WORK))]
    Approver = Annotated[str, Depends(need(Access.APPROVE))]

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

    @app.post("/sessions", status_code=201)
    def sign_in(who: Annotated[str, Depends(token_owner)]) -> dict[str, Any]:
        """Trade an operator token for one that ends by itself, for the dashboard's cookie."""
        session = SESSION_PREFIX + secrets.token_urlsafe(32)
        expires_at = store.clock() + SESSION_SECONDS
        store.add_session(session_digest(who, session), who, expires_at)
        log.info("%s signed in", who)
        return {"token": session, "expires_in": SESSION_SECONDS}

    @app.delete("/sessions/current", status_code=204)
    def sign_out(who: Reader, authorization: Annotated[str, Header()]) -> None:
        store.end_session(session_digest(who, authorization.removeprefix("Bearer ")))

    @app.get("/me")
    def me(who: Reader) -> dict[str, Any]:
        return {
            "name": who,
            "access": config.operators[who].access,
            "project": config.project,
            "repo": config.repo,
            "releases": config.release is not None,
        }

    @app.get("/version")
    def version(_: Reader) -> dict[str, str]:
        """A cheap call for a reader that waits for something to change."""
        return {"version": store.version(config.project)}

    @app.post("/tasks", status_code=201)
    def create(new: NewTask, who: Worker) -> dict[str, Any]:
        return view(
            store.create_task(
                config.project,
                new.title,
                new.requirement,
                new.acceptance,
                config.limits.max_cost_per_task_usd,
                who,
                new.reference,
            )
        )

    @app.get("/tasks")
    def index(_: Reader) -> list[dict[str, Any]]:
        stopped_in, waits_for = store.stopped_in(), store.waits_for()
        return [
            view(t)
            | {"stopped_in": stopped_in.get(t["id"]), "waits_for": waits_for.get(t["id"], "")}
            for t in store.tasks()
        ]

    @app.get("/tasks/{task_id}")
    def show(task_id: int, _: Reader) -> dict[str, Any]:
        attempts = [
            {k: v for k, v in attempt.items() if k != "lease_token"}
            for attempt in store.attempts(task_id)
        ]
        return {
            **view(store.task(task_id)),
            "waits_for": store.waits_for().get(task_id, ""),
            "attempts": attempts,
            "approvals": store.approvals(task_id),
            "audit": store.audit(task_id),
        }

    @app.get("/tasks/{task_id}/pull")
    def pull(task_id: int, _: Reader) -> dict[str, Any]:
        """The pull request as Gitea shows it now, with the checks of the task's own commit."""
        task = store.task(task_id)
        if task["pr_number"] is None:
            raise NotFound(f"{task_key(task_id)} has no pull request yet")
        try:
            found = engine.gitea.evidence(task["pr_number"], task["head_sha"])
        except httpx.HTTPError as error:
            raise HTTPException(502, f"Gitea did not answer: {error}") from error
        for check in found["checks"]:
            name = check["context"]
            check["role"] = (
                "required"
                if name in (*config.required_checks, QA_CHECK)
                else "setup"
                if name in config.infra_checks
                else "other"
            )
        return found

    @app.get("/tasks/{task_id}/attempts/{number}/activity")
    def run_activity(task_id: int, number: int, _: Reader) -> dict[str, Any]:
        for attempt in store.attempts(task_id):
            if attempt["number"] == number:
                return {"calls": activity(engine.run_dir(attempt))}
        raise NotFound(f"{task_key(task_id)} has no run {number}")

    @app.post("/tasks/{task_id}/approve")
    def approve(task_id: int, body: Approve, who: Approver) -> dict[str, Any]:
        return view(store.approve(task_id, body.revision, who))

    @app.post("/tasks/{task_id}/retry")
    def retry(task_id: int, body: Retry, who: Approver) -> dict[str, Any]:
        return view(
            engine.retry(
                store.task(task_id), who, body.note, body.rewrite_tests, body.add_budget_usd
            )
        )

    @app.post("/tasks/{task_id}/recheck")
    def recheck(task_id: int, who: Worker) -> dict[str, Any]:
        return view(engine.recheck(store.task(task_id), who))

    @app.post("/tasks/{task_id}/pause")
    def pause(task_id: int, who: Worker) -> dict[str, Any]:
        return view(store.set_paused(task_id, True, who))

    @app.post("/tasks/{task_id}/resume")
    def resume(task_id: int, who: Worker) -> dict[str, Any]:
        return view(store.set_paused(task_id, False, who))

    @app.post("/tasks/{task_id}/request-review")
    def request_review(task_id: int, who: Worker) -> dict[str, Any]:
        try:
            return view(engine.request_review(store.task(task_id), who))
        except httpx.HTTPError as error:
            raise HTTPException(502, f"Gitea did not accept the request: {error}") from error

    @app.post("/tasks/{task_id}/cancel")
    def cancel(task_id: int, who: Worker) -> dict[str, Any]:
        return view(store.cancel(task_id, who))

    @app.get("/project")
    def project(_: Reader) -> dict[str, Any]:
        return store.project(config.project) | {"month": store.month(config.project)}

    @app.post("/project/pause")
    def pause_project(who: Worker) -> dict[str, Any]:
        log.info("%s paused the project", who)
        return store.set_project_paused(config.project, True)

    @app.post("/project/resume")
    def resume_project(who: Approver) -> dict[str, Any]:
        log.info("%s resumed the project", who)
        return store.set_project_paused(config.project, False)

    @app.post("/project/halt")
    def halt_project(who: Worker) -> dict[str, Any]:
        engine.halt(who)
        return store.project(config.project)

    @app.get("/metrics")
    def metrics(_: Reader) -> dict[str, Any]:
        return engine.monitor.measures()

    @app.get("/report")
    def task_report(_: Reader) -> dict[str, Any]:
        return report(store)

    @app.get("/models")
    def models(_: Reader) -> dict[str, Any]:
        return engine.router.table()

    @app.get("/alerts")
    def alerts(_: Reader, after: int | None = None) -> dict[str, Any]:
        """Alerts raised and cleared after an ID, in order, and those that are open now."""
        return {
            "last_id": store.last_alert_id(),
            "open": store.open_alerts(),
            "entries": [] if after is None else store.alerts_after(after, AUDIT_PAGE),
        }

    @app.get("/audit")
    def audit(
        _: Reader,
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

    # Project knowledge. It includes source code, so it needs more than read access.

    def known(who: Worker) -> Index:
        if config.knowledge is None:
            raise NotFound("project knowledge is off; add a knowledge section to the config")
        try:
            return engine.knowledge.for_person(config.operators[who].access)
        except (KnowledgeError, GitError, OSError) as error:
            raise HTTPException(502, f"the knowledge cannot be read: {error}") from error

    Known = Annotated[Index, Depends(known)]

    @app.get("/knowledge")
    def knowledge(index: Known) -> dict[str, Any]:
        """What is in it, and what was left out and why."""
        return {
            "commit": index.commit,
            "items": dict(Counter(item.kind for item in index.items.values())),
            "left_out": [{"item": one.item, "why": one.why} for one in index.left_out],
        }

    @app.get("/knowledge/search")
    def search_knowledge(
        index: Known,
        q: Annotated[str, Query(min_length=1, max_length=2000)],
        kind: ItemKind | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> dict[str, Any]:
        return {"commit": index.commit, "hits": [hit_view(h) for h in index.search(q, kind, limit)]}

    @app.get("/knowledge/items/{item_id:path}")
    def knowledge_item(item_id: str, index: Known) -> dict[str, Any]:
        item = index.items.get(item_id)
        if item is None:
            raise NotFound(f"no {item_id} in commit {index.commit[:10]}")
        return {
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "source": item.source,
            "text": item.text,
            "links": index.links.get(item.id, {}),
        }

    add_release_routes(app, engine.releases, need, staging_token)
    return app
