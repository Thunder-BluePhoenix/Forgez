"""Where outbox messages go. Discord does not use this: its bridge reads the audit trail."""

from __future__ import annotations

import logging
from typing import Any, Protocol

log = logging.getLogger("forgez.notify")


class Notifier(Protocol):
    def send(self, message: dict[str, Any]) -> None:
        """Deliver one message or raise. Delivery is at least once."""


class LogNotifier:
    def send(self, message: dict[str, Any]) -> None:
        log.info("%(task)s %(from)s -> %(to)s: %(reason)s", message)
