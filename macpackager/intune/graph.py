"""Minimal Microsoft Graph client with throttling/retry handling."""
from __future__ import annotations

import time
from typing import Callable, Dict, Optional

import requests

from ..util import PackagingError, log

GRAPH = "https://graph.microsoft.com/beta"
RETRY_STATUS = (429, 502, 503, 504)
# A request that never reached Graph can be sent again. A POST may have been carried out
# even though the answer got lost (a second "create app" would make a duplicate), so
# only these are repeated after a network error:
RETRY_AFTER_NETWORK_ERROR = ("GET", "PATCH")


def network_reason(exc: Exception) -> str:
    """Short, URL-free description of a requests error (URLs can carry upload signatures)."""
    if isinstance(exc, requests.Timeout):
        return "timed out"
    if isinstance(exc, requests.ConnectionError):
        return "no connection"
    return type(exc).__name__


class GraphError(PackagingError):
    def __init__(self, resp: requests.Response):
        try:
            err = resp.json().get("error", {})
            msg = f"{err.get('code')}: {err.get('message')}"
        except (ValueError, AttributeError):
            msg = resp.text[:500]
        hint = ""
        if resp.status_code == 429:
            hint = " (Microsoft Graph is throttling this tenant: wait a few minutes and try again)"
        super().__init__(f"Graph {resp.request.method} {resp.url} -> {resp.status_code} {msg}{hint}")
        self.status = resp.status_code


class GraphUnavailable(PackagingError):
    """Graph could not be reached at all (network down, DNS, timeout)."""


def _retry_after(resp: requests.Response, default: float) -> float:
    try:
        return max(float(resp.headers.get("Retry-After", default)), 0)
    except (TypeError, ValueError):     # an HTTP date instead of seconds
        return default


class GraphClient:
    """retries: attempts per request. max_wait: the longest pause Graph may ask for (Retry-After)
    that is still waited out; a longer one fails the request instead (interactive callers
    pass a small value so a page never hangs on a throttled tenant)."""

    def __init__(self, token_provider: Callable[[], str], base: str = GRAPH, retries: int = 5,
                 max_wait: float = 120.0):
        self.token_provider = token_provider
        self.base = base
        self.retries = retries
        self.max_wait = max_wait
        self.session = requests.Session()

    def request(self, method: str, path: str, json: Optional[dict] = None, retries: Optional[int] = None,
                headers: Optional[Dict[str, str]] = None) -> Optional[dict]:
        url = path if path.startswith("https://") else f"{self.base}{path}"
        retries = retries or self.retries
        for attempt in range(retries):
            last = attempt == retries - 1
            backoff = min(2 ** (attempt + 1), self.max_wait)
            try:
                resp = self.session.request(
                    method, url, json=json, timeout=120,
                    headers={"Authorization": f"Bearer {self.token_provider()}", **(headers or {})},
                )
            except requests.RequestException as exc:
                reason = network_reason(exc)
                if last or method not in RETRY_AFTER_NETWORK_ERROR:
                    raise GraphUnavailable(f"could not reach Microsoft Graph ({reason}): check the network "
                                           "connection and try again") from exc
                log.warning("Microsoft Graph could not be reached (%s): trying again in %gs", reason, backoff)
                time.sleep(backoff)
                continue
            if resp.status_code in RETRY_STATUS and not last:
                wait = _retry_after(resp, backoff)
                if wait <= self.max_wait:
                    what = "is throttling requests (429)" if resp.status_code == 429 else f"answered {resp.status_code}"
                    log.warning("Microsoft Graph %s: waiting %gs (attempt %d of %d)", what, wait, attempt + 1, retries)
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

    def delete(self, path: str) -> None:
        self.request("DELETE", path)
