"""Typed-ish HTTP client for core-api. The portal never touches the database: everything goes through /api/."""

from __future__ import annotations

import os
from typing import Any

import httpx

CORE_API_URL = os.getenv("CORE_API_URL", "http://core-api:8000")
_transport: httpx.BaseTransport | None = None  # tests inject httpx.MockTransport here


class CoreError(Exception):
    """core-api returned the standard error envelope (or was unreachable)."""

    def __init__(self, status: int, body: dict):
        super().__init__(body.get("message_en", "core-api error"))
        self.status, self.body = status, body

    def message(self, lang: str) -> str:
        return self.body.get("message_sw" if lang == "sw" else "message_en") or self.body.get("message_en", "Error")

    @property
    def code(self) -> str:
        return self.body.get("error_code", "ERROR")


def _client() -> httpx.Client:
    return httpx.Client(base_url=CORE_API_URL, timeout=60, transport=_transport)


def call(method: str, path: str, *, token: str | None = None, json: Any = None, data: dict | None = None,
         files: list | None = None, params: dict | None = None) -> Any:
    headers = {"Authorization": f"Token {token}"} if token else {}
    try:
        with _client() as c:
            r = c.request(method, path, headers=headers, json=json, data=data, files=files, params=params)
    except httpx.HTTPError as exc:
        raise CoreError(503, {"error_code": "CORE_UNAVAILABLE", "message_en": "The case system is temporarily unavailable.",
                              "message_sw": "Mfumo wa kesi haupatikani kwa sasa."}) from exc
    if r.status_code >= 400:
        try:
            body = r.json()
        except ValueError:
            body = {"error_code": "ERROR", "message_en": f"Unexpected error ({r.status_code})."}
        raise CoreError(r.status_code, body)
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else r


def get(path, **kw): return call("GET", path, **kw)
def post(path, **kw): return call("POST", path, **kw)
