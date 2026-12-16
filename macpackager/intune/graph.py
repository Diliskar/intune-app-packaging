"""Minimal Microsoft Graph client with throttling/retry handling."""
from __future__ import annotations

import time
from typing import Callable, Dict, Optional

import requests

from ..util import PackagingError, log

GRAPH = "https://graph.microsoft.com/beta"


class GraphError(PackagingError):
    def __init__(self, resp: requests.Response):
        try:
            err = resp.json().get("error", {})
            msg = f"{err.get('code')}: {err.get('message')}"
        except ValueError:
            msg = resp.text[:500]
        super().__init__(f"Graph {resp.request.method} {resp.url} -> {resp.status_code} {msg}")
        self.status = resp.status_code


class GraphClient:
    def __init__(self, token_provider: Callable[[], str], base: str = GRAPH):
        self.token_provider = token_provider
        self.base = base
        self.session = requests.Session()

    def request(self, method: str, path: str, json: Optional[dict] = None, retries: int = 5,
                headers: Optional[Dict[str, str]] = None) -> Optional[dict]:
        url = path if path.startswith("https://") else f"{self.base}{path}"
        for attempt in range(retries):
            resp = self.session.request(
                method, url, json=json, timeout=120,
                headers={"Authorization": f"Bearer {self.token_provider()}", **(headers or {})},
            )
            if resp.status_code in (429, 502, 503, 504) and attempt < retries - 1:
                wait = int(resp.headers.get("Retry-After", 2 ** (attempt + 1)))
                log.info("Graph %s, retrying in %ss", resp.status_code, wait)
                time.sleep(wait)
                continue
            if not resp.ok:
                raise GraphError(resp)
            return resp.json() if resp.content else None
        raise PackagingError("unreachable")

    def get(self, path: str, headers: Optional[Dict[str, str]] = None) -> dict:
        return self.request("GET", path, headers=headers)

    def get_all(self, path: str) -> list:
        items, url = [], path
        while url:
            page = self.get(url)
            items += page.get("value", [])
            url = page.get("@odata.nextLink")
        return items

    def post(self, path: str, body: dict) -> Optional[dict]:
        return self.request("POST", path, json=body)

    def patch(self, path: str, body: dict) -> Optional[dict]:
        return self.request("PATCH", path, json=body)
