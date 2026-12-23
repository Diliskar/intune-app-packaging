"""Microsoft sign-in for the web UI.

Wraps the engine's TokenProvider (same config file, env vars and token cache as
the CLI):
- API requests only ever use a token obtained *silently*; if there is none,
  they fail with 401 and the UI offers "Sign in".
- Interactive sign-in only happens inside a job. What the user has to do is
  emitted as an event on that job's stream, so the UI can show it, whichever
  job needed it (sign-in, or a publish whose refresh token expired mid-way):
  `browser_signin` (a browser tab was opened) or `device_code` (code to enter),
  then `signin_end` when the job no longer waits for the user.
- The provider is built lazily from the settings and dropped by `reset()` when
  they change, so a new tenant or app registration needs no restart.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional, Set

from ..config import CONFIG_PATH, SIGN_IN_METHODS
from ..intune.graph import GraphClient
from ..util import PackagingError, log
from .jobs import JobManager


class NotSignedIn(PackagingError):
    pass


class AuthNotConfigured(PackagingError):
    pass


# (on_device_code=..., on_browser=..., on_interactive_end=...) -> TokenProvider-like
ProviderFactory = Callable[..., object]


def config_provider(config_path: Callable[[], Path] = lambda: CONFIG_PATH) -> ProviderFactory:
    """Factory building the provider from the config file (read again on every build)."""
    def factory(**callbacks):
        from ..intune.auth import TokenProvider
        return TokenProvider.from_config(config_path(), **callbacks)
    return factory


class AuthService:
    def __init__(self, jobs: JobManager, provider_factory: Optional[ProviderFactory] = None):
        self.jobs = jobs
        self._factory = provider_factory or config_provider()
        self._provider = None
        self._cancelled: Set[str] = set()   # sign-in jobs cancelled before they started

    # -- provider ---------------------------------------------------------------
    @property
    def provider(self):
        if self._provider is None:
            try:
                self._provider = self._factory(on_device_code=self._on_device_code, on_browser=self._on_browser,
                                               on_interactive_end=self._on_interactive_end)
            except PackagingError as exc:
                raise AuthNotConfigured(str(exc)) from exc
        return self._provider

    def reset(self, sign_out: bool = False) -> None:
        """Forget the provider after a settings change; the next use builds a new one.

        sign_out: also drop the cached accounts (the tenant or app registration changed).
        """
        self.cancel_signin()
        provider, self._provider = self._provider, None
        if sign_out and provider is not None:
            provider.sign_out()

    def _on_browser(self, info: dict) -> None:
        job = self.jobs.current()
        if job is not None:
            job.emit("browser_signin", timeout=info.get("timeout"), redirect_uri=info.get("redirect_uri"))

    def _on_interactive_end(self) -> None:
        job = self.jobs.current()
        if job is not None:
            job.emit("signin_end")

    def _on_device_code(self, flow: dict) -> None:
        job = self.jobs.current()
        if job is None:  # should not happen: interactive sign-in only runs in jobs
            log.warning("device code sign-in requested outside a job: %s", flow.get("message"))
            return
        job.emit("device_code", user_code=flow.get("user_code"), verification_uri=flow.get("verification_uri"),
                 message=flow.get("message"), expires_in=flow.get("expires_in"))

    # -- API ----------------------------------------------------------------------
    def status(self) -> dict:
        signin = self.jobs.active(kind="signin")
        try:
            provider = self.provider
        except AuthNotConfigured as exc:
            return {"configured": False, "signed_in": False, "error": str(exc), "signin_job": None}
        # Don't call into MSAL while a device flow is waiting for the user.
        if signin and signin.status == "running":
            return {"configured": True, "signed_in": False, "signin_job": signin.id}
        st = provider.status()
        return {"configured": True, **st, "sign_in": getattr(provider, "sign_in", None),
                "signin_job": signin.id if signin else None}

    def start_signin(self, method: Optional[str] = None):
        """Job that signs in interactively (no-op if a token is already available).

        method: "browser" or "device_code" for this sign-in only (default: the configured
        one). Asking for a method replaces a sign-in that is still waiting for the user.
        """
        if method is not None and method not in SIGN_IN_METHODS:
            raise PackagingError(f"unknown sign-in method {method!r}")
        provider = self.provider
        existing = self.jobs.active(kind="signin")
        if existing:
            if method is None:
                return existing
            self.cancel_signin()

        def run(reporter):
            if reporter.job.id in self._cancelled:
                self._cancelled.discard(reporter.job.id)
                raise PackagingError("sign-in cancelled")
            # silent if possible, else interactive (what to do is emitted to this job)
            provider() if method is None else provider(method)
            st = provider.status()
            reporter.log(f"signed in as {st.get('account') or 'application'}")
            return st

        return self.jobs.submit("signin", "Sign in to Microsoft", run)

    def cancel_signin(self, queued: bool = True) -> None:
        """Stop waiting for the user: the job that asked for the sign-in fails.

        queued: also drop sign-in jobs that have not started yet."""
        for job in self.jobs.list():
            if queued and job.kind == "signin" and job.status == "queued":
                self._cancelled.add(job.id)
        if self._provider is not None and hasattr(self._provider, "cancel_interactive"):
            self._provider.cancel_interactive()

    def sign_out(self) -> None:
        self.provider.sign_out()

    def silent_token(self) -> str:
        token = self.provider.silent()
        if not token:
            raise NotSignedIn("not signed in to Microsoft: use 'Sign in' first")
        return token

    def graph(self, interactive: bool = False) -> GraphClient:
        """Graph client for API requests (silent) or jobs (interactive allowed)."""
        if interactive:
            return GraphClient(self.provider)
        # A page request: answer within seconds, also when Graph throttles or is unreachable.
        return GraphClient(self.silent_token, retries=2, max_wait=5)
