"""The controller's HTTP API, called as the operator who gave the command."""

from __future__ import annotations

from typing import Any

import httpx


class Refused(Exception):
    """The request was understood and turned down. The text is for the person who asked."""


class Controller:
    def __init__(
        self, url: str, tokens: dict[str, str], transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """``tokens`` maps an operator's name to their token for the controller."""
        self._tokens = tokens
        self._reader = next(iter(tokens))
        # The controller is a private address, so never send its tokens through a proxy.
        self._http = httpx.AsyncClient(
            base_url=url, timeout=30, transport=transport, trust_env=False
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _call(self, who: str, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self._tokens[who]}", "X-Forgez-Client": "discord"}
        response = await self._http.request(method, path, headers=headers, **kwargs)
        if response.is_client_error or response.status_code == 502:
            raise Refused(self._detail(response))
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            return f"the controller answered {response.status_code}"
        if isinstance(detail, list):  # a validation error
            return "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in detail)
        return str(detail)

    async def get(self, path: str, **params: Any) -> Any:
        return await self._call(self._reader, "GET", path, params=params)

    async def post(self, who: str, path: str, body: dict[str, Any] | None = None) -> Any:
        return await self._call(who, "POST", path, json=body or {})
