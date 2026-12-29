"""The only way from an agent's sandbox to the network: a short list of hosts.

The sandbox has no network device. It gets a directory of Unix sockets, and ``relay.py`` in it turns
each into a port on the sandbox's localhost. One of them is an HTTP proxy that connects only to the
hosts in the list. The others lead to one fixed address each, for a model on this machine.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

from adapters.relay import bridge

log = logging.getLogger("forgez.egress")

Address = tuple[str, int]

PROXY_PORT = 3128
MAX_CONNECTIONS = 64
MAX_HEAD_BYTES = 8192
CONNECT_SECONDS = 20
REQUEST = re.compile(rb"CONNECT (\[[0-9A-Fa-f:.]+\]|[^\s:\[\]]+):(\d{1,5}) HTTP/1\.[01]\r\n")
LOCAL = {"localhost", "127.0.0.1", "::1"}

# Where OMP reaches each provider that it knows by itself.
PROVIDER_HOSTS = {
    "anthropic": ("api.anthropic.com",),
    "openai": ("api.openai.com",),
    "openai-codex": ("chatgpt.com",),
    "openrouter": ("openrouter.ai",),
}


class EgressError(Exception):
    """The sandbox's network cannot be set up. The text is for a person."""


def parse_host(entry: str) -> Address:
    """``example.com`` or ``example.com:8443``."""
    host, _, port = entry.partition(":")
    return host.lower(), int(port or 443)


def custom_provider(
    text: str, provider: str, sandboxed: bool = True
) -> tuple[str, set[Address], dict[int, Address]] | None:
    """What a models.yml says about a provider, or None if it is not in there.

    Returns the text for the sandbox, the hosts to allow, and the ports that lead to one address. An
    ``http`` address becomes such a port, because the sandbox's localhost is not this machine's.
    """
    data = yaml.safe_load(text) or {}
    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict) or provider not in providers:
        return None
    hosts: set[Address] = set()
    ports: dict[int, Address] = {}

    def place(url: str) -> str:
        if not sandboxed:
            return url
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise EgressError(f"models.yml: {url!r} is not a web address")
        if parts.scheme == "https" and parts.hostname not in LOCAL:
            hosts.add((parts.hostname, parts.port or 443))
            return url
        target = (parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        port = target[1] if target[1] > 1023 else target[1] + 20000
        while ports.get(port, target) != target or port == PROXY_PORT:
            port += 1
        ports[port] = target
        host = parts.hostname if parts.hostname in LOCAL - {"::1"} else "127.0.0.1"
        return parts._replace(netloc=f"{host}:{port}").geturl()

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                key: place(value) if key == "baseUrl" and isinstance(value, str) else walk(value)
                for key, value in node.items()
            }
        return [walk(item) for item in node] if isinstance(node, list) else node

    # The others stay out of the sandbox, with whatever keys they have.
    kept = data | {"providers": {provider: walk(providers[provider])}}
    return yaml.safe_dump(kept, sort_keys=False), hosts, ports


class Egress:
    """Serves the sockets of one run. Everything ends with the ``with`` block."""

    def __init__(self, hosts: Iterable[Address], ports: dict[int, Address] | None = None) -> None:
        self.hosts = set(hosts)
        self.ports = ports or {}
        self.refused: set[str] = set()
        self._upstream = _upstream()
        self._places = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._lock = threading.Lock()
        self._open: set[socket.socket] = set()
        self._listeners: list[socket.socket] = []
        self._ended = False

    def __enter__(self) -> Egress:
        # Not in the run's directory: the path of a Unix socket has at most 107 characters.
        self.folder = Path(tempfile.mkdtemp(prefix="forgez-net-"))
        self._listen(PROXY_PORT, self._proxy)
        for port, target in self.ports.items():
            self._listen(port, partial(self._join, target=target))
        return self

    def __exit__(self, *_: object) -> None:
        with self._lock:
            self._ended = True
            left = [*self._listeners, *self._open]
        for one in left:
            try:
                one.shutdown(socket.SHUT_RDWR)  # wakes the thread that waits on it
            except OSError:
                pass
        for listener in self._listeners:
            listener.close()
        shutil.rmtree(self.folder, ignore_errors=True)

    def _listen(self, port: int, serve: Callable[[socket.socket], None]) -> None:
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(self.folder / f"{port}.sock"))
        listener.listen(MAX_CONNECTIONS)
        self._listeners.append(listener)
        threading.Thread(target=self._accept, args=(listener, serve), daemon=True).start()

    def _accept(self, listener: socket.socket, serve: Callable[[socket.socket], None]) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            if not self._places.acquire(blocking=False):
                client.close()  # an agent must not use up the controller's files and threads
                continue
            threading.Thread(target=self._serve, args=(client, serve), daemon=True).start()

    def _serve(self, client: socket.socket, serve: Callable[[socket.socket], None]) -> None:
        try:
            if self._keep(client):
                serve(client)
        except OSError as error:
            log.debug("a connection from the sandbox ended: %s", error)
        finally:
            with self._lock:
                self._open.discard(client)
            client.close()
            self._places.release()

    def _keep(self, one: socket.socket) -> bool:
        with self._lock:
            if not self._ended:
                self._open.add(one)
            return not self._ended

    def _proxy(self, client: socket.socket) -> None:
        client.settimeout(CONNECT_SECONDS)
        head = b""
        while b"\r\n\r\n" not in head:
            data = client.recv(4096)
            head += data
            if not data or len(head) > MAX_HEAD_BYTES:
                return
        client.settimeout(None)
        request = REQUEST.match(head)
        if not request:
            client.sendall(b"HTTP/1.1 405 Only CONNECT\r\nContent-Length: 0\r\n\r\n")
            return
        target = request[1].decode("ascii", "replace").lower(), int(request[2])
        if target not in self.hosts:
            name = f"{target[0]}:{target[1]}"
            if len(self.refused) < 20 and name not in self.refused:
                self.refused.add(name)
                log.info("the sandbox may not reach %s", name)
            client.sendall(b"HTTP/1.1 403 Host not allowed\r\nContent-Length: 0\r\n\r\n")
            return
        self._join(client, target, head.partition(b"\r\n\r\n")[2], tell=True)

    def _join(
        self, client: socket.socket, target: Address, early: bytes = b"", tell: bool = False
    ) -> None:
        try:
            server = self._connect(target, direct=not tell)
        except OSError as error:
            log.warning("%s:%s does not answer: %s", *target, error)
            if tell:
                client.sendall(b"HTTP/1.1 502 No answer\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            if self._keep(server):
                if tell:
                    client.sendall(b"HTTP/1.1 200 Connected\r\n\r\n")
                if early:
                    server.sendall(early)
                bridge(client, server)
        finally:
            with self._lock:
                self._open.discard(server)
            server.close()

    def _connect(self, target: Address, direct: bool) -> socket.socket:
        if direct or self._upstream is None or _bypassed(target[0]):
            server = socket.create_connection(target, CONNECT_SECONDS)
        else:
            server = self._through(*self._upstream, target)
        server.settimeout(None)
        return server

    @staticmethod
    def _through(proxy: Address, login: str, target: Address) -> socket.socket:
        """This machine reaches the network through a proxy of its own."""
        server = socket.create_connection(proxy, CONNECT_SECONDS)
        try:
            place = f"{target[0]}:{target[1]}"
            server.sendall(f"CONNECT {place} HTTP/1.1\r\nHost: {place}\r\n{login}\r\n".encode())
            head = b""
            # One byte at a time, so that nothing after the answer is lost. It is short.
            while not head.endswith(b"\r\n\r\n"):
                data = server.recv(1)
                head += data
                if not data or len(head) > MAX_HEAD_BYTES:
                    raise OSError("the proxy gave no answer")
            if head.split(b" ", 2)[1:2] != [b"200"]:
                raise OSError(f"the proxy said {head.splitlines()[0].decode(errors='replace')}")
        except BaseException:
            server.close()
            raise
        return server


def _setting(name: str) -> str:
    return os.environ.get(name) or os.environ.get(name.lower()) or ""


def _upstream() -> tuple[Address, str] | None:
    """The machine's own proxy, and the header line that signs in to it."""
    url = _setting("HTTPS_PROXY")
    if not url:
        return None
    parts = urlsplit(url if "://" in url else f"http://{url}")
    if parts.scheme != "http" or not parts.hostname:
        raise EgressError("HTTPS_PROXY must be an http:// address")
    login = ""
    if parts.username:
        pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
        login = f"Proxy-Authorization: Basic {base64.b64encode(pair.encode()).decode()}\r\n"
    return (parts.hostname, parts.port or 80), login


def _bypassed(host: str) -> bool:
    names = [name.strip().lower().lstrip("*.") for name in _setting("NO_PROXY").split(",")]
    return _setting("NO_PROXY").strip() == "*" or any(
        name and (host == name or host.endswith(f".{name}")) for name in names
    )
