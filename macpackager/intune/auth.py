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
from pathlib import Path
from typing import Optional

import msal

from ..util import PackagingError

DELEGATED_SCOPES = [
    "https://graph.microsoft.com/DeviceManagementApps.ReadWrite.All",
    "https://graph.microsoft.com/Group.Read.All",
]
APP_SCOPES = ["https://graph.microsoft.com/.default"]
CACHE_PATH = Path.home() / ".config" / "macpackager" / "msal_cache.json"


class TokenProvider:
    def __init__(self, tenant: str, client_id: str, client_secret: Optional[str] = None,
                 cache_path: Path = CACHE_PATH):
        authority = f"https://login.microsoftonline.com/{tenant}"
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
    def from_env(cls) -> "TokenProvider":
        tenant = os.environ.get("MACPKG_TENANT_ID")
        client_id = os.environ.get("MACPKG_CLIENT_ID")
        if not tenant or not client_id:
            raise PackagingError("set MACPKG_TENANT_ID and MACPKG_CLIENT_ID (see README)")
        return cls(tenant, client_id, os.environ.get("MACPKG_CLIENT_SECRET"))

    def _save(self) -> None:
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
                print(flow["message"], file=sys.stderr, flush=True)
                result = self.app.acquire_token_by_device_flow(flow)
        self._save()
        if not result or "access_token" not in result:
            raise PackagingError(f"authentication failed: {(result or {}).get('error_description', result)}")
        return result["access_token"]
