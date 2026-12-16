"""Microsoft sign-in for the web UI.

Wraps the engine's TokenProvider (same env vars and token cache as the CLI):
- API requests only ever use a token obtained *silently*; if there is none,
  they fail with 401 and the UI offers "Sign in".
- Interactive (device code) sign-in only happens inside a job. The device
  code is emitted as a `device_code` event on that job's stream, so the UI
  can show it, whichever job needed it (sign-in, or a publish whose refresh
  token expired mid-way).
"""
from __future__ import annotations

from typing import Callable, Optional

from ..intune.graph import GraphClient
from ..util import PackagingError, log
from .jobs import JobManager


class NotSignedIn(PackagingError):
    pass


class AuthNotConfigured(PackagingError):
    pass


ProviderFactory = Callable[..., object]  # (on_device_code=...) -> TokenProvider-like


def _env_provider(on_device_code):
    from ..intune.auth import TokenProvider
    return TokenProvider.from_env(on_device_code=on_device_code)


class AuthService:
    def __init__(self, jobs: JobManager, provider_factory: ProviderFactory = _env_provider):
        self.jobs = jobs
        self._factory = provider_factory
        self._provider = None

    # -- provider ---------------------------------------------------------------
    @property
    def provider(self):
        if self._provider is None:
            try:
                self._provider = self._factory(on_device_code=self._on_device_code)
            except PackagingError as exc:
                raise AuthNotConfigured(str(exc)) from exc
        return self._provider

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
        return {"configured": True, **st, "signin_job": signin.id if signin else None}

    def start_signin(self):
        """Job that signs in interactively (no-op if a token is already available)."""
        existing = self.jobs.active(kind="signin")
        if existing:
            return existing
        provider = self.provider

        def run(reporter):
            provider()  # silent if possible, else device code (emitted to this job)
            st = provider.status()
            reporter.log(f"signed in as {st.get('account') or 'application'}")
            return st

        return self.jobs.submit("signin", "Sign in to Microsoft", run)

    def sign_out(self) -> None:
        self.provider.sign_out()

    def silent_token(self) -> str:
        token = self.provider.silent()
        if not token:
            raise NotSignedIn("not signed in to Microsoft: use 'Sign in' first")
        return token

    def graph(self, interactive: bool = False) -> GraphClient:
        """Graph client for API requests (silent) or jobs (interactive allowed)."""
        return GraphClient(self.provider if interactive else self.silent_token)
