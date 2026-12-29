"""SQLite persistence: tasks, attempts with leases, event inbox, outbox, audit.

Every state change goes through ``_move``. It checks the expected state and
revision, then writes the change, its audit row and its outbox message in one
transaction.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from controller.policy import overlap
from controller.states import TERMINAL, TRANSITIONS, Kind, State

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, base_branch TEXT NOT NULL,
  paused INTEGER NOT NULL DEFAULT 0,
  halted TEXT NOT NULL DEFAULT '',
  monthly_budget_usd REAL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL REFERENCES projects(id),
  title TEXT NOT NULL,
  requirement TEXT NOT NULL,
  acceptance TEXT NOT NULL,
  created_by TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'DRAFT',
  phase TEXT NOT NULL DEFAULT 'red',
  next_kind TEXT NOT NULL DEFAULT 'write_tests',
  revision INTEGER NOT NULL DEFAULT 1,
  paused INTEGER NOT NULL DEFAULT 0,
  branch TEXT NOT NULL DEFAULT '',
  -- spec_sha has the tests QA may not change; locked_sha also has the ones QA added.
  base_sha TEXT, spec_sha TEXT, locked_sha TEXT, head_sha TEXT, external_sha TEXT,
  qa_sha TEXT, qa_report TEXT,
  pr_number INTEGER, pr_url TEXT,
  repair_attempts INTEGER NOT NULL DEFAULT 0,
  review_rounds INTEGER NOT NULL DEFAULT 0,
  discussion_rounds INTEGER NOT NULL DEFAULT 0,
  run_failures INTEGER NOT NULL DEFAULT 0,
  last_review_id INTEGER NOT NULL DEFAULT 0,
  budget_usd REAL NOT NULL,
  cost_usd REAL NOT NULL DEFAULT 0,
  brief TEXT NOT NULL DEFAULT '',
  -- What people wrote stays for the whole task; feedback is for the next run only.
  guidance TEXT NOT NULL DEFAULT '',
  feedback TEXT NOT NULL DEFAULT '',
  rejection TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  not_before REAL NOT NULL DEFAULT 0,
  next_check_at REAL NOT NULL DEFAULT 0,
  ci_since REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  failure_mark TEXT NOT NULL DEFAULT '',
  same_failures INTEGER NOT NULL DEFAULT 0,
  merge_sha TEXT,
  -- Files and directories that this task changes, from the lead's plan and its own commits.
  files TEXT NOT NULL DEFAULT '[]',
  -- The caller's own name for the task. Asking twice with the same one makes one task.
  reference TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  number INTEGER NOT NULL,
  kind TEXT NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL,
  lease_token TEXT NOT NULL, lease_expires_at REAL NOT NULL,
  base_sha TEXT, head_sha TEXT,
  outcome TEXT, summary TEXT NOT NULL DEFAULT '', report TEXT,
  usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL NOT NULL DEFAULT 0,
  started_at REAL NOT NULL, finished_at REAL,
  -- The name under models in the config, and who is paid for the run.
  profile TEXT NOT NULL DEFAULT '', billing TEXT NOT NULL DEFAULT 'api',
  -- What CI, QA and the lead showed about this run's work. NULL: nothing yet.
  verdict TEXT CHECK (verdict IN ('good', 'bad')),
  -- The most it may spend. It counts against the month's budget until the run ends.
  reserved_usd REAL NOT NULL DEFAULT 0,
  UNIQUE (task_id, number)
);
-- One writer per task, enforced by the database and not only by the dispatcher.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_attempt ON attempts(task_id) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL, delivery_id TEXT NOT NULL, dedupe_key TEXT NOT NULL,
  type TEXT NOT NULL, payload TEXT NOT NULL, payload_digest TEXT NOT NULL,
  received_at REAL NOT NULL, processed_at REAL, result TEXT,
  UNIQUE (source, delivery_id)
);
-- Gitea gives a replayed delivery a new ID, so the subject must be unique too.
CREATE UNIQUE INDEX IF NOT EXISTS one_event_per_subject
  ON events(source, dedupe_key) WHERE result IS NOT 'duplicate';
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  scope_digest TEXT NOT NULL, approver TEXT NOT NULL,
  decision TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL, destination TEXT NOT NULL, payload TEXT NOT NULL,
  created_at REAL NOT NULL, sent_at REAL,
  retry_count INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  at REAL NOT NULL, actor TEXT NOT NULL,
  from_state TEXT NOT NULL, to_state TEXT NOT NULL,
  revision INTEGER NOT NULL, head_sha TEXT, reason TEXT NOT NULL, handoff TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL, key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('raised', 'cleared')), message TEXT NOT NULL
);
-- Only a keyed digest of each session token, so a copy of this file signs nobody in.
CREATE TABLE IF NOT EXISTS sessions (
  digest TEXT PRIMARY KEY, operator TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL REFERENCES projects(id),
  sha TEXT NOT NULL,
  since_sha TEXT,  -- the last approved release when this one was opened
  state TEXT NOT NULL, reason TEXT NOT NULL,
  pr_number INTEGER, pr_url TEXT, merged_by TEXT NOT NULL,
  tasks TEXT NOT NULL DEFAULT '[]', commits TEXT NOT NULL DEFAULT '[]',
  checks_since REAL NOT NULL,
  lease_token TEXT NOT NULL DEFAULT '', lease_expires_at REAL NOT NULL DEFAULT 0,
  step TEXT NOT NULL DEFAULT '',
  -- What the staging service reported.
  artifact_sha256 TEXT NOT NULL DEFAULT '', backup TEXT NOT NULL DEFAULT '',
  checks TEXT NOT NULL DEFAULT '[]', patches TEXT NOT NULL DEFAULT '[]', deployed_at REAL,
  decided_by TEXT NOT NULL DEFAULT '', decided_at REAL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE (project_id, sha)
);
CREATE TABLE IF NOT EXISTS release_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  release_id INTEGER NOT NULL REFERENCES releases(id),
  at REAL NOT NULL, actor TEXT NOT NULL,
  from_state TEXT NOT NULL, to_state TEXT NOT NULL, sha TEXT NOT NULL, reason TEXT NOT NULL
);
"""

# Columns that databases made by an earlier version do not have yet.
ADDED_COLUMNS = (
    ("projects", "paused", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "spec_sha", "TEXT"),
    ("tasks", "qa_sha", "TEXT"),
    ("tasks", "qa_report", "TEXT"),
    ("tasks", "discussion_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "brief", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "guidance", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "report", "TEXT"),
    ("audit", "handoff", "TEXT"),
    ("projects", "halted", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "failure_mark", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "same_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "merge_sha", "TEXT"),
    ("attempts", "profile", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "billing", "TEXT NOT NULL DEFAULT 'api'"),
    ("attempts", "verdict", "TEXT CHECK (verdict IN ('good', 'bad'))"),
    ("projects", "monthly_budget_usd", "REAL"),
    ("tasks", "files", "TEXT NOT NULL DEFAULT '[]'"),
    ("attempts", "reserved_usd", "REAL NOT NULL DEFAULT 0"),
    ("tasks", "reference", "TEXT NOT NULL DEFAULT ''"),
)

READY = (
    "state='QUEUED' AND paused=0 AND not_before<=?"
    " AND project_id IN (SELECT id FROM projects WHERE paused=0)"
)

# Tasks whose files no other task may change: those with commits that are not merged yet, and
# those that make their first commit now. None of them waits for another, so none waits forever.
HOLDS_FILES = (
    "state NOT IN ('MERGED','CANCELLED')"
    " AND (head_sha IS NOT NULL OR (state='RUNNING' AND next_kind<>'plan'))"
)

DRAFT_CREATED = "draft created"

# Outcomes of a run that cost time or money and gave nothing to use.
UNUSABLE = {"failed", "rejected", "over_budget"}

# Sums of prices are not exact.
CENT = 0.005

Task = dict[str, Any]
Attempt = dict[str, Any]
# Who asks whom for what: "sender", "recipient" and "request". The audit entry that
# carries it has the rest: the work order, the commit, the reason and the next state.
Handoff = dict[str, str]


class Choice(NamedTuple):
    """The model that does one run, and why it is not the usual one, if so."""

    role: str
    model: str
    profile: str = ""
    billing: str = "api"
    why: str = ""


class Conflict(Exception):
    """The task moved on, so the caller's view of it is out of date."""


class NotFound(Exception):
    pass


class LeaseLost(Exception):
    """The attempt no longer owns its task and must not publish anything."""


def task_key(task_id: int) -> str:
    return f"FZ-{task_id:03d}"


def _may_spend(task: Task) -> float:
    return task["budget_usd"] - task["cost_usd"]


def scope_digest(task: Task) -> str:
    scope = [task["project_id"], task["title"], task["requirement"], json.loads(task["acceptance"])]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


class Store:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        db = self._connect()
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            for table, name, kind in ADDED_COLUMNS:
                present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if name not in present:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                    if name == "spec_sha":
                        db.execute("UPDATE tasks SET spec_sha=locked_sha")
            db.execute("COMMIT")
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        db = self._connect()
        try:
            return [dict(row) for row in db.execute(sql, args)]
        finally:
            db.close()

    def _task(self, db: sqlite3.Connection, task_id: int) -> Task:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"no task {task_key(task_id)}")
        return dict(row)

    def _update(self, db: sqlite3.Connection, task_id: int, **values: Any) -> None:
        # Column names come from this package only, never from a request.
        columns = ", ".join(f"{name}=?" for name in values)
        db.execute(f"UPDATE tasks SET {columns} WHERE id=?", (*values.values(), task_id))

    def _move(
        self,
        db: sqlite3.Connection,
        task: Task,
        path: tuple[State, ...],
        actor: str,
        reason: str,
        handoff: Handoff | None = None,
        **updates: Any,
    ) -> Task:
        now = self.clock()
        state, revision = State(task["state"]), task["revision"]
        head_sha = updates.get("head_sha", task["head_sha"])
        for index, target in enumerate(path):
            if target not in TRANSITIONS[state]:
                raise Conflict(f"{task_key(task['id'])} cannot go from {state} to {target}")
            if target == State.REVIEW_PENDING and (not head_sha or task["qa_sha"] != head_sha):
                raise Conflict(f"{task_key(task['id'])}: QA has not checked the current commit")
            passed = handoff if index == len(path) - 1 else None
            revision += 1
            db.execute(
                "INSERT INTO audit (task_id, at, actor, from_state, to_state, revision, head_sha,"
                " reason, handoff) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    task["id"],
                    now,
                    actor,
                    state,
                    target,
                    revision,
                    head_sha,
                    reason,
                    json.dumps(passed) if passed else None,
                ),
            )
            message = {
                "task": task_key(task["id"]),
                "title": task["title"],
                "from": state,
                "to": target,
                "actor": actor,
                "reason": reason,
                "head_sha": head_sha,
                "pr_url": updates.get("pr_url", task["pr_url"]),
                "handoff": passed,
            }
            db.execute(
                "INSERT INTO outbox (type, destination, payload, created_at) VALUES (?,?,?,?)",
                ("task.transition", "notify", json.dumps(message), now),
            )
            state = target
        self._update(
            db,
            task["id"],
            **{
                "state": state,
                "revision": revision,
                "reason": reason,
                "updated_at": now,
                **updates,
            },
        )
        return self._task(db, task["id"])

    def _note(self, db: sqlite3.Connection, task: Task, actor: str, reason: str) -> None:
        """Audit something that did not change the state."""
        db.execute(
            "INSERT INTO audit (task_id, at, actor, from_state, to_state, revision, head_sha,"
            " reason) VALUES (?,?,?,?,?,?,?,?)",
            (
                task["id"],
                self.clock(),
                actor,
                task["state"],
                task["state"],
                task["revision"],
                task["head_sha"],
                reason,
            ),
        )

    def note(self, task_id: int, actor: str, reason: str) -> None:
        with self._tx() as db:
            self._note(db, self._task(db, task_id), actor, reason)

    # Projects

    def add_project(
        self, project_id: str, repo: str, base_branch: str, monthly_budget_usd: float | None
    ) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO projects (id, repo, base_branch, monthly_budget_usd) VALUES (?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET repo=excluded.repo,"
                " base_branch=excluded.base_branch,"
                " monthly_budget_usd=excluded.monthly_budget_usd",
                (project_id, repo, base_branch, monthly_budget_usd),
            )

    def project(self, project_id: str) -> dict[str, Any]:
        return self._all("SELECT * FROM projects WHERE id=?", project_id)[0]

    def set_project_paused(self, project_id: str, paused: bool) -> dict[str, Any]:
        with self._tx() as db:
            db.execute("UPDATE projects SET paused=? WHERE id=?", (int(paused), project_id))
            if not paused:
                db.execute("UPDATE projects SET halted='' WHERE id=?", (project_id,))
        return self.project(project_id)

    def halt(self, project_id: str, actor: str, reason: str) -> list[Task]:
        """Pause the project and revoke every lease. The tasks stop until a person retries them."""
        with self._tx() as db:
            db.execute("UPDATE projects SET paused=1, halted=? WHERE id=?", (reason, project_id))
            running = db.execute("SELECT * FROM tasks WHERE state='RUNNING'").fetchall()
            db.execute(
                "UPDATE attempts SET outcome='revoked', finished_at=? WHERE outcome IS NULL",
                (self.clock(),),
            )
            return [self._move(db, dict(task), (State.BLOCKED,), actor, reason) for task in running]

    # Tasks

    def create_task(
        self,
        project_id: str,
        title: str,
        requirement: str,
        acceptance: list[str],
        budget_usd: float,
        actor: str,
        reference: str = "",
    ) -> Task:
        now = self.clock()
        with self._tx() as db:
            made = db.execute(
                "SELECT * FROM tasks WHERE project_id=? AND reference=? AND reference<>''",
                (project_id, reference),
            ).fetchone()
            if made:
                key, same = task_key(made["id"]), (title, requirement, json.dumps(acceptance))
                if (made["title"], made["requirement"], made["acceptance"]) != same:
                    raise Conflict(f"{key} was made for {reference} with other text")
                return dict(made)
            cursor = db.execute(
                "INSERT INTO tasks (project_id, title, requirement, acceptance, created_by,"
                " next_kind, budget_usd, created_at, updated_at, reference)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    title,
                    requirement,
                    json.dumps(acceptance),
                    actor,
                    Kind.PLAN,
                    budget_usd,
                    now,
                    now,
                    reference,
                ),
            )
            task_id = cursor.lastrowid
            assert task_id is not None
            self._update(db, task_id, branch=f"forgez/fz-{task_id:03d}")
            task = self._task(db, task_id)
            self._note(db, task, actor, DRAFT_CREATED)
            return task

    def task(self, task_id: int) -> Task:
        with self._tx() as db:
            return self._task(db, task_id)

    def tasks(self) -> list[Task]:
        return self._all("SELECT * FROM tasks ORDER BY id")

    def stopped_in(self) -> dict[int, str]:
        """For each stopped task, the state it was in when it stopped."""
        rows = self._all(
            "SELECT task_id, from_state FROM audit WHERE id IN"
            " (SELECT max(id) FROM audit WHERE from_state<>to_state GROUP BY task_id)"
            " AND to_state IN ('BLOCKED','ESCALATED')"
        )
        return {row["task_id"]: row["from_state"] for row in rows}

    def attempts(self, task_id: int) -> list[Attempt]:
        return self._all("SELECT * FROM attempts WHERE task_id=? ORDER BY number", task_id)

    def attempts_since(self, at: float) -> list[Attempt]:
        return self._all("SELECT * FROM attempts WHERE started_at>=? ORDER BY id", at)

    def provider_failures(self) -> dict[str, Attempt]:
        """Each model profile's last run, if its provider failed then and has not worked since."""
        rows = self._all(
            "SELECT * FROM attempts WHERE id IN (SELECT max(id) FROM attempts WHERE outcome IN"
            " ('unavailable','success','rejected','over_budget') GROUP BY profile)"
            " AND outcome='unavailable'"
        )
        return {row["profile"]: row for row in rows}

    def audit(self, task_id: int) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM audit WHERE task_id=? ORDER BY id", task_id)

    def last_audit_id(self) -> int:
        return self._all("SELECT coalesce(max(id), 0) AS id FROM audit")[0]["id"]

    def audit_after(self, after: int, limit: int) -> list[dict[str, Any]]:
        """The audit trail of every task, oldest first, for a reader that keeps its place."""
        return self._all("SELECT * FROM audit WHERE id>? ORDER BY id LIMIT ?", after, limit)

    def _judge(self, db: sqlite3.Connection, task: Task, judged: dict[str, bool]) -> None:
        """Record what became known about the work in the task's current commit.

        It goes to each role's last run behind that commit. A person's commit ends the search,
        because what CI says after it is not the agent's result alone.
        """
        sha = task["head_sha"]
        left = dict(judged)
        for attempt in db.execute(
            "SELECT id, role, base_sha, head_sha FROM attempts"
            " WHERE task_id=? AND outcome='success' ORDER BY number DESC",
            (task["id"],),
        ).fetchall():
            if not left or (attempt["head_sha"] or attempt["base_sha"]) != sha:
                return
            good = left.pop(attempt["role"], None)
            if good is not None:
                db.execute(
                    "UPDATE attempts SET verdict=? WHERE id=?",
                    ("good" if good else "bad", attempt["id"]),
                )
            sha = attempt["base_sha"]

    def move(
        self,
        task: Task,
        *path: State,
        actor: str = "controller",
        reason: str,
        judged: dict[str, bool] | None = None,
        **updates: Any,
    ) -> Task:
        """Transition a task, provided nobody changed it since ``task`` was read."""
        with self._tx() as db:
            current = self._task(db, task["id"])
            if (current["state"], current["revision"]) != (task["state"], task["revision"]):
                raise Conflict(
                    f"{task_key(task['id'])} is {current['state']}"
                    f" at revision {current['revision']}"
                )
            self._judge(db, current, judged or {})
            return self._move(db, current, path, actor, reason, **updates)

    def approve(self, task_id: int, revision: int, approver: str) -> Task:
        with self._tx() as db:
            task = self._task(db, task_id)
            if task["revision"] != revision:
                raise Conflict(f"{task_key(task_id)} is at revision {task['revision']}")
            task = self._move(db, task, (State.APPROVED, State.QUEUED), approver, "scope approved")
            db.execute(
                "INSERT INTO approvals (task_id, scope_digest, approver, decision, created_at)"
                " VALUES (?,?,?,?,?)",
                (task_id, scope_digest(task), approver, "approved", self.clock()),
            )
            return task

    def approvals(self, task_id: int) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM approvals WHERE task_id=? ORDER BY id", task_id)

    def scope_is_approved(self, task: Task) -> bool:
        rows = self._all(
            "SELECT 1 FROM approvals WHERE task_id=? AND scope_digest=? AND decision='approved'",
            task["id"],
            scope_digest(task),
        )
        return bool(rows)

    def set_paused(self, task_id: int, paused: bool, actor: str) -> Task:
        with self._tx() as db:
            task = self._task(db, task_id)
            if task["state"] in TERMINAL:
                raise Conflict(f"{task_key(task_id)} is already {task['state']}")
            if bool(task["paused"]) != paused:
                self._update(db, task_id, paused=int(paused), updated_at=self.clock())
                self._note(db, task, actor, "paused" if paused else "resumed")
            return self._task(db, task_id)

    def cancel(self, task_id: int, actor: str) -> Task:
        with self._tx() as db:
            task = self._move(
                db, self._task(db, task_id), (State.CANCELLED,), actor, "cancelled by operator"
            )
            # Closing the attempt revokes its lease; the worker sees that and stops.
            db.execute(
                "UPDATE attempts SET outcome='cancelled', finished_at=?"
                " WHERE task_id=? AND outcome IS NULL",
                (self.clock(), task_id),
            )
            return task

    # Leases

    def acquire(
        self, max_live: int, lease_seconds: float, describe: Callable[[Task], Choice]
    ) -> tuple[Task, Attempt] | None:
        """Lease the oldest ready task and open an attempt for it."""
        now = self.clock()
        with self._tx() as db:
            live = db.execute("SELECT count(*) FROM attempts WHERE outcome IS NULL").fetchone()[0]
            if live >= max_live:
                return None
            waits_for = self._waits_for(db)
            task = next((t for t in self._queued(db) if t["id"] not in waits_for), None)
            if task is None:
                return None
            kind = Kind(task["next_kind"])
            choice = Choice(*describe(task))
            number = (
                db.execute(
                    "SELECT count(*) FROM attempts WHERE task_id=?", (task["id"],)
                ).fetchone()[0]
                + 1
            )
            task = self._move(
                db,
                task,
                (State.RUNNING,),
                "controller",
                f"attempt {number}: {kind} ({choice.model})" + (choice.why and f"; {choice.why}"),
            )
            cursor = db.execute(
                "INSERT INTO attempts (task_id, number, kind, role, model, lease_token,"
                " lease_expires_at, started_at, profile, billing, reserved_usd)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task["id"],
                    number,
                    kind,
                    choice.role,
                    choice.model,
                    secrets.token_hex(16),
                    now + lease_seconds,
                    now,
                    choice.profile,
                    choice.billing,
                    _may_spend(task),
                ),
            )
            attempt = db.execute(
                "SELECT * FROM attempts WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
            return task, dict(attempt)

    def _held(self, db: sqlite3.Connection, attempt: Attempt) -> None:
        row = db.execute(
            "SELECT 1 FROM attempts WHERE id=? AND lease_token=? AND outcome IS NULL",
            (attempt["id"], attempt["lease_token"]),
        ).fetchone()
        if row is None:
            raise LeaseLost(f"attempt {attempt['id']} no longer holds its lease")

    def heartbeat(self, attempt: Attempt, lease_seconds: float) -> None:
        with self._tx() as db:
            self._held(db, attempt)
            db.execute(
                "UPDATE attempts SET lease_expires_at=? WHERE id=?",
                (self.clock() + lease_seconds, attempt["id"]),
            )

    def record_start(self, attempt: Attempt, task_base: str, parent: str) -> None:
        with self._tx() as db:
            self._held(db, attempt)
            db.execute("UPDATE attempts SET base_sha=? WHERE id=?", (parent, attempt["id"]))
            self._update(db, attempt["task_id"], base_sha=task_base)

    def record_intent(self, attempt: Attempt, head_sha: str, report: str | None = None) -> None:
        """Remember the commit before pushing it, so a crash after the push is recoverable."""
        with self._tx() as db:
            self._held(db, attempt)
            db.execute(
                "UPDATE attempts SET head_sha=?, report=? WHERE id=?",
                (head_sha, report, attempt["id"]),
            )

    def record_usage(
        self, attempt: Attempt, usage: dict[str, Any], cost_usd: float, summary: str
    ) -> None:
        """Book spend. This holds even for a cancelled attempt: the money is gone."""
        with self._tx() as db:
            # Replace what was booked before, so that booking the same run twice is harmless.
            db.execute(
                "UPDATE tasks SET cost_usd = cost_usd + ?"
                " - (SELECT cost_usd FROM attempts WHERE id=?) WHERE id=?",
                (cost_usd, attempt["id"], attempt["task_id"]),
            )
            db.execute(
                "UPDATE attempts SET usage=?, cost_usd=?, summary=? WHERE id=?",
                (json.dumps(usage), cost_usd, summary, attempt["id"]),
            )

    def finish(
        self,
        attempt: Attempt,
        outcome: str,
        *path: State,
        reason: str,
        judged: dict[str, bool] | None = None,
        **updates: Any,
    ) -> Task:
        """Close the attempt and move its task, only while the lease is still held."""
        verdict = "bad" if outcome in UNUSABLE else None
        if attempt["role"] == "lead" and outcome == "success":
            verdict = "good"  # an answer in the right form; nothing judges it later
        with self._tx() as db:
            self._held(db, attempt)
            db.execute(
                "UPDATE attempts SET outcome=?, finished_at=?, verdict=? WHERE id=?",
                (outcome, self.clock(), verdict, attempt["id"]),
            )
            task = self._task(db, attempt["task_id"])
            self._judge(db, task, judged or {})
            return self._move(db, task, path, "controller", reason, **updates)

    def ready(self) -> list[Task]:
        """Tasks that could start now if a worker were free."""
        with self._tx() as db:
            waits_for = self._waits_for(db)
            return [task for task in self._queued(db) if task["id"] not in waits_for]

    # What a queued task waits for, apart from a worker

    def _queued(self, db: sqlite3.Connection) -> list[Task]:
        rows = db.execute(
            f"SELECT * FROM tasks WHERE {READY} ORDER BY updated_at, id", (self.clock(),)
        )
        return [dict(row) for row in rows]

    def waits_for(self) -> dict[int, str]:
        """Why each queued task that cannot start has to wait, in words."""
        with self._tx() as db:
            return self._waits_for(db)

    def _waits_for(self, db: sqlite3.Connection) -> dict[int, str]:
        found: dict[int, str] = {}
        for task in self._queued(db):
            # Planning changes nothing, and a task with commits already holds its files.
            if task["next_kind"] != Kind.PLAN and task["head_sha"] is None:
                taken = self._taken(db, task["id"], json.loads(task["files"]))
                if taken:
                    keys = ", ".join(sorted({key for _, key in taken}))
                    paths = ", ".join(sorted({path for path, _ in taken})[:3])
                    found[task["id"]] = f"{keys} to be merged, because it also changes {paths}"
                    continue
            month = self._month(db, task["project_id"])
            if month["budget_usd"] is None or _may_spend(task) <= 0:
                continue
            left = month["budget_usd"] - month["spent_usd"]
            if _may_spend(task) > left + CENT:
                found[task["id"]] = (
                    f"next month or a higher budget, because the project has ${max(0, left):.2f}"
                    f" left this month and this task may spend ${_may_spend(task):.2f}"
                )
            elif _may_spend(task) > left - month["reserved_usd"] + CENT:
                found[task["id"]] = (
                    "running agents to finish, because they may use the rest of this month's budget"
                )
        return found

    def _taken(
        self, db: sqlite3.Connection, task_id: int, files: list[str]
    ) -> list[tuple[str, str]]:
        """Which of the files another unmerged task changes, and that task's key."""
        holders = db.execute(f"SELECT * FROM tasks WHERE id<>? AND {HOLDS_FILES}", (task_id,))
        return [
            (path, task_key(holder["id"]))
            for holder in holders.fetchall()
            for path in files
            if any(overlap(path, held) for held in json.loads(holder["files"]))
        ]

    def claim_files(self, attempt: Attempt, files: list[str]) -> list[tuple[str, str]]:
        """Hold the files a commit changes. If another task has one, hold none and return those."""
        with self._tx() as db:
            self._held(db, attempt)
            taken = self._taken(db, attempt["task_id"], files)
            if not taken:
                held = json.loads(self._task(db, attempt["task_id"])["files"])
                held += [f for f in files if f not in held]
                self._update(db, attempt["task_id"], files=json.dumps(held))
            return taken

    def _month(self, db: sqlite3.Connection, project_id: str) -> dict[str, Any]:
        now = datetime.fromtimestamp(self.clock())
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        row = db.execute(
            "SELECT p.monthly_budget_usd AS budget_usd,"
            " coalesce(sum(CASE WHEN a.started_at>=? THEN a.cost_usd END), 0) AS spent_usd,"
            " coalesce(sum(CASE WHEN a.outcome IS NULL THEN a.reserved_usd END), 0) AS reserved_usd"
            " FROM projects p LEFT JOIN tasks t ON t.project_id=p.id"
            " LEFT JOIN attempts a ON a.task_id=t.id WHERE p.id=?",
            (start, project_id),
        ).fetchone()
        return dict(row)

    def month(self, project_id: str) -> dict[str, Any]:
        """The project's budget this month, by this machine's clock, and what is spent of it."""
        with self._tx() as db:
            return self._month(db, project_id)

    def over_budget(self) -> list[int]:
        """Queued tasks that this month's budget does not cover, even with no agent running."""
        with self._tx() as db:
            found = []
            for task in self._queued(db):
                month = self._month(db, task["project_id"])
                budget = month["budget_usd"]
                if budget is not None and 0 < _may_spend(task) > budget - month["spent_usd"] + CENT:
                    found.append(task["id"])
            return found

    def live_attempts(self) -> list[Attempt]:
        return self._all("SELECT * FROM attempts WHERE outcome IS NULL ORDER BY id")

    def expired_attempts(self) -> list[Attempt]:
        return self._all(
            "SELECT * FROM attempts WHERE outcome IS NULL AND lease_expires_at<=?", self.clock()
        )

    def expire_all_leases(self) -> None:
        """At startup every open attempt belongs to a process that is gone."""
        with self._tx() as db:
            db.execute("UPDATE attempts SET lease_expires_at=0 WHERE outcome IS NULL")

    # Reconciliation schedule

    def due_for_check(self) -> list[Task]:
        return self._all(
            "SELECT * FROM tasks WHERE pr_number IS NOT NULL AND next_check_at<=?"
            " AND state NOT IN ('RUNNING','MERGED','CANCELLED') ORDER BY id",
            self.clock(),
        )

    def schedule_check(self, task_id: int, at: float) -> None:
        with self._tx() as db:
            self._update(db, task_id, next_check_at=at)

    # Event inbox

    def add_event(
        self,
        source: str,
        delivery_id: str,
        dedupe_key: str,
        type_: str,
        payload: dict[str, Any],
        digest: str,
    ) -> bool:
        """Store an event once. Returns False for a repeat of the delivery or its subject."""
        now = self.clock()
        with self._tx() as db:
            if db.execute(
                "SELECT 1 FROM events WHERE source=? AND delivery_id=?", (source, delivery_id)
            ).fetchone():
                return False
            seen = db.execute(
                "SELECT 1 FROM events WHERE source=? AND dedupe_key=?"
                " AND result IS NOT 'duplicate'",
                (source, dedupe_key),
            ).fetchone()
            db.execute(
                "INSERT INTO events (source, delivery_id, dedupe_key, type, payload,"
                " payload_digest, received_at, processed_at, result) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    source,
                    delivery_id,
                    dedupe_key,
                    type_,
                    json.dumps(payload),
                    digest,
                    now,
                    now if seen else None,
                    "duplicate" if seen else None,
                ),
            )
            return seen is None

    def pending_events(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM events WHERE processed_at IS NULL ORDER BY id")

    def finish_event(self, event_id: int, result: str, wake_task: int | None = None) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE events SET processed_at=?, result=? WHERE id=?",
                (self.clock(), result, event_id),
            )
            if wake_task is not None:
                self._update(db, wake_task, next_check_at=0)

    # Outbox

    def due_messages(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM outbox WHERE sent_at IS NULL AND not_before<=? ORDER BY id LIMIT 50",
            self.clock(),
        )

    def mark_sent(self, message_id: int) -> None:
        with self._tx() as db:
            db.execute("UPDATE outbox SET sent_at=? WHERE id=?", (self.clock(), message_id))

    def mark_unsent(self, message_id: int) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE outbox SET retry_count=retry_count+1,"
                " not_before=? + min(3600, 5 << min(retry_count, 10)) WHERE id=?",
                (self.clock(), message_id),
            )

    def unsent(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM outbox WHERE sent_at IS NULL ORDER BY id")

    # Alerts

    def add_alert(self, key: str, kind: str, message: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO alerts (at, key, kind, message) VALUES (?,?,?,?)",
                (self.clock(), key, kind, message),
            )

    def open_alerts(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM alerts WHERE id IN (SELECT max(id) FROM alerts GROUP BY key)"
            " AND kind='raised' ORDER BY id"
        )

    def last_alert_id(self) -> int:
        return self._all("SELECT coalesce(max(id), 0) AS id FROM alerts")[0]["id"]

    def alerts_after(self, after: int, limit: int) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM alerts WHERE id>? ORDER BY id LIMIT ?", after, limit)

    # Dashboard sessions

    def add_session(self, digest: str, operator: str, expires_at: float) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (self.clock(),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest, operator, expires_at))

    def session(self, digest: str, operator: str) -> bool:
        return bool(
            self._all(
                "SELECT 1 FROM sessions WHERE digest=? AND operator=? AND expires_at>?",
                digest,
                operator,
                self.clock(),
            )
        )

    def end_session(self, digest: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM sessions WHERE digest=?", (digest,))

    def end_all_sessions(self) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM sessions")

    def version(self, project_id: str) -> str:
        """Changes whenever something that a reader of the project sees has changed."""
        row = self._all(
            "SELECT (SELECT max(id) FROM audit) AS audit, (SELECT max(id) FROM alerts) AS alert,"
            " (SELECT max(id) FROM release_events) AS release,"
            " (SELECT max(id) FROM attempts) AS attempt, (SELECT sum(cost_usd) FROM tasks) AS cost,"
            " paused, halted FROM projects WHERE id=?",
            project_id,
        )[0]
        return hashlib.sha256(json.dumps(list(row.values())).encode()).hexdigest()[:16]

    # Recovery from a backup

    def correct(self, task: Task, reason: str, **updates: Any) -> Task:
        """Record what Gitea shows for a stopped task, without changing its state."""
        with self._tx() as db:
            self._update(db, task["id"], reason=reason, updated_at=self.clock(), **updates)
            self._note(db, task, "controller", reason)
            return self._task(db, task["id"])

    def reserve_ids(self, highest: int) -> None:
        """Never give a new task an ID up to this one, because Gitea already has its branch."""
        with self._tx() as db:
            used = db.execute("SELECT seq FROM sqlite_sequence WHERE name='tasks'").fetchone()
            if used is None:
                db.execute("INSERT INTO sqlite_sequence VALUES ('tasks', ?)", (highest,))
            elif used["seq"] < highest:
                db.execute("UPDATE sqlite_sequence SET seq=? WHERE name='tasks'", (highest,))
