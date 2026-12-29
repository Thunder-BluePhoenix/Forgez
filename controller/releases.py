"""Releases: from a merge to a person's approval, by way of staging.

A release is one commit of the base branch that a listed reviewer merged. CI judges that
commit itself, not only the branch it came from. The staging service then deploys it and
reports back, and a person approves or rejects it. The controller only records all of this. It
cannot reach staging, and nothing here deploys to production.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from adapters.gitea import Verdict
from controller.store import Conflict, NotFound, Store

if TYPE_CHECKING:
    from controller.engine import Engine

Release = dict[str, Any]

# Long enough for a restart of the controller. The staging service reports far more often.
LEASE_SECONDS = 600
MAX_COMMITS = 200
TASK_KEY = re.compile(r"\bFZ-\d{3,}\b")
JSON_FIELDS = ("tasks", "commits", "checks", "patches")


class ReleaseState(StrEnum):
    CHECKING = "CHECKING"  # CI runs on the merged commit
    READY = "READY"  # the staging service may take it
    DEPLOYING = "DEPLOYING"
    APPROVAL_PENDING = "APPROVAL_PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"  # a newer merge took its place


R = ReleaseState
TRANSITIONS: dict[ReleaseState, set[ReleaseState]] = {
    R.CHECKING: {R.READY, R.FAILED, R.SUPERSEDED},
    R.READY: {R.DEPLOYING, R.SUPERSEDED},
    R.DEPLOYING: {R.APPROVAL_PENDING, R.FAILED},
    R.APPROVAL_PENDING: {R.APPROVED, R.REJECTED, R.SUPERSEDED},
    R.REJECTED: {R.CHECKING},
    R.FAILED: {R.CHECKING, R.SUPERSEDED},
    R.APPROVED: set(),
    R.SUPERSEDED: set(),
}


def release_key(release_id: int) -> str:
    return f"R-{release_id:03d}"


def view(release: Release) -> dict[str, Any]:
    """A release for a reader. The lease belongs to the staging service only."""
    shown = {k: v for k, v in release.items() if not k.startswith("lease_")}
    return (
        shown
        | {"key": release_key(release["id"])}
        | {name: json.loads(release[name]) for name in JSON_FIELDS}
    )


class ReleaseStore:
    """The releases in the controller's database. Every change of state is also an event."""

    def __init__(self, store: Store, project: str) -> None:
        self.store = store
        self.project = project

    def _get(self, db: sqlite3.Connection, release_id: int) -> Release:
        row = db.execute(
            "SELECT * FROM releases WHERE id=? AND project_id=?", (release_id, self.project)
        ).fetchone()
        if row is None:
            raise NotFound(f"no release {release_key(release_id)}")
        return dict(row)

    def _event(
        self, db: sqlite3.Connection, release: Release, target: str, actor: str, reason: str
    ) -> None:
        db.execute(
            "INSERT INTO release_events (release_id, at, actor, from_state, to_state, sha, reason)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                release["id"],
                self.store.clock(),
                actor,
                release["state"],
                target,
                release["sha"],
                reason,
            ),
        )

    def _move(
        self,
        db: sqlite3.Connection,
        release: Release,
        target: ReleaseState,
        actor: str,
        reason: str,
        **updates: Any,
    ) -> Release:
        if target not in TRANSITIONS[ReleaseState(release["state"])]:
            raise Conflict(
                f"{release_key(release['id'])} is {release['state']} and cannot become {target}"
            )
        self._event(db, release, target, actor, reason)
        values = {"state": target, "reason": reason, "updated_at": self.store.clock(), **updates}
        # Column names come from this module only, never from a request.
        columns = ", ".join(f"{name}=?" for name in values)
        db.execute(f"UPDATE releases SET {columns} WHERE id=?", (*values.values(), release["id"]))
        return self._get(db, release["id"])

    def _supersede(self, db: sqlite3.Connection, by: int, states: set[ReleaseState]) -> None:
        for row in db.execute(
            "SELECT * FROM releases WHERE project_id=? AND id<?", (self.project, by)
        ).fetchall():
            if row["state"] in states:
                self._move(
                    db, dict(row), R.SUPERSEDED, "controller", f"{release_key(by)} replaces it"
                )

    def all(self) -> list[Release]:
        return self.store._all(
            "SELECT * FROM releases WHERE project_id=? ORDER BY id DESC", self.project
        )

    def get(self, release_id: int) -> Release:
        with self.store._tx() as db:
            return self._get(db, release_id)

    def events(self, release_id: int) -> list[dict[str, Any]]:
        return self.store._all(
            "SELECT * FROM release_events WHERE release_id=? ORDER BY id", release_id
        )

    def last_event_id(self) -> int:
        return self.store._all("SELECT coalesce(max(id), 0) AS id FROM release_events")[0]["id"]

    def events_after(self, after: int, limit: int) -> list[dict[str, Any]]:
        return self.store._all(
            "SELECT * FROM release_events WHERE id>? ORDER BY id LIMIT ?", after, limit
        )

    def open(self, sha: str, merged_by: str, reason: str, **details: Any) -> None:
        """Start a release. Older ones that did not reach staging yet give way to it."""
        now = self.store.clock()
        values = {
            "project_id": self.project,
            "sha": sha,
            "merged_by": merged_by,
            "state": R.CHECKING,
            "reason": reason,
            "checks_since": now,
            "created_at": now,
            "updated_at": now,
            **details,
        }
        with self.store._tx() as db:
            marks = ", ".join("?" * len(values))
            cursor = db.execute(
                f"INSERT INTO releases ({', '.join(values)}) VALUES ({marks})",
                tuple(values.values()),
            )
            assert cursor.lastrowid is not None
            self._event(db, self._get(db, cursor.lastrowid), R.CHECKING, merged_by, reason)
            self._supersede(db, cursor.lastrowid, {R.CHECKING, R.READY, R.FAILED})

    def move(
        self, release: Release, target: ReleaseState, actor: str, reason: str, **updates: Any
    ) -> Release:
        """Change a release, provided it is still in the state in which it was read."""
        with self.store._tx() as db:
            current = self._get(db, release["id"])
            if current["state"] != release["state"]:
                raise Conflict(f"{release_key(release['id'])} is {current['state']} now")
            return self._move(db, current, target, actor, reason, **updates)

    # The staging service

    def claim(self) -> Release | None:
        """Give the newest release to the staging service, one at a time."""
        with self.store._tx() as db:
            if db.execute(
                "SELECT 1 FROM projects WHERE id=? AND paused<>0", (self.project,)
            ).fetchone():
                return None
            rows = db.execute(
                "SELECT * FROM releases WHERE project_id=? AND state IN ('READY', 'DEPLOYING')"
                " ORDER BY id DESC",
                (self.project,),
            ).fetchall()
            if not rows or any(row["state"] == R.DEPLOYING for row in rows):
                return None
            release = dict(rows[0])
            # Staging is about to change, so nobody can judge an older release there any more.
            self._supersede(db, release["id"], {R.READY, R.APPROVAL_PENDING, R.FAILED})
            return self._move(
                db,
                release,
                R.DEPLOYING,
                "staging",
                "deployment to staging started",
                lease_token=secrets.token_hex(16),
                lease_expires_at=self.store.clock() + LEASE_SECONDS,
                step="starting",
                deployed_at=None,
                backup="",
                checks="[]",
                patches="[]",
            )

    def _held(self, db: sqlite3.Connection, release_id: int, lease: str) -> Release:
        release = self._get(db, release_id)
        if release["state"] != R.DEPLOYING or not secrets.compare_digest(
            release["lease_token"].encode(), lease.encode()
        ):
            raise Conflict(f"this deployment of {release_key(release_id)} is over")
        return release

    def step(self, release_id: int, lease: str, step: str) -> None:
        """The staging service still works, and on what."""
        with self.store._tx() as db:
            self._held(db, release_id, lease)
            db.execute(
                "UPDATE releases SET step=?, lease_expires_at=? WHERE id=?",
                (step, self.store.clock() + LEASE_SECONDS, release_id),
            )

    def finish(self, release_id: int, lease: str, ok: bool, reason: str, **found: Any) -> Release:
        with self.store._tx() as db:
            release = self._held(db, release_id, lease)
            target = R.APPROVAL_PENDING if ok else R.FAILED
            if ok:
                found["deployed_at"] = self.store.clock()
            return self._move(db, release, target, "staging", reason, **found)


class Releases:
    """Follows the base branch, and what a person may decide about a release."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.config = engine.config
        self.settings = engine.config.release
        self.store = ReleaseStore(engine.store, engine.config.project)
        self.started = self.clock()
        self.staging_seen_at: float | None = None
        self._next = 0.0
        # A commit on the base branch that no listed reviewer merged, and since when.
        self._unexplained: tuple[str, float, str] | None = None

    def clock(self) -> float:
        return self.engine.store.clock()

    def watch(self) -> None:
        if self.settings is None:
            return
        self._expire()
        now = self.clock()
        if now < self._next:
            return
        self._next = now + self.config.limits.reconcile_seconds
        self._look()
        for release in self.store.all():
            if release["state"] == R.CHECKING:
                self.engine.alive()
                self._read_ci(release)

    def _expire(self) -> None:
        for release in self.store.all():
            if release["state"] == R.DEPLOYING and release["lease_expires_at"] <= self.clock():
                self.store.move(
                    release,
                    R.FAILED,
                    "controller",
                    f"the staging service went silent at this step: {release['step']}."
                    " Staging may be half changed. Look at it before you try again",
                )

    def _look(self) -> None:
        """Open a release when a person has merged something new."""
        head = self.engine.gitea.branch(self.config.base_branch)["commit"]["id"]
        known = self.store.all()
        if any(release["sha"] == head for release in known):
            self._unexplained = None
            return
        pull = self.engine.gitea.merged_pull(head)
        who = ((pull or {}).get("merged_by") or {}).get("login", "")
        if pull is None or who not in self.config.gitea.reviewers:
            why = f"it was merged by {who}, who is not a reviewer" if who else "no merge made it"
            if self._unexplained is None or self._unexplained[0] != head:
                self._unexplained = (head, self.clock(), why)
            return
        self._unexplained = None
        since = next((r["sha"] for r in known if r["state"] == R.APPROVED), None)
        workspace = self.engine.workspace
        workspace.fetch()
        commits = workspace.log(since, head, MAX_COMMITS)
        tasks = {key for _, text in commits for key in TASK_KEY.findall(text)}
        self.store.open(
            head,
            who,
            f"{who} merged #{pull['number']}",
            since_sha=since,
            pr_number=pull["number"],
            pr_url=pull["html_url"],
            tasks=json.dumps(sorted(tasks)),
            commits=json.dumps([{"sha": sha, "subject": text} for sha, text in commits]),
        )

    def _read_ci(self, release: Release) -> None:
        assert self.settings
        result = self.engine.gitea.checks(
            release["sha"], self.settings.checks, self.settings.infra_checks
        )
        if result.verdict is Verdict.SUCCESS:
            self.store.move(
                release, R.READY, "controller", f"on the merged commit, {result.detail}"
            )
        elif result.verdict is Verdict.FAILURE:
            why = f"the merged commit does not pass CI, {result.detail}"
            self.store.move(release, R.FAILED, "controller", why)
        elif result.verdict is Verdict.INCONCLUSIVE:
            why = f"CI gave no verdict on the merged commit: {result.detail}. Rerun it, then retry"
            self.store.move(release, R.FAILED, "controller", why)
        elif self.clock() - release["checks_since"] > self.config.limits.ci_timeout_minutes * 60:
            why = f"CI timed out on the merged commit: {result.detail}"
            self.store.move(release, R.FAILED, "controller", why)

    def problems(self) -> dict[str, str]:
        """What needs a person although no release says so."""
        if self.settings is None:
            return {}
        found, now = {}, self.clock()
        patience = self.config.alerts.failing_minutes * 60
        if now - (self.staging_seen_at or self.started) > patience:
            found["staging"] = "the staging service has stopped asking for work"
        # Before the first release, the branch may well hold commits that were pushed by hand.
        if self._unexplained and now - self._unexplained[1] > patience and self.store.all():
            sha, _, why = self._unexplained
            found["release"] = (
                f"{self.config.base_branch} is at {sha[:10]}, but {why}."
                " It does not go to staging. Check who can push to that branch"
            )
        return found

    # What a person decides

    def approve(self, release_id: int, sha: str, actor: str, note: str) -> Release:
        release = self.store.get(release_id)
        if release["sha"] != sha:
            raise Conflict(f"{release_key(release_id)} is commit {release['sha'][:10]}")
        return self.store.move(
            release,
            R.APPROVED,
            actor,
            note or "approved for release",
            decided_by=actor,
            decided_at=self.clock(),
        )

    def reject(self, release_id: int, actor: str, note: str) -> Release:
        return self.store.move(
            self.store.get(release_id),
            R.REJECTED,
            actor,
            note,
            decided_by=actor,
            decided_at=self.clock(),
        )

    def retry(self, release_id: int, actor: str) -> Release:
        """Read CI again and deploy again. Only the newest release can go to staging."""
        if self.store.all()[:1] != [self.store.get(release_id)]:
            raise Conflict(f"{release_key(release_id)} is not the newest release")
        return self.store.move(
            self.store.get(release_id),
            R.CHECKING,
            actor,
            "another try requested",
            checks_since=self.clock(),
            decided_by="",
            decided_at=None,
        )
