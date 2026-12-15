"""Client for EnergyKey Webtools 3 portals (e.g. Albertslund Forsyning district heating).

Login is customer number + meter number. The portal's own JavaScript calls
/wts/* endpoints with a Session-Id header; this mirrors those calls.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

DEFAULT_EK_URL = "https://albertslundforsyning.wt.energykey.dk"
TIMEOUT = aiohttp.ClientTimeout(total=60)


class EnergyKeyAuthError(Exception):
    """Login refused."""


class EnergyKeyConnectionError(Exception):
    """Portal unreachable or answered unexpectedly."""


def _flatten(prefix: str, value: Any, out: list[tuple[str, str]]) -> None:
    """Encode like jQuery.param: series[0][seriesId]=..."""
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(f"{prefix}[{k}]", v, out)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _flatten(f"{prefix}[{i}]", v, out)
    elif value is None:
        out.append((prefix, ""))
    elif isinstance(value, bool):
        out.append((prefix, "true" if value else "false"))
    else:
        out.append((prefix, str(value)))


def encode_form(data: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for k, v in data.items():
        _flatten(k, v, out)
    return out


def parse_time(value: Any) -> datetime | None:
    """Datapoint times come as epoch ms or ISO text."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000).astimezone()
    text = str(value)
    if text.startswith("/Date("):
        ms = int(text[6:].split(")")[0].split("+")[0].split("-")[0])
        return datetime.fromtimestamp(ms / 1000).astimezone()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


class EnergyKeyClient:
    """Talks to one Webtools 3 site."""

    def __init__(
        self, session: aiohttp.ClientSession, base_url: str, username: str, password: str
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._session_id: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {
            "Language-Id": "da-DK",
            "Customer-Database-Number": "0",
            "Context-Id": "Site",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": f"{self._base}/overblik/",
        }
        if self._session_id:
            headers["Session-Id"] = self._session_id
        return headers

    async def login(self) -> None:
        data = {"username": self._username, "password": self._password, "rememberLogin": "false"}
        try:
            async with self._session.post(
                f"{self._base}/wts/login", data=data, headers=self._headers(), timeout=TIMEOUT
            ) as resp:
                text = await resp.text()
                body = _json(text)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EnergyKeyConnectionError(str(err)) from err
        if isinstance(body, dict) and body.get("sessionId"):
            self._session_id = str(body["sessionId"])
            return
        code = body.get("errorCode") if isinstance(body, dict) else None
        if code == 902:
            raise EnergyKeyAuthError("wrong customer number or meter number")
        raise EnergyKeyConnectionError(f"login answered {resp.status} (error {code})")

    async def _call(self, method: str, path: str, data: Any = None, retry: bool = True) -> Any:
        if not self._session_id:
            await self.login()
        try:
            async with self._session.request(
                method,
                f"{self._base}{path}",
                data=encode_form(data) if data is not None else None,
                headers=self._headers(),
                timeout=TIMEOUT,
            ) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EnergyKeyConnectionError(str(err)) from err
        if status in (401, 403):
            if retry:
                self._session_id = None
                return await self._call(method, path, data, retry=False)
            raise EnergyKeyAuthError("session refused")
        body = _json(text)
        if status >= 400:
            code = body.get("errorCode") if isinstance(body, dict) else None
            raise EnergyKeyConnectionError(f"{path} answered {status} (error {code})")
        return body

    async def item_groups(self) -> list[dict]:
        return await self._call("GET", "/wts/itemGroups") or []

    async def item(self, item_id: Any, category: Any) -> dict:
        return await self._call("GET", f"/wts/item/?id={item_id}&itemCategory={category}") or {}

    async def series_data(
        self, item_id: Any, category: Any, start: datetime, end: datetime, series: list[dict]
    ) -> list[dict]:
        data = {
            "itemId": item_id,
            "itemCategory": category,
            "start": int(start.timestamp() * 1000),
            "end": int(end.timestamp() * 1000),
            "series": series,
        }
        return await self._call("POST", "/wts/seriesData", data) or []


def _json(text: str) -> Any:
    import json

    try:
        return json.loads(text)
    except ValueError:
        return None
