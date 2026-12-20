"""Platform-neutral API: info, auth, groups, jobs (incl. SSE), settings, file browser."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import __version__
from ..config import (CONFIG_PATH, DEFAULT_SIGN_IN, IntuneSettings, installer_identities, load_config,
                      resolve_intune, save_config, validate_intune)
from ..util import PackagingError, log
from .app import WebContext

router = APIRouter(prefix="/api")

# Bump when the API changes in a way the frontend depends on. The page compares it with
# its own EXPECTED_API_VERSION: static files are re-read on every request, Python code
# only on restart, so after an update the page can be newer than the running server.
API_VERSION = 6

PLATFORMS = [
    {"id": "macos", "label": "macOS", "enabled": True},
    {"id": "windows", "label": "Windows", "enabled": False, "note": "coming later"},
]
INSTALLER_SUFFIXES = (".dmg", ".pkg", ".mpkg", ".app")
SSE_POLL = 0.2
SSE_KEEPALIVE = 15.0


def get_ctx(request: Request) -> WebContext:
    return request.app.state.ctx


# -- info ----------------------------------------------------------------------

@router.get("/info")
def info(ctx: WebContext = Depends(get_ctx)):
    return {"version": __version__, "api_version": API_VERSION, "platforms": PLATFORMS,
            "projects_dir": str(ctx.projects_dir)}


# -- auth ------------------------------------------------------------------------

@router.get("/auth/status")
def auth_status(ctx: WebContext = Depends(get_ctx)):
    return ctx.auth.status()


class SignInIn(BaseModel):
    method: Optional[str] = None     # "browser" | "device_code"; omitted = the configured method


@router.post("/auth/signin")
def auth_signin(body: Optional[SignInIn] = None, ctx: WebContext = Depends(get_ctx)):
    return ctx.auth.start_signin(body.method if body else None).summary()


@router.post("/auth/cancel")
def auth_cancel(ctx: WebContext = Depends(get_ctx)):
    """Stop a sign-in that is waiting for the user (browser tab or device code)."""
    ctx.auth.cancel_signin()
    return {"ok": True}


@router.post("/auth/signout")
def auth_signout(ctx: WebContext = Depends(get_ctx)):
    ctx.auth.sign_out()
    return ctx.auth.status()


@router.get("/groups")
def groups(q: str = Query("", max_length=120), ctx: WebContext = Depends(get_ctx)):
    from ..intune.content import search_groups
    if len(q.strip()) < 2:
        return []
    return search_groups(ctx.auth.graph(), q)


class GroupIds(BaseModel):
    ids: List[str]


@router.post("/groups/names")
def group_names(body: GroupIds, ctx: WebContext = Depends(get_ctx)):
    from ..intune.content import group_names as lookup
    return lookup(ctx.auth.graph(), body.ids)


# -- jobs ----------------------------------------------------------------------------

def _job(ctx: WebContext, job_id: str):
    job = ctx.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, f"no such job: {job_id}")
    return job


@router.get("/jobs")
def list_jobs(ctx: WebContext = Depends(get_ctx)):
    return [j.summary() for j in ctx.jobs.list()]


@router.get("/jobs/{job_id}")
def get_job(job_id: str, ctx: WebContext = Depends(get_ctx)):
    job = _job(ctx, job_id)
    events, _ = job.events_since(0)
    return {**job.summary(), "events": events}


@router.get("/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request, since: Optional[int] = None,
                     ctx: WebContext = Depends(get_ctx)):
    """Server-sent events: replays the job's events, then streams new ones until it ends.

    Resumes after `Last-Event-ID` (sent automatically by EventSource on reconnect) or `since`.
    """
    job = _job(ctx, job_id)
    last_id = request.headers.get("last-event-id")
    start = int(last_id) + 1 if last_id and last_id.isdigit() else max(since or 0, 0)

    async def stream():
        seq, last_sent = start, time.monotonic()
        yield "retry: 2000\n\n"
        while True:
            events, done = job.events_since(seq)
            for e in events:
                yield f"id: {e['seq']}\nevent: {e['kind']}\ndata: {json.dumps(e, default=str)}\n\n"
                seq = e["seq"] + 1
                last_sent = time.monotonic()
            if done and not events:
                yield "event: end\ndata: {}\n\n"
                return
            if await request.is_disconnected():
                return
            if time.monotonic() - last_sent > SSE_KEEPALIVE:
                yield ": keepalive\n\n"
                last_sent = time.monotonic()
            await asyncio.sleep(SSE_POLL)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# -- settings ---------------------------------------------------------------------------

class SigningIn(BaseModel):
    identity: Optional[str] = None
    sign_by_default: bool = False


class IntuneIn(BaseModel):
    tenant_id: Optional[str] = None              # "" or null = clear
    client_id: Optional[str] = None
    sign_in: Optional[str] = None                # "" or null = default


class SettingsIn(BaseModel):
    signing: Optional[SigningIn] = None          # omitted = unchanged
    identifier_prefix: Optional[str] = None      # omitted = unchanged, "" = clear
    intune: Optional[IntuneIn] = None            # omitted = unchanged


def _identities() -> List[str]:
    try:
        return installer_identities()
    except PackagingError as exc:
        log.warning("could not list signing identities: %s", exc)
        return []


def _config_path(request: Request) -> Path:
    return getattr(request.app.state, "config_path", CONFIG_PATH)


def project_identifiers(projects_dir: Path) -> List[str]:
    import yaml
    out = []
    if projects_dir.is_dir():
        for recipe in projects_dir.glob("*/recipe.yaml"):
            try:
                ident = (yaml.safe_load(recipe.read_text()) or {}).get("identifier")
            except (yaml.YAMLError, OSError, AttributeError):
                continue
            if isinstance(ident, str):
                out.append(ident)
    return out


def effective_prefix(request: Request) -> str:
    """Prefix for new package identifiers: setting > most common in existing projects > default."""
    from ..scaffold import DEFAULT_PREFIX, suggested_prefix
    cfg = load_config(_config_path(request))
    return cfg.identifier_prefix or suggested_prefix(project_identifiers(get_ctx(request).projects_dir)) \
        or DEFAULT_PREFIX


def _intune_settings(cfg) -> dict:
    """Stored values, plus what the environment overrides (shown read-only in the UI)."""
    try:
        conn = resolve_intune(cfg)
        effective, error = {"tenant_id": conn.tenant_id, "client_id": conn.client_id, "sign_in": conn.sign_in}, None
        env, secret = conn.env, bool(conn.client_secret)
    except PackagingError as exc:   # bad sign_in value in the file or environment
        effective, error, env, secret = {}, str(exc), {}, False
    return {"tenant_id": cfg.intune.tenant_id, "client_id": cfg.intune.client_id,
            "sign_in": cfg.intune.sign_in or DEFAULT_SIGN_IN,
            "env": {k: effective.get(k) for k, from_env in env.items() if from_env},
            "app_only": secret, "error": error}


def _connection_key(cfg):
    """(tenant, client id), sign-in method actually in effect; None if they can't be resolved."""
    try:
        conn = resolve_intune(cfg)
    except PackagingError:
        return None, None
    return (conn.tenant_id, conn.client_id), conn.sign_in


@router.get("/settings")
def get_settings(request: Request):
    from ..scaffold import DEFAULT_PREFIX, suggested_prefix
    path = _config_path(request)
    cfg = load_config(path)
    return {"signing": {"identity": cfg.signing.identity, "sign_by_default": cfg.signing.sign_by_default},
            "identities": _identities(), "config_path": str(path),
            "identifier_prefix": cfg.identifier_prefix,
            "intune": _intune_settings(cfg),
            "identifier_prefix_suggested": suggested_prefix(project_identifiers(get_ctx(request).projects_dir))
            or DEFAULT_PREFIX}


@router.put("/settings")
def put_settings(body: SettingsIn, request: Request):
    from ..scaffold import PREFIX_RE
    path = _config_path(request)
    cfg = load_config(path)
    if body.signing is not None:
        cfg.signing.identity = (body.signing.identity or "").strip() or None
        cfg.signing.sign_by_default = body.signing.sign_by_default
        if cfg.signing.sign_by_default and not cfg.signing.identity:
            raise PackagingError("choose a signing identity before turning default signing on")
    if body.identifier_prefix is not None:
        prefix = body.identifier_prefix.strip().rstrip(".")
        if prefix and not PREFIX_RE.match(prefix):
            raise PackagingError(f"invalid identifier prefix {prefix!r}: use something like com.contoso.pkg")
        cfg.identifier_prefix = prefix or None
    before = _connection_key(cfg)
    if body.intune is not None:
        cfg.intune = IntuneSettings(tenant_id=(body.intune.tenant_id or "").strip() or None,
                                    client_id=(body.intune.client_id or "").strip().lower() or None,
                                    sign_in=(body.intune.sign_in or "").strip() or None)
        validate_intune(cfg.intune)
    save_config(cfg, path)
    after = _connection_key(cfg)
    if after != before:
        # Rebuild the sign-in for the new settings. Accounts of another tenant or app
        # registration can't be used with the new one, so they are signed out.
        get_ctx(request).auth.reset(sign_out=after[0] != before[0])
    return get_settings(request)


# -- file browser -------------------------------------------------------------------------

def browse_roots(request: Request) -> List[Path]:
    return getattr(request.app.state, "browse_roots", None) or _browse_roots()


def path_allowed(request: Request, path: Path) -> bool:
    return _allowed(path, browse_roots(request))


def _browse_roots() -> List[Path]:
    roots = [Path.home().resolve()]
    if Path("/Volumes").is_dir():
        roots.append(Path("/Volumes").resolve())
    return roots


def _allowed(path: Path, roots: List[Path]) -> bool:
    return any(path == r or path.is_relative_to(r) for r in roots)


def _entry(p: Path) -> Optional[dict]:
    try:
        st = p.stat()
    except OSError:
        return None
    suffix = p.suffix.lower()
    if suffix in INSTALLER_SUFFIXES:
        kind = "installer"          # .app and some .pkg are directories, but are picked, not opened
    elif p.is_dir():
        kind = "dir"
    else:
        kind = "file"
    return {"name": p.name, "path": str(p), "type": kind, "size": st.st_size if kind != "dir" else None,
            "mtime": st.st_mtime}


@router.get("/fs/browse")
def fs_browse(request: Request, path: Optional[str] = None, show_hidden: bool = False):
    """List a folder (home and /Volumes only). Without `path`: ~/Downloads (or home)."""
    roots = browse_roots(request)
    if path:
        target = Path(path).expanduser().resolve()
    else:
        downloads = roots[0] / "Downloads"
        target = downloads if downloads.is_dir() else roots[0]
    if not _allowed(target, roots):
        raise HTTPException(403, "only your home folder and /Volumes can be browsed")
    if not target.is_dir():
        raise HTTPException(404, f"not a folder: {target}")
    try:
        names = os.listdir(target)
    except PermissionError:
        raise HTTPException(403, f"permission denied: {target}")
    entries = []
    for name in names:
        if name.startswith(".") and not show_hidden:
            continue
        e = _entry(target / name)
        if e:
            entries.append(e)
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    parent = target.parent if target.parent != target and _allowed(target.parent, roots) else None
    return {"path": str(target), "parent": str(parent) if parent else None,
            "roots": [str(r) for r in roots], "entries": entries}
