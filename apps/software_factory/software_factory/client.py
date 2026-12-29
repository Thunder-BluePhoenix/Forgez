"""Calls to a ForgeZ controller. Nothing here needs a Frappe site."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import requests

# Seconds to connect, and to wait for an answer. The controller may have to ask Gitea first.
TIMEOUT = (5, 30)
MAX_PAGES = 1000


class ControllerError(Exception):
    """The controller refused or did not answer. ``status`` is None if nothing came back."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def check_url(url: str) -> str:
    """The address in the form this client uses, or ValueError."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("the address must start with https:// or http://")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("the address must not contain a name, a password or a query")
    return url


class Controller:
    def __init__(self, url: str, token: str) -> None:
        self.url = check_url(url)
        self._headers = {"Authorization": f"Bearer {token}"}

    def get(self, path: str, **params: Any) -> Any:
        return self._call("GET", path, params=params)

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._call("POST", path, json=body)

    def delete(self, path: str) -> None:
        self._call("DELETE", path)

    def audit_after(self, after: int) -> list[dict[str, Any]]:
        """Every entry after that one, oldest first."""
        entries: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            page = self.get("/audit", after=after)["entries"]
            if not page:
                break
            entries += page
            after = page[-1]["id"]
        return entries

    def _call(self, method: str, path: str, **options: Any) -> Any:
        try:
            # A redirect would send the token to an address nobody approved.
            answer = requests.request(
                method,
                self.url + path,
                headers=self._headers,
                timeout=TIMEOUT,
                allow_redirects=False,
                **options,
            )
        except requests.RequestException as error:
            raise ControllerError(f"no answer from {self.url} ({type(error).__name__})") from error
        if not 200 <= answer.status_code < 300:
            raise ControllerError(_reason(answer), answer.status_code)
        if not answer.content:
            return None
        try:
            return answer.json()
        except ValueError as error:
            raise ControllerError(f"{self.url} is not a ForgeZ controller") from error


def _reason(answer: requests.Response) -> str:
    try:
        detail = answer.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return f"unexpected answer {answer.status_code}"
    if isinstance(detail, list):  # a field was refused
        return "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in detail)
    return str(detail)
