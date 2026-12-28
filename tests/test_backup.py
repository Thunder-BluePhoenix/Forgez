"""Backup, restore, and matching a restored database with Gitea."""

import io
import sqlite3
import tarfile
from pathlib import Path

import pytest

from controller import backup
from controller.config import Backups
from controller.recovery import reconcile
from controller.store import Store
from discord_bridge.links import Links
from tests.conftest import FIX, GREEN, RED, Factory, git, to_green, to_review

NOW = 1_800_000_000.0


@pytest.fixture
def saved(factory: Factory, tmp_path: Path) -> Factory:
    """A factory whose config names a backup folder."""
    folder = Backups(dir=tmp_path / "backups", keep=2)
    factory.config = factory.config.model_copy(update={"backups": folder})
    factory.restart()
    (tmp_path / "project.yaml").write_text("project: pilot\n")
    return factory


def save(factory: Factory, tmp_path: Path, now: float = NOW) -> Path:
    return backup.create(factory.config, tmp_path / "project.yaml", now)


def restore(factory: Factory, tmp_path: Path, archive: Path) -> list[str]:
    notes = backup.restore(factory.config, tmp_path / "project.yaml", archive, NOW + 60)
    factory.restart()
    return notes


def test_backup_and_restore(saved: Factory, tmp_path: Path) -> None:
    links = Links(saved.config.data_dir / "discord.db")
    links.link(1, 77)
    to_green(saved)
    before = saved.task
    saved.store.add_session("signed out after the backup", "rahul", NOW + 9e9)
    archive = save(saved, tmp_path)
    assert archive.stat().st_mode & 0o777 == 0o600
    assert backup.newest_backup(archive.parent) == NOW

    saved.store.cancel(1, "rahul")
    links.link(2, 88)
    links.close()
    notes = restore(saved, tmp_path, archive)
    assert "No agent runs" in notes[0] and "replaced-" in notes[1] and len(notes) == 2
    assert saved.task == before
    assert not saved.store.session("signed out after the backup", "rahul")
    project = saved.store.project("pilot")
    assert project["paused"] and "2027-01-15 08:00 UTC" in project["halted"]
    links = Links(saved.config.data_dir / "discord.db")
    assert (links.thread(1), links.thread(2)) == (77, None)
    links.close()
    aside = next(saved.config.data_dir.glob("replaced-*"))
    assert Store(aside / "forgez.db").task(1)["state"] == "CANCELLED"


def test_backup_while_another_process_writes(saved: Factory, tmp_path: Path) -> None:
    db = sqlite3.connect(saved.config.data_dir / "forgez.db", isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    db.execute("INSERT INTO alerts (at, key, kind, message) VALUES (0, 'k', 'raised', 'm')")
    archive = save(saved, tmp_path)
    db.execute("COMMIT")
    db.close()
    restore(saved, tmp_path, archive)
    assert saved.store.last_alert_id() == 0


def test_only_the_newest_backups_are_kept(saved: Factory, tmp_path: Path) -> None:
    for day in range(4):
        newest = save(saved, tmp_path, NOW + day * 86400)
    (newest.parent / "notes.txt").touch()
    names = sorted(path.name for path in newest.parent.iterdir())
    assert names == ["forgez-20270117T080000Z.tar.gz", newest.name, "notes.txt"]


def test_a_bad_archive_changes_nothing(saved: Factory, tmp_path: Path) -> None:
    saved.submit(RED)
    archive = save(saved, tmp_path)
    data = archive.read_bytes()
    unpacked = tmp_path / "unpacked"
    with tarfile.open(archive) as tar:
        tar.extractall(unpacked, filter="data")

    def packed(path: Path) -> bytes:
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for file in path.iterdir():
                tar.add(file, file.name)
        return out.getvalue()

    with (unpacked / "forgez.db").open("r+b") as file:
        file.seek(5000)
        file.write(b"garbage")
    changed = packed(unpacked)
    (unpacked / "forgez.db").unlink()
    (unpacked / "forgez.db").symlink_to("/etc/passwd")
    for content in (data[: len(data) // 2], b"", b"not an archive", changed, packed(unpacked)):
        archive.write_bytes(content)
        with pytest.raises(backup.BadBackup):
            restore(saved, tmp_path, archive)
    assert saved.task["state"] == "QUEUED"
    assert not list(saved.config.data_dir.glob("replaced-*"))


def test_reconcile_a_task_that_went_on_after_the_backup(saved: Factory, tmp_path: Path) -> None:
    saved.submit(RED, GREEN)
    archive = save(saved, tmp_path)
    saved.tick()
    red = saved.task["head_sha"]
    saved.setup_ok()
    saved.ci("failure")
    green = saved.task["head_sha"]
    restore(saved, tmp_path, archive)
    assert saved.task["head_sha"] is None

    lines = reconcile(saved.engine)
    assert len(lines) == 1 and "recheck or retry" in lines[0]
    task = saved.task
    assert (task["state"], task["external_sha"], task["pr_number"]) == ("BLOCKED", green, 1)
    assert (task["phase"], task["locked_sha"]) == ("green", red)
    assert "still stopped" in reconcile(saved.engine)[0]  # safe to repeat

    runs = len(saved.runner.specs)
    saved.engine.recheck(saved.task, "rahul")
    saved.setup_ok()
    assert saved.ci("success")["state"] == "QUEUED"  # for QA, once the project is resumed
    saved.store.set_project_paused("pilot", False)
    saved.tick()
    assert saved.task["qa_sha"] == green
    assert saved.ci("success")["state"] == "REVIEW_PENDING"
    assert len(saved.runner.specs) == runs


def test_retry_after_a_restore_continues_with_the_code(saved: Factory, tmp_path: Path) -> None:
    saved.submit(RED, GREEN, FIX)
    archive = save(saved, tmp_path)
    saved.tick()
    saved.setup_ok()
    saved.ci("failure")
    restore(saved, tmp_path, archive)
    reconcile(saved.engine)
    saved.engine.retry(saved.task, "rahul", "", False, 0)
    assert saved.tick()["state"] == "QUEUED"  # still held after the restore
    saved.store.set_project_paused("pilot", False)
    assert saved.tick()["state"] == "CI_PENDING"
    assert saved.store.attempts(1)[-1]["kind"] == "implement"


def test_reconcile_a_task_merged_after_the_backup(saved: Factory, tmp_path: Path) -> None:
    saved.submit(RED, GREEN)
    archive = save(saved, tmp_path)
    saved.tick()
    saved.setup_ok()
    saved.ci("failure")
    head = saved.task["head_sha"]
    pull = saved.gitea.pulls[0]
    pull |= {"merged": True, "state": "closed", "merged_by": {"login": "rahul"}}
    pull["head"]["sha"] = head
    git(saved.remote, "update-ref", "-d", f"refs/heads/{saved.task['branch']}")
    restore(saved, tmp_path, archive)
    assert reconcile(saved.engine) == ["FZ-001: already merged by rahul; now MERGED"]
    assert (saved.task["state"], saved.task["pr_number"]) == ("MERGED", 1)


def test_a_number_that_gitea_knows_is_not_used_again(saved: Factory, tmp_path: Path) -> None:
    archive = save(saved, tmp_path)
    saved.submit(RED)
    saved.tick()
    restore(saved, tmp_path, archive)
    assert "not in this database" in reconcile(saved.engine)[0]
    assert saved.store.create_task("pilot", "t", "r", ["a"], 1.0, "rahul")["id"] == 2


def test_gitea_restored_to_before_the_task(saved: Factory) -> None:
    to_review(saved)
    git(saved.remote, "update-ref", "-d", f"refs/heads/{saved.task['branch']}")
    saved.gitea.pulls.clear()
    saved.restart()
    assert "retry to start over" in reconcile(saved.engine)[0]
    saved.runner.steps = [RED]
    saved.engine.retry(saved.task, "rahul", "", False, 0)
    task = saved.tick()
    assert (task["state"], task["phase"], task["pr_number"]) == ("RED_PENDING", "red", 1)


def test_reconcile_leaves_matching_tasks_alone(saved: Factory) -> None:
    to_review(saved)
    saved.store.create_task("pilot", "t", "r", ["a"], 1.0, "rahul")
    before = saved.task
    saved.restart()
    assert reconcile(saved.engine) == ["FZ-001: REVIEW_PENDING, matches", "FZ-002: draft, matches"]
    assert saved.task == before


def test_reconcile_a_run_that_was_open_in_the_backup(saved: Factory, tmp_path: Path) -> None:
    saved.submit(RED)
    saved.store.acquire(1, 60, lambda kind: ("test_writer", "m"))
    archive = save(saved, tmp_path)
    notes = restore(saved, tmp_path, archive)
    assert notes and saved.task["state"] == "BLOCKED"
    assert saved.store.attempts(1)[0]["outcome"] == "revoked"
