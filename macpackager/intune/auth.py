"""Microsoft Graph authentication via MSAL.

Configuration (environment variables):
  MACPKG_TENANT_ID      tenant id or domain (required)
  MACPKG_CLIENT_ID      app registration client id (required)
  MACPKG_CLIENT_SECRET  if set, use app-only (client credentials) auth;
                        otherwise interactive device-code sign-in as an admin.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

import msal

from ..util import PackagingError

DELEGATED_SCOPES = [
    "https://graph.microsoft.com/DeviceManagementApps.ReadWrite.All",
    "https://graph.microsoft.com/Group.Read.All",
]
APP_SCOPES = ["https://graph.microsoft.com/.default"]
CACHE_PATH = Path.home() / ".config" / "macpackager" / "msal_cache.json"
_SAVE_LOCK = threading.Lock()  # the web UI uses the provider from several threads


DeviceCodeCallback = Callable[[dict], None]


def _print_device_code(flow: dict) -> None:
    print(flow["message"], file=sys.stderr, flush=True)


class TokenProvider:
    """Callable returning a Graph access token (cached, refreshed by MSAL).

    on_device_code: called with the MSAL device flow dict ("user_code",
    "verification_uri", "message", "expires_in") when interactive sign-in is
    needed. Defaults to printing the message to stderr (CLI).
    """

    def __init__(self, tenant: str, client_id: str, client_secret: Optional[str] = None,
                 cache_path: Path = CACHE_PATH, on_device_code: Optional[DeviceCodeCallback] = None):
        authority = f"https://login.microsoftonline.com/{tenant}"
        self.tenant = tenant
        self.on_device_code = on_device_code or _print_device_code
        self.cache_path = cache_path
        self.cache = msal.SerializableTokenCache()
        if cache_path.is_file():
            self.cache.deserialize(cache_path.read_text())
        if client_secret:
            self.app = msal.ConfidentialClientApplication(
                client_id, authority=authority, client_credential=client_secret, token_cache=self.cache)
        else:
            self.app = msal.PublicClientApplication(client_id, authority=authority, token_cache=self.cache)
        self.confidential = bool(client_secret)

    @classmethod
    def from_env(cls, on_device_code: Optional[DeviceCodeCallback] = None) -> "TokenProvider":
        tenant = os.environ.get("MACPKG_TENANT_ID")
        client_id = os.environ.get("MACPKG_CLIENT_ID")
        if not tenant or not client_id:
            raise PackagingError("set MACPKG_TENANT_ID and MACPKG_CLIENT_ID (see README)")
        return cls(tenant, client_id, os.environ.get("MACPKG_CLIENT_SECRET"), on_device_code=on_device_code)

    def status(self) -> dict:
        """Sign-in state without triggering an interactive sign-in."""
        if self.confidential:
            return {"signed_in": True, "mode": "app", "account": None, "tenant": self.tenant}
        accounts = self.app.get_accounts()
        signed_in = False
        if accounts:
            # Only report signed in if a token can be obtained silently (refresh token still valid).
            signed_in = bool(self.app.acquire_token_silent(DELEGATED_SCOPES, account=accounts[0]))
            self._save()
        return {"signed_in": signed_in, "mode": "delegated",
                "account": accounts[0].get("username") if accounts else None, "tenant": self.tenant}

    def silent(self) -> Optional[str]:
        """An access token if one can be had without user interaction, else None."""
        if self.confidential:
            return self()
        accounts = self.app.get_accounts()
        result = self.app.acquire_token_silent(DELEGATED_SCOPES, account=accounts[0]) if accounts else None
        self._save()
        return result.get("access_token") if result else None

    def sign_out(self) -> None:
        for account in self.app.get_accounts():
            self.app.remove_account(account)
        self._save()

    def _save(self) -> None:
        with _SAVE_LOCK:
            self._save_locked()

    def _save_locked(self) -> None:
        if self.cache.has_state_changed:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.touch(mode=0o600, exist_ok=True)
            self.cache_path.write_text(self.cache.serialize())

    def __call__(self) -> str:
        if self.confidential:
            result = self.app.acquire_token_for_client(scopes=APP_SCOPES)
        else:
            result = None
            accounts = self.app.get_accounts()
            if accounts:
                result = self.app.acquire_token_silent(DELEGATED_SCOPES, account=accounts[0])
            if not result:
                flow = self.app.initiate_device_flow(scopes=DELEGATED_SCOPES)
                if "user_code" not in flow:
                    raise PackagingError(f"device flow failed: {flow.get('error_description', flow)}")
                self.on_device_code(flow)
                result = self.app.acquire_token_by_device_flow(flow)
        self._save()
        if not result or "access_token" not in result:
            raise PackagingError(f"authentication failed: {(result or {}).get('error_description', result)}")
        return result["access_token"]
