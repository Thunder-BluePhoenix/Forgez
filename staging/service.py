"""Asks the controller for a release, deploys it, and reports until the report has arrived.

What is being deployed is on disk. After a crash the service therefore knows that a deployment was
cut off, and says so instead of starting it again by itself.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from controller.releases import release_key
from staging.deploy import Begin, Failed, Result

log = logging.getLogger("forgez.staging")

BEAT_SECONDS = 30
MAX_WAIT_SECONDS = 300

Job = dict[str, Any]
# Deploys a commit: its SHA, a name for this try, and what to call when a step begins.
Deploy = Callable[[str, str, Begin], Result]


class Service:
    def __init__(self, data_dir: Path, controller: httpx.Client, deploy: Deploy) -> None:
        self.controller = controller
        self.deploy = deploy
        self.stop = threading.Event()
        self._job = data_dir / "job.json"

    def _save(self, job: Job) -> None:
        partial = self._job.with_suffix(".partial")
        partial.write_text(json.dumps(job))
        partial.replace(self._job)

    def look(self) -> bool:
        """Finish what is open, or take the next release. True if there was something to do."""
        if self._job.exists():
            job = json.loads(self._job.read_text())
            if job["result"] is None:
                why = f"the staging service stopped during this step: {job['step']}."
                why += " Staging may be half changed. Look at it before you try again"
                job["result"] = Result(reason=why).report()
                self._save(job)
            self._report(job)
            return True
        answer = self._post("/staging/claim", {})
        release = answer.json()["release"]
        if release is None:
            return False
        self._work({**release, "step": "starting", "result": None})
        return True

    def _work(self, job: Job) -> None:
        self._save(job)
        name = f"{release_key(job['id'])}-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}"
        log.info("%s: deploying %s", name, job["sha"][:10])
        done, lost = threading.Event(), threading.Event()

        def tell() -> None:
            body = {"lease": job["lease"], "step": job["step"]}
            try:
                self._post(f"/staging/{job['id']}/step", body)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 409:
                    lost.set()
                log.warning("the controller refused an update: %s", error)
            except httpx.HTTPError as error:
                log.warning("the controller does not answer: %s", error)

        def beat() -> None:
            while not done.wait(BEAT_SECONDS):
                tell()

        def begin(step: str, can_stop: bool) -> None:
            if can_stop and self.stop.is_set():
                raise Failed(f"the staging service was stopped before this step: {step}")
            log.info("%s: %s", name, step)
            job["step"] = step
            self._save(job)
            tell()
            if can_stop and lost.is_set():
                raise Failed(f"the controller gave up on this deployment before this step: {step}")

        beater = threading.Thread(target=beat, daemon=True)
        beater.start()
        try:
            result = self.deploy(job["sha"], name, begin)
        finally:
            done.set()
            beater.join()
        log.info("%s: %s", name, result.reason)
        job["result"] = result.report()
        self._save(job)
        self._report(job)

    def _report(self, job: Job) -> None:
        try:
            self._post(f"/staging/{job['id']}/finish", {"lease": job["lease"], **job["result"]})
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in (404, 409):
                raise
            # The controller already closed this deployment, and a person decides what is next.
            log.warning("the report on %s came too late: %s", release_key(job["id"]), error)
        self._job.unlink()

    def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return self.controller.post(path, json=body).raise_for_status()

    def run(self, poll_seconds: int) -> None:
        wait = 0
        while not self.stop.wait(wait):
            try:
                self.look()
                wait = poll_seconds
            except httpx.HTTPError as error:
                wait = min(max(wait, poll_seconds) * 2, MAX_WAIT_SECONDS)
                log.warning("the controller does not answer, next try in %s s: %s", wait, error)
