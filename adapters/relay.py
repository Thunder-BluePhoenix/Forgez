"""Runs inside the agent's sandbox, which has no network of its own.

``python relay.py SOCKETS COMMAND...`` runs the command. For each ``PORT.sock`` in the directory
it also listens on that port of the sandbox's localhost, and passes each connection on to the
socket. What is behind the socket is decided outside, in ``egress.py``.

It uses only the standard library, because the sandbox has no other package.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from pathlib import Path


def pump(source: socket.socket, target: socket.socket) -> None:
    """Copy until the source ends, then say so to the target."""
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        # One side is gone, so the other direction has nothing left to do either.
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def bridge(one: socket.socket, two: socket.socket) -> None:
    """Join two connections until both directions have ended."""
    with one, two:
        back = threading.Thread(target=pump, args=(two, one), daemon=True)
        back.start()
        pump(one, two)
        back.join()


def _accept(listener: socket.socket, path: str) -> None:
    while True:
        inside, _ = listener.accept()
        outside = socket.socket(socket.AF_UNIX)
        try:
            outside.connect(path)
        except OSError:
            inside.close()
            outside.close()
            continue
        threading.Thread(target=bridge, args=(inside, outside), daemon=True).start()


def main() -> int:
    for path in Path(sys.argv[1]).glob("*.sock"):
        listener = socket.create_server(("127.0.0.1", int(path.stem)))
        threading.Thread(target=_accept, args=(listener, str(path)), daemon=True).start()
    status = subprocess.call(sys.argv[2:])
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main())
