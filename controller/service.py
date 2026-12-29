"""What a service manager needs from a process: readiness, a heartbeat and exit codes."""

from __future__ import annotations

import ctypes
import fcntl
import os
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

import yaml
from pydantic import ValidationError

from controller.config import MissingSecret

# The engine may be busy with one slow Git command for up to five minutes.
STALL_SECONDS = 600
# EX_CONFIG. The units do not restart after it, because a restart cannot fix the config.
EXIT_CONFIG = 78
PR_SET_DUMPABLE = 4  # from <linux/prctl.h>


def keep_private() -> None:
    """Keep other programs of the same user from reading this process's memory and secrets.

    Programs that it starts are not covered.
    """
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


def notify(message: str) -> None:
    """Tell systemd something, if it started this process with ``Type=notify``."""
    address = os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as out:
        out.sendto(message.encode(), address)


def claim(data_dir: Path, name: str) -> IO[str]:
    """Hold the lock of one process, so that no second one uses its database. Close to release."""
    lock = (data_dir / f"{name}.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"the {name} process is running and uses {data_dir}") from None
    return lock


def take_slot(folder: Path) -> IO[str] | None:
    """Hold one of the machine's places for an agent, or None if all are taken. Close to release.

    The system frees it when this process ends, however it ends. Reading is enough to lock a
    file, so projects that run as different users can share files that none of them can change.
    """
    slots = sorted(path for path in folder.iterdir() if path.is_file())
    if not slots:
        raise FileNotFoundError(f"{folder} has no files, so it allows no agent")
    for path in slots:
        slot = path.open()
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
        else:
            return slot
    return None


@contextmanager
def configuring() -> Iterator[None]:
    """Turn a mistake in the config or the environment into one message and exit code 78."""
    try:
        yield
    except (MissingSecret, ValidationError, yaml.YAMLError, OSError) as error:
        print(f"ForgeZ is not set up correctly: {error}", file=sys.stderr)
        raise SystemExit(EXIT_CONFIG) from None
