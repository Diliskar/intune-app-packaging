"""macOS API: projects (list/detail), icon, build and publish jobs, Intune app state.

A project is a folder in the projects dir containing a recipe.yaml. All logic
lives in the engine (project/workflow/recipe_io); this module only translates.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import workflow
from ..builder import BuildResult, _safe
from ..intune.content import APPS, portal_url
from ..project import ICON_TYPES, Project, load_project
from ..recipe_io import read_recipe, recipe_file
from ..state import load_state
from ..util import PackagingError, log
from .api_common import get_ctx
from .app import WebContext

router = APIRouter(prefix="/api/macos")

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,99}$")
INSTALLER_KINDS = {".dmg": "dmg", ".pkg": "pkg", ".mpkg": "pkg", ".app": "app"}


# -- helpers ------------------------------------------------------------------------

def project_dir(ctx: WebContext, name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, f"invalid project name: {name!r}")
    d = (ctx.projects_dir / name).resolve()
    if d.parent != ctx.projects_dir or not (d / "recipe.yaml").is_file():
        raise HTTPException(404, f"no such project: {name}")
    return d


def _file_info(path: Optional[Path], base: Path) -> Optional[dict]:
    if path is None:
        return None
    info = {"path": str(path), "name": path.name, "exists": path.exists()}
    try:
        info["rel"] = str(path.relative_to(base))
    except ValueError:
        info["rel"] = None
    if info["exists"]:
        st = path.stat()
        info.update(size=st.st_size if path.is_file() else None, mtime=st.st_mtime, is_dir=path.is_dir())
    return info


def _dist(project_dir_: Path) -> List[dict]:
    dist = project_dir_ / "dist"
    if not dist.is_dir():
        return []
    pkgs = [p for p in dist.glob("*.pkg") if p.is_file()]
    pkgs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime} for p in pkgs]


def _icon_path(project: Project) -> Optional[Path]:
    if project.intune and project.intune.icon and project.intune.icon.is_file():
        return project.intune.icon
    extracted = project.base_dir / "dist" / f"{_safe(project.name)}.png"
    return extracted if extracted.is_file() else None


def project_status(project: Project) -> dict:
    """status: new | published | changed | error, plus a human-readable message."""
    state = load_state(project)
    if not project.intune:
        return {"status": "error", "message": "recipe has no 'intune' section"}
    if not project.source.exists():
        return {"status": "error", "message": f"source not found: {project.source}"}
    if not project.intune.app_id:
        return {"status": "new", "message": "not published yet: Publish creates a new Intune app"}
    try:
        changed = workflow.needs_upload(project, cached=True)
    except PackagingError as exc:
        return {"status": "error", "message": str(exc)}
    if state.get("app_id") != project.intune.app_id:
        return {"status": "changed", "message": "no upload recorded for this appId: Publish uploads the package"}
    if changed:
        return {"status": "changed", "message": "package inputs changed since the last upload: Publish uploads "
                                                "a new version"}
    return {"status": "published", "message": f"package {state.get('version')} is in Intune; Publish only "
                                              "updates metadata and assignments"}


def _signing(project: Project) -> dict:
    try:
        identity = workflow.signing_identity(project)
        return {"identity": identity, "enabled": bool(identity), "error": None,
                "recipe_override": project.signing_enabled}
    except PackagingError as exc:
        return {"identity": None, "enabled": True, "error": str(exc), "recipe_override": project.signing_enabled}


def _active_job(ctx: WebContext, name: str) -> Optional[dict]:
    job = ctx.jobs.active(project=name)
    return job.summary() if job else None


def build_dict(r: BuildResult) -> dict:
    return {"pkg": r.pkg_path.name, "pkg_path": str(r.pkg_path), "size": r.pkg_path.stat().st_size,
            "version": r.version, "passthrough": r.passthrough, "signed_by": r.signed_by,
            "pkg_identifier": r.pkg_identifier, "components": r.components,
            "bundles": [{"bundle_id": b.bundle_id, "version": b.version, "install_path": b.install_path}
                        for b in r.bundles]}


# -- projects -------------------------------------------------------------------------

@router.get("/projects")
def list_projects(ctx: WebContext = Depends(get_ctx)):
    items = []
    if not ctx.projects_dir.is_dir():
        return items
    for d in sorted(ctx.projects_dir.iterdir(), key=lambda p: p.name.lower()):
        if not (d / "recipe.yaml").is_file() or not NAME.match(d.name):
            continue
        item = {"name": d.name, "display_name": d.name, "active_job": _active_job(ctx, d.name)}
        try:
            project = load_project(d)
        except PackagingError as exc:
            items.append({**item, "status": "error", "message": f"invalid recipe: {exc}"})
            continue
        state = load_state(project)
        dist = _dist(d)
        items.append({
            **item,
            "display_name": project.intune.display_name if project.intune else project.name,
            "app_id": project.intune.app_id if project.intune else None,
            "version": state.get("version"),
            "updated": state.get("updated"),
            "last_build": dist[0] if dist else None,
            "has_icon": _icon_path(project) is not None,
            **project_status(project),
        })
    return items


@router.get("/projects/{name}")
def get_project(name: str, ctx: WebContext = Depends(get_ctx)):
    d = project_dir(ctx, name)
    recipe = recipe_file(d)
    try:
        data = read_recipe(recipe)
    except PackagingError:
        data = {}  # unparsable YAML: still return the raw text so the user can see what's wrong
    out = {"name": name, "path": str(d), "recipe_path": str(recipe), "yaml": recipe.read_text(),
           "recipe": data, "dist": _dist(d), "active_job": _active_job(ctx, name)}
    try:
        project = load_project(d)
    except PackagingError as exc:
        return {**out, "error": str(exc), "status": "error", "message": f"invalid recipe: {exc}"}
    state = load_state(project)
    app_id = project.intune.app_id if project.intune else None
    return {
        **out,
        "error": None,
        **project_status(project),
        "state": state,
        "app_id": app_id,
        "portal_url": portal_url(app_id) if app_id else None,
        "has_icon": _icon_path(project) is not None,
        "signing": _signing(project),
        "source": {**_file_info(project.source, d), "kind": INSTALLER_KINDS.get(project.source.suffix.lower())},
        "files": [{**_file_info(f.src, d), "dest": f.dest, "mode": f"{f.mode:04o}" if f.mode is not None else None}
                  for f in project.files],
        "scripts": {"preinstall": _file_info(project.preinstall, d),
                    "postinstall": _file_info(project.postinstall, d),
                    "intune_pre": _file_info(project.intune.pre_install_script, d) if project.intune else None,
                    "intune_post": _file_info(project.intune.post_install_script, d) if project.intune else None},
    }


@router.get("/projects/{name}/icon")
def project_icon(name: str, ctx: WebContext = Depends(get_ctx)):
    project = load_project(project_dir(ctx, name))
    icon = _icon_path(project)
    if icon is None:
        raise HTTPException(404, "no icon")
    return FileResponse(icon, media_type=ICON_TYPES.get(icon.suffix.lower(), "image/png"),
                        headers={"Cache-Control": "no-cache"})


@router.get("/projects/{name}/scripts/{which}")
def project_script(name: str, which: str, ctx: WebContext = Depends(get_ctx)):
    """Script content for the read-only view (preinstall|postinstall|intune_pre|intune_post)."""
    project = load_project(project_dir(ctx, name))
    paths = {"preinstall": project.preinstall, "postinstall": project.postinstall,
             "intune_pre": project.intune.pre_install_script if project.intune else None,
             "intune_post": project.intune.post_install_script if project.intune else None}
    if which not in paths:
        raise HTTPException(404, f"unknown script: {which}")
    path = paths[which]
    if path is None or not path.is_file():
        raise HTTPException(404, "script not set")
    if path.stat().st_size > 512 * 1024:
        raise HTTPException(413, "script too large to show")
    return {"path": str(path), "content": path.read_text(errors="replace")}


# -- jobs -------------------------------------------------------------------------------

class BuildIn(BaseModel):
    sign: Optional[bool] = None          # None = recipe / global default


class PublishIn(BuildIn):
    force_upload: bool = False


def _busy(ctx: WebContext, name: str) -> None:
    job = ctx.jobs.active(project=name)
    if job:
        raise HTTPException(409, f"'{name}' already has a {job.kind} job ({job.status})")


@router.post("/projects/{name}/build")
def build_project(name: str, body: BuildIn = BuildIn(), ctx: WebContext = Depends(get_ctx)):
    d = project_dir(ctx, name)
    load_project(d)  # validate now, so errors show immediately instead of in the job
    _busy(ctx, name)

    def run(reporter):
        project = load_project(d)
        return build_dict(workflow.build_project(project, reporter, sign=body.sign))

    return ctx.jobs.submit("build", f"Build {name}", run, project=name).summary()


@router.post("/projects/{name}/publish")
def publish_project(name: str, body: PublishIn = PublishIn(), ctx: WebContext = Depends(get_ctx)):
    d = project_dir(ctx, name)
    project = load_project(d)
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    ctx.auth.provider  # raises 503 if Intune auth isn't configured
    _busy(ctx, name)

    def run(reporter):
        project = load_project(d)
        graph = ctx.auth.graph(interactive=True)  # device code (if needed) shows up in this job
        res = workflow.publish_project(project, graph, reporter, sign=body.sign, force_upload=body.force_upload,
                                       on_build=lambda r: reporter.emit("build_result", **build_dict(r)))
        return {**res.to_dict(), "portal_url": portal_url(res.app_id)}

    return ctx.jobs.submit("publish", f"Publish {name}", run, project=name).summary()


# -- Intune -------------------------------------------------------------------------------

@router.get("/projects/{name}/intune")
def project_intune_app(name: str, ctx: WebContext = Depends(get_ctx)):
    """The app as Intune currently has it (needs a sign-in; never interactive)."""
    project = load_project(project_dir(ctx, name))
    if not project.intune or not project.intune.app_id:
        raise HTTPException(404, "project has no appId yet")
    from ..intune.graph import GraphError
    try:
        app = ctx.auth.graph().get(f"{APPS}/{project.intune.app_id}")
    except GraphError as exc:
        if exc.status == 404:
            raise HTTPException(404, f"app {project.intune.app_id} no longer exists in Intune")
        raise
    keys = ("id", "displayName", "publisher", "primaryBundleId", "primaryBundleVersion", "committedContentVersion",
            "publishingState", "lastModifiedDateTime", "createdDateTime", "fileName", "isAssigned")
    return {k: app.get(k) for k in keys}


@router.get("/apps")
def list_apps(ctx: WebContext = Depends(get_ctx)):
    """macOS PKG apps in the tenant, with the local project linked to each (if any)."""
    from ..intune.macos import list_pkg_apps
    linked = {}
    if ctx.projects_dir.is_dir():
        for d in ctx.projects_dir.iterdir():
            try:
                p = load_project(d)
            except (PackagingError, OSError):
                continue
            if p.intune and p.intune.app_id:
                linked[p.intune.app_id] = d.name
    apps = list_pkg_apps(ctx.auth.graph())
    return sorted(({"id": a["id"], "displayName": a.get("displayName"), "publisher": a.get("publisher"),
                    "primaryBundleId": a.get("primaryBundleId"), "primaryBundleVersion": a.get("primaryBundleVersion"),
                    "project": linked.get(a["id"])} for a in apps),
                  key=lambda a: (a["displayName"] or "").lower())
