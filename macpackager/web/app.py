"""FastAPI application for the local web UI.

Security model (localhost, single user): the server binds to 127.0.0.1, but
any website open in the browser could still send requests to it and publish
with the cached Microsoft token. So:

1. Host header must be localhost/127.0.0.1 (blocks DNS rebinding).
2. A random per-launch token is required. `macpackager ui` opens
   http://127.0.0.1:<port>/?token=...; the server swaps it for an HttpOnly,
   SameSite=Strict cookie and redirects to /. Other sites can't send that cookie.
3. State-changing requests need the `X-Macpackager: 1` header. Cross-site pages
   can't add custom headers without a CORS preflight, which this server never
   allows; a foreign Origin header is rejected as well.
"""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import CONFIG_PATH
from ..util import PackagingError
from .auth import AuthNotConfigured, AuthService, NotSignedIn, ProviderFactory, config_provider
from .jobs import JobManager

STATIC_DIR = Path(__file__).parent / "static"
COOKIE = "macpkg_session"
CSRF_HEADER = "x-macpackager"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
DEFAULT_HOSTS = ("127.0.0.1", "localhost")

LOCKED_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>macpackager</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{font:15px -apple-system,system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 16px;color:#222}
@media (prefers-color-scheme:dark){body{background:#1c1c1e;color:#eee}}code{font-size:13px}</style></head>
<body><h1>macpackager</h1><p>This session is locked. Open the link that <code>macpackager ui</code>
printed in the terminal (it contains a one-time token), or restart it.</p></body></html>"""


@dataclass
class WebContext:
    projects_dir: Path                 # replaced when the setting changes (see api_common.put_settings)
    token: str
    jobs: JobManager
    auth: AuthService
    # Where projects_dir came from (config.PROJECTS_SOURCES). "flag"/"env" were chosen for
    # this run and stay; "config"/"default" follow the projects_dir setting.
    projects_source: str = "flag"
    allowed_hosts: Sequence[str] = field(default_factory=lambda: DEFAULT_HOSTS)


def _host_only(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):  # [::1]:8765
        return host[1:host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _origin_ok(origin: Optional[str], hosts: Sequence[str]) -> bool:
    if not origin:
        return True
    if origin == "null":
        return False
    rest = origin.split("://", 1)[-1]
    return _host_only(rest) in hosts


def create_app(projects_dir: Path, token: Optional[str] = None,
               provider_factory: Optional[ProviderFactory] = None,
               allowed_hosts: Sequence[str] = DEFAULT_HOSTS, projects_source: str = "flag") -> FastAPI:
    jobs = JobManager()
    # Default sign-in: tenant and app registration from the settings file the app uses
    # (app.state.config_path in tests), read again whenever the settings change.
    factory = provider_factory or config_provider(lambda: getattr(app.state, "config_path", CONFIG_PATH))
    ctx = WebContext(projects_dir=Path(projects_dir).expanduser().resolve(),
                     token=token or secrets.token_urlsafe(32), jobs=jobs,
                     auth=AuthService(jobs, factory), allowed_hosts=tuple(allowed_hosts),
                     projects_source=projects_source)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        jobs.close()

    app = FastAPI(title="macpackager", version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.ctx = ctx

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if _host_only(request.headers.get("host", "")) not in ctx.allowed_hosts:
            return JSONResponse({"detail": "invalid Host header"}, status_code=403)
        path = request.url.path

        url_token = request.query_params.get("token")
        if url_token is not None and path == "/":
            if not secrets.compare_digest(url_token, ctx.token):
                return HTMLResponse(LOCKED_PAGE, status_code=403)
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, ctx.token, httponly=True, samesite="strict", path="/")
            return resp

        authed = secrets.compare_digest(request.cookies.get(COOKIE, ""), ctx.token)
        if not authed:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "session locked: open the link printed by 'macpackager ui'",
                                     "code": "session_locked"}, status_code=401)
            return HTMLResponse(LOCKED_PAGE, status_code=401)
        if request.method not in SAFE_METHODS:
            if request.headers.get(CSRF_HEADER) != "1" or \
                    not _origin_ok(request.headers.get("origin"), ctx.allowed_hosts):
                return JSONResponse({"detail": "cross-site request rejected"}, status_code=403)
        response = await call_next(request)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif "cache-control" not in response.headers:
            # The page and its scripts: always ask whether they changed (a cheap 304 on localhost).
            # Without this, browsers keep using a cached script for a while after an update,
            # and the page runs old code against the new server.
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(NotSignedIn)
    async def _not_signed_in(request: Request, exc: NotSignedIn):
        return JSONResponse({"detail": str(exc), "code": "not_signed_in"}, status_code=401)

    @app.exception_handler(AuthNotConfigured)
    async def _not_configured(request: Request, exc: AuthNotConfigured):
        return JSONResponse({"detail": str(exc), "code": "auth_not_configured"}, status_code=503)

    @app.exception_handler(PackagingError)
    async def _packaging_error(request: Request, exc: PackagingError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    from . import api_common, api_macos
    app.include_router(api_common.router)
    app.include_router(api_macos.router)

    @app.get("/", include_in_schema=False)
    async def index():
        return HTMLResponse((STATIC_DIR / "index.html").read_text())

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app
