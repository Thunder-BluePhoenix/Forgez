"""What the bridge remembers: each task's thread, and how far it has read the audit trail."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class Links:
    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS threads"
            " (task_id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL UNIQUE)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS place"
            " (one INTEGER PRIMARY KEY CHECK (one = 1), audit_id INTEGER NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS alert_place"
            " (one INTEGER PRIMARY KEY CHECK (one = 1), alert_id INTEGER NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS release_place"
            " (one INTEGER PRIMARY KEY CHECK (one = 1), event_id INTEGER NOT NULL)"
        )

    def close(self) -> None:
        self._db.close()

    def _one(self, sql: str, *args: int) -> int | None:
        row = self._db.execute(sql, args).fetchone()
        return row[0] if row else None

    def thread(self, task_id: int) -> int | None:
        return self._one("SELECT thread_id FROM threads WHERE task_id=?", task_id)

    def task(self, thread_id: int) -> int | None:
        return self._one("SELECT task_id FROM threads WHERE thread_id=?", thread_id)

    def link(self, task_id: int, thread_id: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO threads VALUES (?,?)", (task_id, thread_id))

    def unlink(self, task_id: int) -> None:
        self._db.execute("DELETE FROM threads WHERE task_id=?", (task_id,))

    @property
    def place(self) -> int | None:
        return self._one("SELECT audit_id FROM place")

    @place.setter
    def place(self, audit_id: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO place VALUES (1,?)", (audit_id,))

    @property
    def alert_place(self) -> int | None:
        return self._one("SELECT alert_id FROM alert_place")

    @alert_place.setter
    def alert_place(self, alert_id: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO alert_place VALUES (1,?)", (alert_id,))

    @property
    def release_place(self) -> int | None:
        return self._one("SELECT event_id FROM release_place")

    @release_place.setter
    def release_place(self, event_id: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO release_place VALUES (1,?)", (event_id,))
