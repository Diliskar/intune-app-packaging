"""Microsoft Graph authentication via MSAL.

Configuration: the `intune:` section of ~/.config/macpackager/config.yaml, or
environment variables (which win, see config.resolve_intune):
  MACPKG_TENANT_ID      tenant id or domain (required)
  MACPKG_CLIENT_ID      app registration client id (required)
  MACPKG_SIGN_IN        browser (default) or device_code
  MACPKG_CLIENT_SECRET  environment only. If set, use app-only (client
                        credentials) auth; otherwise sign in as an admin.

Interactive sign-in, when no cached token can be refreshed:
  browser      authorization code + PKCE in the default browser; MSAL listens on
               a loopback port. The app registration needs the redirect URI
               http://localhost (platform "Mobile and desktop applications").
  device_code  a code to enter at https://microsoft.com/devicelogin. Needs
               "Allow public client flows"; often blocked by Conditional Access.
"""
from __future__ import annotations

import contextlib
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import msal
import requests

from ..config import CONFIG_PATH, DEFAULT_SIGN_IN, SIGN_IN_METHODS, load_config, resolve_intune
from ..util import PackagingError

DELEGATED_SCOPES = [
    "https://graph.microsoft.com/DeviceManagementApps.ReadWrite.All",
    "https://graph.microsoft.com/Group.Read.All",
]
APP_SCOPES = ["https://graph.microsoft.com/.default"]
CACHE_PATH = Path.home() / ".config" / "macpackager" / "msal_cache.json"
REDIRECT_URI = "http://localhost"   # what MSAL uses for browser sign-in (any port)
BROWSER_TIMEOUT = 300               # seconds to finish the sign-in in the browser
_SAVE_LOCK = threading.Lock()  # the web UI uses the provider from several threads

_PAGE = ("<html><head><meta charset='utf-8'><title>macpackager</title></head>"
         "<body style='font:15px -apple-system,system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 16px'>"
         "<h1>macpackager</h1><p>{}</p></body></html>")
_SUCCESS_PAGE = _PAGE.format("Signed in. You can close this tab and return to macpackager.")
_ERROR_PAGE = _PAGE.format("Sign-in failed. $error: $error_description<br><br>"
                           "You can close this tab and return to macpackager.")


class SignInCancelled(PackagingError):
    pass


@contextlib.contextmanager
def _sign_in_service():
    """MSAL talks to login.microsoftonline.com with requests: say so when that is unreachable."""
    try:
        yield
    except requests.RequestException as exc:
        raise PackagingError("could not reach Microsoft's sign-in service (login.microsoftonline.com): "
                             "check the network connection") from exc


DeviceCodeCallback = Callable[[dict], None]
BrowserCallback = Callable[[dict], None]


def _print_device_code(flow: dict) -> None:
    print(flow["message"], file=sys.stderr, flush=True)


def _print_browser(info: dict) -> None:
    print(f"Opening the browser to sign in to Microsoft (waiting up to {info['timeout'] // 60} min, Ctrl+C to "
          f"cancel).\nIf it shows AADSTS50011, add the redirect URI {info['redirect_uri']} to the app "
          "registration, or use a code instead: macpackager config intune --sign-in device_code",
          file=sys.stderr, flush=True)


class TokenProvider:
    """Callable returning a Graph access token (cached, refreshed by MSAL).

    sign_in: how to sign in interactively when needed, "browser" or "device_code".
    on_device_code: called with the MSAL device flow dict ("user_code",
    "verification_uri", "message", "expires_in") when a device code sign-in
    starts. Defaults to printing the message to stderr (CLI).
    on_browser: called with {"timeout", "redirect_uri"} just before the browser
    is opened for a sign-in. Defaults to a hint on stderr (CLI).
    on_interactive_end: called when an interactive sign-in is over (signed in,
    failed or cancelled), so a UI can stop showing the prompt.
    """

    def __init__(self, tenant: str, client_id: str, client_secret: Optional[str] = None,
                 cache_path: Optional[Path] = None, on_device_code: Optional[DeviceCodeCallback] = None,
                 sign_in: str = DEFAULT_SIGN_IN, on_browser: Optional[BrowserCallback] = None,
                 on_interactive_end: Optional[Callable[[], None]] = None):
        authority = f"https://login.microsoftonline.com/{tenant}"
        self.tenant = tenant
        self.client_id = client_id
        self.sign_in = sign_in
        self.on_device_code = on_device_code or _print_device_code
        self.on_browser = on_browser or _print_browser
        self.on_interactive_end = on_interactive_end or (lambda: None)
        self.cache_path = cache_path = cache_path or CACHE_PATH
        self.cache = msal.SerializableTokenCache()
        self._cancel = threading.Event()
        if cache_path.is_file():
            self.cache.deserialize(cache_path.read_text())
        if client_secret:
            self.app = msal.ConfidentialClientApplication(
                client_id, authority=authority, client_credential=client_secret, token_cache=self.cache)
        else:
            self.app = msal.PublicClientApplication(client_id, authority=authority, token_cache=self.cache)
        self.confidential = bool(client_secret)

    @classmethod
    def from_config(cls, config_path: Path = CONFIG_PATH, **callbacks) -> "TokenProvider":
        """Provider for the tenant and app registration in the config file / environment.

        callbacks: on_device_code, on_browser, on_interactive_end (see the class).
        """
        conn = resolve_intune(load_config(config_path))
        if not conn.configured:
            missing = " and ".join(name for name, value in (("tenant", conn.tenant_id), ("client id", conn.client_id))
                                   if not value)
            raise PackagingError(f"Intune {missing} not set: use Settings in the web UI, 'macpackager config "
                                 "intune --tenant ... --client-id ...', or MACPKG_TENANT_ID / MACPKG_CLIENT_ID")
        return cls(conn.tenant_id, conn.client_id, conn.client_secret, sign_in=conn.sign_in, **callbacks)

    # -- silent -------------------------------------------------------------------
    def _silent(self):
        """(token result, account) from the cache / a refresh token, else (None, first account)."""
        accounts = self.app.get_accounts()
        # The cache can hold accounts of another tenant or app registration: try each.
        with _sign_in_service():
            for account in accounts:
                result = self.app.acquire_token_silent(DELEGATED_SCOPES, account=account)
                if result and "access_token" in result:
                    return result, account
        return None, accounts[0] if accounts else None

    def status(self) -> dict:
        """Sign-in state without triggering an interactive sign-in."""
        if self.confidential:
            return {"signed_in": True, "mode": "app", "account": None, "tenant": self.tenant}
        # Only report signed in if a token can be obtained silently (refresh token still valid).
        result, account = self._silent()
        self._save()
        return {"signed_in": bool(result), "mode": "delegated",
                "account": account.get("username") if account else None, "tenant": self.tenant}

    def silent(self) -> Optional[str]:
        """An access token if one can be had without user interaction, else None."""
        if self.confidential:
            return self()
        result, _ = self._silent()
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

    # -- interactive ----------------------------------------------------------------
    def cancel_interactive(self) -> None:
        """Make a sign-in that is waiting for the user fail with SignInCancelled (from any thread)."""
        self._cancel.set()

    def _device_code_flow(self) -> dict:
        with _sign_in_service():
            flow = self.app.initiate_device_flow(scopes=DELEGATED_SCOPES)
        if "user_code" not in flow:
            raise PackagingError(f"device flow failed: {flow.get('error_description', flow)}")
        self.on_device_code(flow)
        with _sign_in_service():
            result = self.app.acquire_token_by_device_flow(
                flow, exit_condition=lambda f: self._cancel.is_set() or time.time() > f.get("expires_at", 0))
        if self._cancel.is_set():
            raise SignInCancelled("sign-in cancelled")
        return result

    def _browser_flow(self) -> dict:
        self.on_browser({"timeout": BROWSER_TIMEOUT, "redirect_uri": REDIRECT_URI})
        box: dict = {}

        def work():
            try:
                box["result"] = self.app.acquire_token_interactive(
                    DELEGATED_SCOPES, prompt="select_account", timeout=BROWSER_TIMEOUT,
                    success_template=_SUCCESS_PAGE, error_template=_ERROR_PAGE)
            except Exception as exc:  # reported on the calling thread below
                box["error"] = exc

        # MSAL blocks until the browser redirects back or the timeout passes, and can't be
        # interrupted. Waiting on a helper thread keeps cancel (and Ctrl+C) responsive; after a
        # cancel the abandoned listener just times out.
        worker = threading.Thread(target=work, name="macpackager-signin", daemon=True)
        worker.start()
        while worker.is_alive():
            if self._cancel.wait(0.2):
                raise SignInCancelled("sign-in cancelled")
            worker.join(0.05)
        error = box.get("error")
        if error is not None:
            if type(error).__name__ == "BrowserInteractionTimeoutError":
                raise PackagingError(
                    f"browser sign-in was not finished within {BROWSER_TIMEOUT // 60} minutes. If the browser "
                    f"showed AADSTS50011, add the redirect URI {REDIRECT_URI} (Mobile and desktop "
                    "applications) to the app registration, or sign in with a code instead")
            raise PackagingError(f"browser sign-in failed: {error}")
        return box.get("result")

    def interactive(self, method: Optional[str] = None) -> dict:
        """Sign in with the given method (default: the configured one); returns the MSAL result."""
        method = method or self.sign_in
        if method not in SIGN_IN_METHODS:
            raise PackagingError(f"unknown sign-in method {method!r}")
        self._cancel.clear()
        try:
            return self._device_code_flow() if method == "device_code" else self._browser_flow()
        finally:
            self.on_interactive_end()

    def __call__(self, method: Optional[str] = None) -> str:
        """An access token; signs in interactively (with `method`) if none can be had silently."""
        if self.confidential:
            with _sign_in_service():
                result = self.app.acquire_token_for_client(scopes=APP_SCOPES)
        else:
            result, _ = self._silent()
            if not result:
                result = self.interactive(method)
        self._save()
        if not result or "access_token" not in result:
            raise PackagingError(f"authentication failed: {(result or {}).get('error_description', result)}")
        return result["access_token"]
