"""Save the databases while ForgeZ runs, and put them back.

An archive holds task text, CI output and Discord IDs, but no credentials. The
checksums in it find damage. They do not prove who made the archive, so restore
only one that you know.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from controller.config import Config
from controller.store import Store

# The bridge's file is copied first, so it is never ahead of the controller's.
DATABASES = ("discord.db", "forgez.db")
CONFIG_NAME = "project.yaml"
MANIFEST = "manifest.json"
NAME = re.compile(r"forgez-(\d{8}T\d{6}Z)\.tar\.gz")
STAMP = "%Y%m%dT%H%M%SZ"


class BadBackup(Exception):
    pass


def _archives(folder: Path) -> list[tuple[float, Path]]:
    found = []
    for path in folder.glob("forgez-*.tar.gz"):
        if match := NAME.fullmatch(path.name):
            made = datetime.strptime(match[1], STAMP).replace(tzinfo=UTC)
            found.append((made.timestamp(), path))
    return sorted(found)


def newest_backup(folder: Path) -> float | None:
    """When the last archive was made, or None."""
    found = _archives(folder)
    return found[-1][0] if found else None


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _check(path: Path) -> None:
    db = sqlite3.connect(path)
    try:
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise BadBackup(f"{path.name} is damaged: {error}") from error
    finally:
        db.close()
    if result != "ok":
        raise BadBackup(f"{path.name} is damaged: {result}")


def _copy(source: Path, target: Path) -> None:
    """A consistent copy, also while another process writes."""
    reader = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    writer = sqlite3.connect(target)
    try:
        reader.backup(writer)
        writer.execute("PRAGMA journal_mode=DELETE")  # so that the copy is one file
    finally:
        writer.close()
        reader.close()
    _check(target)


def create(config: Config, config_path: Path, now: float) -> Path:
    if config.backups is None:
        raise BadBackup("the config has no backups section")
    if not (config.data_dir / "forgez.db").exists():
        raise BadBackup(f"there is no database in {config.data_dir}")
    folder = config.backups.dir
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now, UTC).strftime(STAMP)
    # TemporaryDirectory is private to this user. The rename at the end makes the archive appear
    # only when it is complete.
    with tempfile.TemporaryDirectory(dir=folder, prefix=".partial-") as scratch:
        inside = Path(scratch, "files")
        inside.mkdir()
        for name in DATABASES:
            if (config.data_dir / name).exists():
                _copy(config.data_dir / name, inside / name)
        (inside / CONFIG_NAME).write_bytes(config_path.read_bytes())
        manifest = {
            "project": config.project,
            "created_at": now,
            "files": {path.name: _digest(path) for path in sorted(inside.iterdir())},
        }
        (inside / MANIFEST).write_text(json.dumps(manifest, indent=2))
        packed = Path(scratch, "archive")
        with tarfile.open(packed, "w:gz") as tar:
            for path in sorted(inside.iterdir()):
                tar.add(path, path.name)
        packed.chmod(0o600)
        with packed.open("rb") as file:
            os.fsync(file.fileno())
        target = folder / f"forgez-{stamp}.tar.gz"
        packed.replace(target)
    for _, old in _archives(folder)[: -config.backups.keep]:
        old.unlink()
    return target


def _unpack(archive: Path, into: Path) -> dict[str, object]:
    """Take only the files we know by name, and compare them with the manifest."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for name in (*DATABASES, CONFIG_NAME, MANIFEST):
                try:
                    member = tar.getmember(name)
                except KeyError:
                    continue
                source = tar.extractfile(member) if member.isfile() else None
                if source is None:
                    raise BadBackup(f"{name} in the archive is not a file")
                with (into / name).open("wb") as target:
                    while chunk := source.read(1 << 20):
                        target.write(chunk)
        manifest = json.loads((into / MANIFEST).read_text())
        expected = manifest["files"]
    except (tarfile.TarError, OSError, EOFError, ValueError, KeyError) as error:
        raise BadBackup(f"{archive} cannot be read: {error}") from error
    present = {path.name: _digest(path) for path in into.iterdir() if path.name != MANIFEST}
    if present != expected or "forgez.db" not in present:
        raise BadBackup(f"{archive} is damaged: its files do not match its manifest")
    return manifest


def restore(config: Config, config_path: Path, archive: Path, now: float) -> list[str]:
    """Put the databases back and hold all agent runs. Returns what a person should know."""
    notes = []
    data = config.data_dir
    with tempfile.TemporaryDirectory(dir=data, prefix=".restore-") as scratch:
        fresh = Path(scratch)
        manifest = _unpack(archive, fresh)
        if manifest["project"] != config.project:
            raise BadBackup(f"this backup is of project {manifest['project']}")
        names = [name for name in DATABASES if (fresh / name).exists()]
        for name in names:
            _check(fresh / name)
        aside = data / f"replaced-{datetime.fromtimestamp(now, UTC).strftime(STAMP)}"
        for name in names:
            for old in (data / name, data / f"{name}-wal", data / f"{name}-shm"):
                if old.exists():
                    aside.mkdir(mode=0o700, exist_ok=True)
                    old.replace(aside / old.name)
        for name in names:
            (fresh / name).replace(data / name)
        if aside.exists():
            notes.append(f"The databases that were here are in {aside}.")
        if (fresh / CONFIG_NAME).read_bytes() != config_path.read_bytes():
            saved = (fresh / CONFIG_NAME).replace(data / f"backup-{CONFIG_NAME}")
            notes.append(f"The backup's config differs from yours. It is in {saved}.")
    made = datetime.fromtimestamp(float(str(manifest["created_at"])), UTC)
    reason = f"restored from the backup of {made:%Y-%m-%d %H:%M} UTC"
    store = Store(data / "forgez.db")
    store.halt(config.project, "restore", reason)
    store.end_all_sessions()  # or one that was signed out after the backup would work again
    return [f"ForgeZ is {reason}. No agent runs until you resume the project.", *notes]
