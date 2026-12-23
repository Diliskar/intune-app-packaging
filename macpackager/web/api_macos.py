"""macOS API: projects (list/detail), icon, build and publish jobs, Intune app state, import from Intune.

A project is a folder in the projects dir containing a recipe.yaml. All logic
lives in the engine (project/workflow/recipe_io); this module only translates.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import tracker, workflow
from ..builder import BuildResult, _safe
from ..intune.content import APPS, portal_url
from ..project import ICON_TYPES, Project, load_project
from ..recipe_io import read_recipe, recipe_file, render_recipe, validate_text, write_text_validated
from ..state import (import_warnings, load_contents, load_download, load_state, save_contents, save_download,
                     upload_history)
from ..util import PackagingError, log
from .api_common import get_ctx
from .app import WebContext

router = APIRouter(prefix="/api/macos")

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,99}$")
INSTALLER_KINDS = {".dmg": "dmg", ".pkg": "pkg", ".mpkg": "pkg", ".app": "app", ".zip": "zip"}


# -- helpers ------------------------------------------------------------------------

def project_dir(ctx: WebContext, name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, f"invalid project name: {name!r}")
    d = (ctx.projects_dir / name).resolve()
    if d.parent != ctx.projects_dir or not (d / "recipe.yaml").is_file():
        raise HTTPException(404, f"no such project: {name}")
    return d


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def project_path(d: Path, rel: str, under: Optional[str] = None) -> Path:
    """Resolve `rel` inside project dir `d` (optionally inside its `under` subfolder); no escaping."""
    if not rel or rel.startswith("/") or "\0" in rel:
        raise HTTPException(400, f"invalid path: {rel!r}")
    base = (d / under).resolve() if under else d.resolve()
    p = (d / rel).resolve()
    if not p.is_relative_to(base) or p == base or any(part.startswith(".") for part in p.relative_to(d).parts):
        raise HTTPException(400, f"path must be inside {under or 'the project'}/: {rel}")
    return p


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
    """status: new | published | changed | nosource | error, plus a human-readable message.

    nosource: the installer file is gone, but its package is in Intune: metadata and
    assignments can still be published.
    """
    state = load_state(project)
    if not project.intune:
        return {"status": "error", "message": "recipe has no 'intune' section"}
    # Imported from Intune and nothing uploaded from here yet: there is no build to compare with.
    imported = bool(state.get("imported")) and not state.get("fingerprint")
    if not project.source.exists():
        if imported and workflow.uploaded_before(project):
            return {"status": "nosource",
                    "message": f"Imported from Intune, where package {state.get('version')} is. Intune doesn't hand "
                               "the installer out, so the project has none yet: Publish updates metadata and "
                               "assignments; to upload a new version, choose the installer (Update…)"}
        if workflow.uploaded_before(project):
            return {"status": "nosource",
                    "message": f"installer not found: {project.source}. Package {state.get('version')} is in "
                               "Intune, so Publish still updates metadata and assignments; choose the installer "
                               "again to build or upload a new version"}
        how = "downloads it from the recipe's link" if project.download_url else "takes a file or a download link"
        return {"status": "error", "message": f"installer not found: {project.source}. Update… {how}"}
    if not project.intune.app_id:
        return {"status": "new", "message": "not published yet: Publish creates a new Intune app"}
    try:
        changed = workflow.needs_upload(project, cached=True)
    except PackagingError as exc:
        return {"status": "error", "message": str(exc)}
    if state.get("app_id") != project.intune.app_id:
        return {"status": "changed", "message": "no upload recorded for this appId: Publish uploads the package"}
    if changed and imported:
        return {"status": "changed", "message": f"imported from Intune (package {state.get('version')}), and no "
                                                "package was uploaded from this project yet: Publish builds the "
                                                "installer and uploads it as a new version of the app"}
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


def _installer(project: Project) -> dict:
    """What the installer puts on the Mac, if a build or inspection has found out (payload tree)."""
    contents = load_contents(project)
    if contents is None:
        return {"known": False, "kind": None, "inner": None, "items": []}
    # feed_looked: contents kept by an earlier version of this tool say nothing about a feed.
    return {"known": True, "kind": contents.get("kind"), "inner": contents.get("inner"),
            "items": contents.get("items") or [], "signer": contents.get("signer"),
            "feed": contents.get("feed") or None, "feed_looked": "feed" in contents}


def _update_badge(project: Project) -> Optional[dict]:
    """The last update check in short, for the project list: None unless the project is watched."""
    st = tracker.status(project)
    if st is None:
        return None
    return {"state": st["state"], "version": (st["found"] or {}).get("version"),
            "current_version": st["current_version"], "checked": st["checked"]}


def _download(project: Project) -> Optional[dict]:
    """The recipe's download link and what is on record about the last download from it."""
    from ..download import host_of
    last = load_download(project)
    if not project.download_url and not last:
        return None
    url = project.download_url
    return {"url": url, "host": host_of(url) if url else None,
            "last": last if last and (not url or last.get("url") == url) else None}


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
            "publisher": project.intune.publisher if project.intune else None,
            "identifier": project.identifier,
            "app_id": project.intune.app_id if project.intune else None,
            "version": state.get("version"),
            "updated": state.get("updated"),
            "last_build": dist[0] if dist else None,
            "has_icon": _icon_path(project) is not None,
            "update": _update_badge(project),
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
    text = recipe.read_text()
    out = {"name": name, "path": str(d), "recipe_path": str(recipe), "yaml": text, "yaml_sha": _sha(text),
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
        "state": {k: v for k, v in state.items() if k != "history"},
        "uploads": upload_history(project),          # newest first; `kept`: the package file is still in dist/
        "import_warnings": import_warnings(project),
        "app_id": app_id,
        "portal_url": portal_url(app_id) if app_id else None,
        "has_icon": _icon_path(project) is not None,
        "signing": _signing(project),
        "source": {**_file_info(project.source, d), "kind": INSTALLER_KINDS.get(project.source.suffix.lower())},
        "installer": _installer(project),
        "download": _download(project),
        "updates": tracker.status(project),          # None: the recipe names no update source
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
    project = load_project(d)  # validate now, so errors show immediately instead of in the job
    if not project.source.exists():
        raise PackagingError(workflow.missing_installer(project))
    _busy(ctx, name)

    def run(reporter):
        project = load_project(d)
        return build_dict(workflow.build_project(project, reporter, sign=body.sign))

    return ctx.jobs.submit("build", f"Build {name}", run, project=name, can_cancel=True).summary()


@router.post("/projects/{name}/publish")
def publish_project(name: str, body: PublishIn = PublishIn(), ctx: WebContext = Depends(get_ctx)):
    d = project_dir(ctx, name)
    project = load_project(d)
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    if not project.source.exists() and (body.force_upload or not workflow.uploaded_before(project)):
        raise PackagingError(workflow.missing_installer(project))
    ctx.auth.provider  # raises 503 if Intune auth isn't configured
    _busy(ctx, name)

    def run(reporter):
        project = load_project(d)
        graph = ctx.auth.graph(interactive=True)  # a sign-in prompt (if needed) shows up in this job
        res = workflow.publish_project(project, graph, reporter, sign=body.sign, force_upload=body.force_upload,
                                       on_build=lambda r: reporter.emit("build_result", **build_dict(r)))
        return {**res.to_dict(), "portal_url": portal_url(res.app_id)}

    return ctx.jobs.submit("publish", f"Publish {name}", run, project=name, can_cancel=True).summary()


class DeleteIn(BaseModel):
    app_id: str                          # the app the user was shown and agreed to delete


@router.post("/projects/{name}/delete")
def delete_app(name: str, body: DeleteIn, ctx: WebContext = Depends(get_ctx)):
    """Delete the project's app in Intune (a job). The project itself stays, without the link to the app."""
    d = project_dir(ctx, name)
    project = load_project(d)
    if not project.intune or project.intune.app_id != body.app_id:
        raise HTTPException(409, "the recipe names another Intune app by now: reload the project")
    ctx.auth.provider  # raises 503 if Intune auth isn't configured
    _busy(ctx, name)

    def run(reporter):
        return workflow.delete_from_intune(load_project(d), ctx.auth.graph(interactive=True), body.app_id, reporter)

    return ctx.jobs.submit("delete", f"Delete {name} from Intune", run, project=name).summary()


@router.get("/projects/{name}/plan")
def publish_plan(name: str, force_upload: bool = False, sign: Optional[bool] = None,
                 ctx: WebContext = Depends(get_ctx)):
    """What Publish would do: package, app details and assignments against Intune. Changes nothing.

    Signed out, the answer is what the project itself tells (`signed_in` false, nothing compared).
    """
    from ..plan import publish_plan as make_plan
    from .auth import AuthNotConfigured, NotSignedIn

    project = load_project(project_dir(ctx, name))
    try:
        plan = make_plan(project, ctx.auth.graph(), sign=sign, force_upload=force_upload)
        signed_in = True
    except (NotSignedIn, AuthNotConfigured):
        plan = make_plan(project, None, sign=sign, force_upload=force_upload)
        signed_in = False
    return {**plan.to_dict(), "signed_in": signed_in, "uploads": plan.uploads,
            "portal_url": portal_url(plan.app_id) if plan.app_id else None}


@router.post("/projects/{name}/inspect")
def inspect_project(name: str, ctx: WebContext = Depends(get_ctx)):
    """Open the project's installer to learn what it installs (shown in the payload tree)."""
    from ..scaffold import inspect_installer
    d = project_dir(ctx, name)
    project = load_project(d)
    if not project.source.exists():
        raise PackagingError(workflow.missing_installer(project))
    _busy(ctx, name)

    def run(reporter):
        project = load_project(d)
        reporter.log(f"inspecting {project.source.name}")
        contents = inspect_installer(project.source)["contents"]
        save_contents(project, contents)
        reporter.log(f"found {contents['inner']}: " + (", ".join(i["path"] for i in contents["items"]) or "no bundles"))
        return contents

    return ctx.jobs.submit("inspect", f"Inspect {name}", run, project=name).summary()


# -- watching for new versions (tracker.py) ---------------------------------------------------
#
# POST /updates/check            ask the update source of every project whose answer is due
# POST /projects/{n}/check       ask this project's source now
# PUT  /projects/{n}/updates     name the source in the recipe (or none), then ask it
#
# A check reads the vendor's feed and the project; it changes neither the recipe nor Intune, and
# needs no sign-in. Its answer is kept in the project's state file.

@router.post("/updates/check")
def check_updates(force: bool = False, ctx: WebContext = Depends(get_ctx)):
    from concurrent.futures import ThreadPoolExecutor
    todo = []
    if ctx.projects_dir.is_dir():
        for d in sorted(ctx.projects_dir.iterdir(), key=lambda p: p.name.lower()):
            if not (d / "recipe.yaml").is_file() or not NAME.match(d.name):
                continue
            try:
                project = load_project(d)
            except (PackagingError, OSError):
                continue
            if project.updates and (force or tracker.due(project)):
                todo.append((d.name, project))

    def one(item):
        name, project = item
        try:
            tracker.check(project)
            return name, (tracker.status(project) or {}).get("state")
        except (PackagingError, OSError) as exc:
            log.info("update check of %s failed: %s", name, exc)
            return name, "error"

    with ThreadPoolExecutor(max_workers=4) as pool:
        states = dict(pool.map(one, todo))
    return {"checked": sorted(states), "available": sorted(n for n, s in states.items() if s == "available")}


@router.post("/projects/{name}/check")
def check_project_updates(name: str, ctx: WebContext = Depends(get_ctx)):
    project = load_project(project_dir(ctx, name))
    tracker.check(project)
    return {"updates": tracker.status(project), "update": _update_badge(project)}


class UpdatesIn(BaseModel):
    sparkle: Optional[str] = None        # the feed to watch,
    cask: Optional[str] = None           # or the entry of the Homebrew cask catalogue; neither = stop watching


@router.put("/projects/{name}/updates")
def set_updates(name: str, body: UpdatesIn, ctx: WebContext = Depends(get_ctx)):
    from ..download import check_url
    from ..project import CASK_TOKEN
    from ..recipe_io import set_update_source
    d = project_dir(ctx, name)
    project = load_project(d)
    feed, token = (body.sparkle or "").strip(), (body.cask or "").strip()
    if feed and token:
        raise HTTPException(400, "name one update source, not two")
    if token and not CASK_TOKEN.match(token):
        raise HTTPException(400, f"not the name of a catalogue entry: {token!r}")
    kind, ref = ("cask", token) if token else ("sparkle", check_url(feed)) if feed else (None, None)
    _busy(ctx, name)
    project = set_update_source(project.recipe, kind, ref)
    if project.updates:
        tracker.check(project)
    log.info("project %s: %s", d, f"watches {kind} {ref}" if kind else "no update source any more")
    return get_project(name, ctx)


@router.get("/projects/{name}/casks")
def search_casks(name: str, request: Request, q: str = "", ctx: WebContext = Depends(get_ctx)):
    """Entries of the Homebrew cask catalogue that look like the project's app (and, with `q`, like
    what was typed). The catalogue is fetched at most once a day and kept next to the config file."""
    from .api_common import _config_path
    project = load_project(project_dir(ctx, name))
    terms = tracker.search_terms(project)
    catalogue = tracker.load_catalogue(_config_path(request).parent / "cache")
    q = q.strip()[:80]
    results = tracker.search_casks(catalogue["casks"], text=q, **terms)
    return {"q": q, "terms": terms, "results": results,
            "catalogue": {"at": catalogue.get("at"), "count": len(catalogue["casks"]), "stale": catalogue.get("stale"),
                          "home": tracker.CASK_HOME}}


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
            "publishingState", "lastModifiedDateTime", "createdDateTime", "fileName", "isAssigned", "roleScopeTagIds")
    return {k: app.get(k) for k in keys}


def _linked_projects(ctx: WebContext) -> Dict[str, str]:
    """Intune app id -> the project folder whose recipe names it."""
    linked: Dict[str, str] = {}
    if ctx.projects_dir.is_dir():
        for d in sorted(ctx.projects_dir.iterdir(), key=lambda p: p.name.lower(), reverse=True):
            if not NAME.match(d.name) or not (d / "recipe.yaml").is_file():
                continue
            try:
                p = load_project(d)
            except (PackagingError, OSError):
                continue
            if p.intune and p.intune.app_id:
                linked[p.intune.app_id.lower()] = d.name
    return linked


@router.get("/apps")
def list_apps(ctx: WebContext = Depends(get_ctx)):
    """macOS PKG apps in the tenant, with the local project linked to each (if any)."""
    from ..intune.macos import list_pkg_apps
    linked = _linked_projects(ctx)
    apps = list_pkg_apps(ctx.auth.graph())
    return sorted(({"id": a["id"], "displayName": a.get("displayName"), "publisher": a.get("publisher"),
                    "primaryBundleId": a.get("primaryBundleId"), "primaryBundleVersion": a.get("primaryBundleVersion"),
                    "fileName": a.get("fileName"), "lastModifiedDateTime": a.get("lastModifiedDateTime"),
                    "isAssigned": a.get("isAssigned"), "project": linked.get(a["id"].lower())} for a in apps),
                  key=lambda a: (a["displayName"] or "").lower())


# -- import from Intune (phase 2) -------------------------------------------------------------
#
# GET  /apps/{id}  what a project made from the app would hold, what it can't hold (warnings),
#                  and suggested project values
# POST /import     create the project: recipe linked to the app, Intune scripts, icon, state

def _app_snapshot(ctx: WebContext, app_id: str):
    from ..importer import load_app
    from ..intune.content import GUID
    if not GUID.match(app_id or ""):
        raise HTTPException(400, f"not an app id: {app_id!r}")
    return load_app(ctx.auth.graph(), app_id)


@router.get("/apps/{app_id}")
def app_preview(app_id: str, request: Request, ctx: WebContext = Depends(get_ctx)):
    import base64
    from ..importer import installer_placeholder, suggest
    from .api_common import effective_prefix

    snap = _app_snapshot(ctx, app_id)
    prefix = effective_prefix(request)
    suggested = suggest(snap, prefix)
    suggested["folder"] = _unique_folder(ctx, suggested["folder"])
    return {
        "id": snap.app_id, "displayName": snap.display_name, "publisher": snap.publisher,
        "description": snap.description, "minimumOS": snap.minimum_os,
        "ignoreVersionDetection": snap.ignore_version_detection,
        "primaryBundleId": snap.bundle_id, "primaryBundleVersion": snap.version, "fileName": snap.file_name,
        "publishingState": snap.publishing_state, "has_package": snap.content_version is not None,
        "scripts": {"pre": snap.pre_install_script is not None, "post": snap.post_install_script is not None},
        "icon": f"data:{snap.icon_type};base64,{base64.b64encode(snap.icon).decode()}" if snap.icon else None,
        "assignments": [{"intent": a.intent, "group": a.target, "exclude": a.exclude,
                         "name": snap.group_names.get(a.target)} for a in snap.assignments],
        "scope_tags": snap.scope_tags,
        "warnings": snap.warnings, "source": installer_placeholder(snap.file_name),
        "suggested": suggested, "prefix": prefix,
        "project": _linked_projects(ctx).get(snap.app_id.lower()), "portal_url": portal_url(snap.app_id),
    }


class ImportIn(BaseModel):
    app_id: str
    folder: str
    name: str
    identifier: str


@router.post("/import")
def import_app(body: ImportIn, ctx: WebContext = Depends(get_ctx)):
    """Create a project from an app in Intune. Nothing is changed in Intune."""
    from ..importer import create_project as import_create

    if not NAME.match(body.folder) or body.folder.startswith("."):
        raise HTTPException(400, "folder name: letters, digits, '.', '_', '-' and spaces only")
    d = ctx.projects_dir / body.folder
    if d.exists():
        raise HTTPException(409, f"a project folder named '{body.folder}' already exists")
    existing = _linked_projects(ctx).get(body.app_id.lower())
    if existing:
        raise HTTPException(409, f"this app already belongs to the project '{existing}'")
    snap = _app_snapshot(ctx, body.app_id)
    ctx.projects_dir.mkdir(parents=True, exist_ok=True)
    import_create(snap, d, name=body.name, identifier=body.identifier.strip())
    log.info("imported app %s as project %s", snap.app_id, d)
    return get_project(body.folder, ctx)


# -- editing (M3) ----------------------------------------------------------------------------

MAX_TEXT = 512 * 1024
UPLOAD_KINDS = {
    "file": ("files", None),
    "script": ("scripts", None),
    "icon": ("files", set(ICON_TYPES)),
    "source": ("source", {".dmg", ".pkg", ".mpkg", ".zip"}),
}


class SaveIn(BaseModel):
    recipe: dict                          # the full recipe as plain data
    scripts: Dict[str, str] = {}          # project-relative path under scripts/ -> new content
    expected_sha: Optional[str] = None    # yaml_sha from the detail; guards against concurrent edits


def _diff(name: str, before: str, after: str) -> dict:
    lines = [line.rstrip("\n") for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{name}", tofile=f"b/{name}", n=3)]
    return {"file": name, "changed": bool(lines), "new": before == "" and after != "", "lines": lines}


def _norm_script(content: str) -> str:
    content = content.replace("\r\n", "\n")
    return content if content.endswith("\n") or not content else content + "\n"


@contextlib.contextmanager
def _staged_scripts(paths: Dict[Path, str], only_missing: bool):
    """Write script contents; on exit (only_missing: always, else on error) restore what was there."""
    backups: Dict[Path, Optional[bytes]] = {}
    ok = False
    try:
        for path, content in paths.items():
            if only_missing and path.exists():
                continue
            backups[path] = path.read_bytes() if path.exists() else None
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            path.chmod(0o755)
        yield
        ok = True
    finally:
        if only_missing or not ok:
            for path, data in backups.items():
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(data)


@router.put("/projects/{name}")
def save_project(name: str, body: SaveIn, dry_run: bool = False, ctx: WebContext = Depends(get_ctx)):
    """Save recipe + scripts. With ?dry_run=true: return the diffs and validation result only."""
    d = project_dir(ctx, name)
    recipe = recipe_file(d)
    before = recipe.read_text()
    if body.expected_sha and body.expected_sha != _sha(before):
        raise HTTPException(409, "recipe.yaml was changed on disk since it was loaded: reload the project")
    scripts = {project_path(d, rel, "scripts"): _norm_script(c) for rel, c in body.scripts.items()}
    after = render_recipe(recipe, body.recipe)

    diffs = [_diff("recipe.yaml", before, after)]
    for path, content in scripts.items():
        old = path.read_text(errors="replace") if path.is_file() else ""
        diffs.append(_diff(str(path.relative_to(d)), old, content))
    changed = any(x["changed"] for x in diffs)

    if dry_run:
        error, warnings = None, []
        with _staged_scripts(scripts, only_missing=True):  # new scripts must exist to validate
            try:
                validate_text(recipe, after)
            except PackagingError as exc:
                error = str(exc)
        # Valid, but worth a look before saving: the recipe may point at an installer that isn't there.
        source = str(body.recipe.get("source") or "").strip()
        if source and not (Path(source).expanduser() if source.startswith(("/", "~")) else d / source).exists():
            warnings.append(f"installer not found: {source}. The recipe can be saved, but Build needs the file.")
        return {"valid": error is None, "error": error, "warnings": warnings, "changed": changed, "diffs": diffs}

    _busy(ctx, name)
    if changed:
        changed_scripts = {p: c for p, c in scripts.items() if not p.is_file() or p.read_text(errors="replace") != c}
        with _staged_scripts(changed_scripts, only_missing=False):
            write_text_validated(recipe, after)
        log.info("saved %s (%d script(s))", recipe, len(changed_scripts))
    return get_project(name, ctx)


@router.post("/projects/{name}/upload")
def upload_file(name: str, kind: str, file: UploadFile = File(...), overwrite: bool = False,
                ctx: WebContext = Depends(get_ctx)):
    """Store an uploaded file in the project: kind = file | script | icon | source."""
    d = project_dir(ctx, name)
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"unknown upload kind: {kind}")
    folder, suffixes = UPLOAD_KINDS[kind]
    filename = Path(file.filename or "").name
    if not filename or filename.startswith("."):
        raise HTTPException(400, f"invalid file name: {file.filename!r}")
    if suffixes and Path(filename).suffix.lower() not in suffixes:
        raise HTTPException(400, f"{kind} must be one of {', '.join(sorted(suffixes))}")
    target = project_path(d, f"{folder}/{filename}", folder)
    existed = target.exists()
    if existed and not overwrite:
        raise HTTPException(409, f"{folder}/{filename} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".upload-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            shutil.copyfileobj(file.file, fh, 1024 * 1024)
        os.chmod(tmp, 0o755 if kind == "script" else 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"rel": f"{folder}/{filename}", "path": str(target), "size": target.stat().st_size, "replaced": existed}


@router.get("/projects/{name}/file")
def read_text_file(name: str, rel: str, ctx: WebContext = Depends(get_ctx)):
    """Text content of a file inside the project (script editor)."""
    path = project_path(project_dir(ctx, name), rel)
    if not path.is_file():
        raise HTTPException(404, f"not found: {rel}")
    if path.stat().st_size > MAX_TEXT:
        raise HTTPException(413, "file too large to edit here")
    return {"rel": rel, "path": str(path), "content": path.read_text(errors="replace")}


@router.get("/projects/{name}/raw")
def read_image(name: str, rel: str, ctx: WebContext = Depends(get_ctx)):
    """An image inside the project (icon preview before saving)."""
    path = project_path(project_dir(ctx, name), rel)
    media = ICON_TYPES.get(path.suffix.lower())
    if media is None or not path.is_file():
        raise HTTPException(404, f"not an image: {rel}")
    return FileResponse(path, media_type=media, headers={"Cache-Control": "no-cache"})


# -- new-package wizard (M4) --------------------------------------------------------------------
#
# 1. installer: a path on this Mac, or an upload into <projects>/.incoming/<id>/ (no project yet)
# 2. POST /inspect -> job: open the installer, suggest name/identifier/..., extract the icon
# 3. POST /projects -> create the folder + recipe; an uploaded installer moves into source/

INCOMING = ".incoming"
CONTENTS_FILE = "contents.json"
DOWNLOAD_FILE = "download.json"      # the record of the download, when the installer came from a link
SOURCE_FILE = "source-path"          # the installer an inspection was for, when it was not uploaded
INCOMING_ID = re.compile(r"^[0-9a-f]{16}$")
INCOMING_MAX_AGE = 24 * 3600
INSTALLER_SUFFIXES = {".dmg", ".pkg", ".mpkg", ".app", ".zip"}
UPLOAD_SUFFIXES = {".dmg", ".pkg", ".mpkg", ".zip"}      # an .app is a folder: it is chosen on this Mac, or zipped


def _incoming_root(ctx: WebContext) -> Path:
    return ctx.projects_dir / INCOMING


def _incoming_dir(ctx: WebContext, incoming_id: str) -> Path:
    if not INCOMING_ID.match(incoming_id or ""):
        raise HTTPException(400, "invalid upload id")
    d = _incoming_root(ctx) / incoming_id
    if not d.is_dir():
        raise HTTPException(404, "upload not found (expired?): choose the installer again")
    return d


def _new_incoming(ctx: WebContext) -> Path:
    import secrets
    import time
    root = _incoming_root(ctx)
    root.mkdir(parents=True, exist_ok=True)
    for old in root.iterdir():  # housekeeping: abandoned wizard runs
        try:
            if old.is_dir() and time.time() - old.stat().st_mtime > INCOMING_MAX_AGE:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    d = root / secrets.token_hex(8)
    d.mkdir()
    return d


def _incoming_installer(d: Path) -> Optional[Path]:
    found = [p for p in d.iterdir() if p.suffix.lower() in INSTALLER_SUFFIXES and not p.name.startswith(".")]
    return found[0] if found else None


@router.post("/incoming")
def upload_incoming(file: UploadFile = File(...), ctx: WebContext = Depends(get_ctx)):
    """Upload an installer for a project that doesn't exist yet."""
    filename = Path(file.filename or "").name
    if not filename or filename.startswith(".") or Path(filename).suffix.lower() not in UPLOAD_SUFFIXES:
        raise HTTPException(400, "upload a .dmg, .pkg or .zip (for an .app, use Choose… instead, or zip it)")
    d = _new_incoming(ctx)
    target = d / filename
    with target.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, 1024 * 1024)
    return {"id": d.name, "name": filename, "path": str(target), "size": target.stat().st_size}


class InspectIn(BaseModel):
    path: Optional[str] = None           # installer on this Mac
    incoming_id: Optional[str] = None    # or an uploaded installer
    url: Optional[str] = None            # or a link to download it from (it then counts as uploaded)


def _incoming_download(incoming: Optional[Path]) -> Optional[dict]:
    """The download record of an installer that was fetched from a link, else None."""
    if incoming is None:
        return None
    try:
        record = json.loads((incoming / DOWNLOAD_FILE).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("url") else None


def _unique_folder(ctx: WebContext, folder: str) -> str:
    candidate, n = folder, 2
    while (ctx.projects_dir / candidate).exists():
        candidate, n = f"{folder}-{n}", n + 1
    return candidate


@router.post("/inspect")
def inspect(body: InspectIn, request: Request, ctx: WebContext = Depends(get_ctx)):
    from ..download import check_url, host_of
    from ..scaffold import inspect_installer
    from .api_common import effective_prefix, path_allowed

    url = None
    if body.incoming_id:
        d = _incoming_dir(ctx, body.incoming_id)
        source = _incoming_installer(d)
        if source is None:
            raise HTTPException(404, "uploaded installer not found")
    elif body.url:
        url, source = check_url(body.url), None      # refused here, before a job is made for it
        d = _new_incoming(ctx)
    elif body.path:
        source = Path(body.path).expanduser().resolve()
        if not path_allowed(request, source):
            raise HTTPException(403, "only installers in your home folder or /Volumes can be used")
        if source.suffix.lower() not in INSTALLER_SUFFIXES:
            raise HTTPException(400, "choose a .dmg, .pkg, .app or .zip")
        if not source.exists():
            raise HTTPException(404, f"not found: {source}")
        d = _new_incoming(ctx)  # holds the extracted icon until the project is created
    else:
        raise HTTPException(400, "path, incoming_id or url is required")
    prefix = effective_prefix(request)

    def run(reporter):
        nonlocal source
        record = _incoming_download(d)
        if url:
            from ..download import fetch
            try:
                got = fetch(url, d, reporter)
            except BaseException:
                shutil.rmtree(d, ignore_errors=True)
                raise
            source, record = got.path, got.record()
            (d / DOWNLOAD_FILE).write_text(json.dumps(record))
        reporter.log(f"inspecting {source.name}")
        info = inspect_installer(source, prefix, icon_out=d / "icon.png")
        info["suggested"]["folder"] = _unique_folder(ctx, info["suggested"]["folder"])
        info["incoming_id"] = d.name
        info["uploaded"] = bool(body.incoming_id or url)       # the file is in .incoming and moves into the project
        info["download"] = record
        info["signer"] = info["contents"].get("signer")
        info["feed"] = info["contents"].get("feed") or None       # the app's own update feed, if it names one
        info["icon_url"] = f"/api/macos/incoming/{d.name}/icon" if info.pop("icon") else None
        info["prefix"] = prefix
        (d / CONTENTS_FILE).write_text(json.dumps(info.pop("contents")))   # for the project made from it
        if not info["uploaded"]:
            (d / SOURCE_FILE).write_text(str(source))
        apps = info["apps"]
        reporter.log(f"found {info['inner']}: " + (f"{apps[0]['bundle_id']} {apps[0]['version']}" if apps
                                                     else f"pkg {info['pkg_identifier']} {info['pkg_version']}"))
        return info

    title = f"Download from {host_of(url)}" if url else f"Inspect {source.name}"
    return ctx.jobs.submit("inspect", title, run).summary()


@router.get("/incoming/{incoming_id}/icon")
def incoming_icon(incoming_id: str, ctx: WebContext = Depends(get_ctx)):
    icon = _incoming_dir(ctx, incoming_id) / "icon.png"
    if not icon.is_file():
        raise HTTPException(404, "no icon")
    return FileResponse(icon, media_type="image/png", headers={"Cache-Control": "no-cache"})


class CreateIn(BaseModel):
    folder: str
    name: str
    identifier: str
    publisher: str = "Unknown"
    display_name: Optional[str] = None
    description: Optional[str] = None
    version: Optional[str] = None        # detected version (only used in the template comment)
    source_path: Optional[str] = None    # installer on this Mac ...
    incoming_id: Optional[str] = None    # ... and/or the inspect/upload id (uploaded installer, icon)
    copy_source: bool = False            # copy a path source into the project's source/ folder
    watch_feed: bool = True              # the update feed the inspection found goes into the recipe


@router.post("/projects")
def create_project(body: CreateIn, request: Request, ctx: WebContext = Depends(get_ctx)):
    from ..scaffold import create_project as scaffold_create
    from .api_common import path_allowed

    if not NAME.match(body.folder) or body.folder.startswith("."):
        raise HTTPException(400, "folder name: letters, digits, '.', '_', '-' and spaces only")
    d = ctx.projects_dir / body.folder
    if d.exists():
        raise HTTPException(409, f"a project folder named '{body.folder}' already exists")
    incoming = _incoming_dir(ctx, body.incoming_id) if body.incoming_id else None
    uploaded = _incoming_installer(incoming) if incoming else None
    download = _incoming_download(incoming) if uploaded is not None else None

    if uploaded is not None:
        src_path, move = uploaded, True
    elif body.source_path:
        src_path, move = Path(body.source_path).expanduser().resolve(), False
        if not path_allowed(request, src_path) or not src_path.exists():
            raise HTTPException(400, f"installer not found or not allowed: {src_path}")
    else:
        raise HTTPException(400, "an installer is required")

    contents = None
    if incoming and (incoming / CONTENTS_FILE).is_file():      # the inspection already looked inside
        try:
            contents = json.loads((incoming / CONTENTS_FILE).read_text())
        except (OSError, ValueError):
            contents = None
    feed = (contents or {}).get("feed") if body.watch_feed else None

    ctx.projects_dir.mkdir(parents=True, exist_ok=True)
    d.mkdir()
    try:
        if move or body.copy_source:
            (d / "source").mkdir()
            target = d / "source" / src_path.name
            if move:
                shutil.move(str(src_path), str(target))
            elif src_path.is_dir():
                shutil.copytree(src_path, target, symlinks=True)
            else:
                shutil.copy2(src_path, target)
            recipe_source = f"source/{src_path.name}"
        else:
            recipe_source = str(src_path)
        project = scaffold_create(d, name=body.name, source=recipe_source, identifier=body.identifier.strip(),
                                  version=body.version or "1.0", publisher=body.publisher.strip() or "Unknown",
                                  display_name=(body.display_name or "").strip() or None,
                                  description=(body.description or "").strip() or None,
                                  download_url=download["url"] if download else None, feed_url=feed or None)
        if download:
            try:
                save_download(project, download)
            except OSError:
                pass
        if incoming and (incoming / "icon.png").is_file():  # where the builder puts the extracted icon
            (d / "dist").mkdir(exist_ok=True)
            shutil.copy2(incoming / "icon.png", d / "dist" / f"{_safe(project.name)}.png")
        if contents:
            try:
                save_contents(project, contents)
            except OSError:
                pass
    except BaseException:
        if move and (d / "source" / src_path.name).exists():  # give the upload back before cleaning up
            shutil.move(str(d / "source" / src_path.name), str(src_path))
        shutil.rmtree(d, ignore_errors=True)
        raise
    if incoming:
        shutil.rmtree(incoming, ignore_errors=True)
    log.info("created project %s", d)
    return get_project(body.folder, ctx)


# -- Update…: a new installer for an existing project (phase 2) -------------------------------------
#
# The installer is chosen and inspected as in the wizard (POST /incoming, POST /inspect), then:
# POST /projects/{n}/update?dry_run=true   the new installer against what the project has now
# POST /projects/{n}/update                the recipe points at it; Publish does the rest

class UpdateIn(BaseModel):
    incoming_id: str                     # from POST /inspect
    copy_source: bool = False            # an installer chosen on this Mac: copy it into the project
    remove_old: bool = False             # delete the previous installer, if it is inside the project
    watch_feed: bool = False             # the update feed the new installer names goes into the recipe


def _rel_inside(path: Path, d: Path) -> Optional[str]:
    """`path` relative to the project folder `d`, None if it is somewhere else."""
    try:
        return str(path.resolve().relative_to(d.resolve()))
    except (OSError, ValueError):
        return None


@router.post("/projects/{name}/update")
def update_project(name: str, body: UpdateIn, request: Request, dry_run: bool = False,
                   ctx: WebContext = Depends(get_ctx)):
    from ..update import apply_update, check_update
    from .api_common import path_allowed

    d = project_dir(ctx, name)
    project = load_project(d)
    incoming = _incoming_dir(ctx, body.incoming_id)
    uploaded = _incoming_installer(incoming)
    try:
        contents = json.loads((incoming / CONTENTS_FILE).read_text())
        installer = uploaded or Path((incoming / SOURCE_FILE).read_text())
    except (OSError, ValueError):
        raise HTTPException(400, "the installer has not been inspected yet: choose it again")
    if uploaded is None and (not path_allowed(request, installer) or not installer.exists()):
        raise HTTPException(400, f"installer not found or not allowed: {installer}")

    old = project.source
    same_file = old.exists() and installer.exists() and old.resolve() == installer.resolve()
    download = _incoming_download(incoming) if uploaded is not None else None
    if dry_run:
        check = check_update(project, contents, installer.name, download=download)
        if same_file:
            check.warnings.insert(0, "this is the installer the project already uses")
        replaces = uploaded is not None and (d / "source" / installer.name).exists()
        from ..update import found_by_check
        return {**check.to_dict(), "uploaded": uploaded is not None, "source": str(installer),
                "download": download,
                # the link of one version, found by an update check, is not kept as the recipe's link
                "keeps_link": bool(download) and not found_by_check(project, download),
                "icon_url": f"/api/macos/incoming/{incoming.name}/icon" if (incoming / "icon.png").is_file() else None,
                # as the project keeps its installer so far: inside the folder, or by reference
                "copy_default": _rel_inside(old, d) is not None,
                "replaces": replaces,
                "old_source": {"name": old.name, "exists": old.exists(), "rel": _rel_inside(old, d)}}

    _busy(ctx, name)
    if same_file:
        raise PackagingError("this is the installer the project already uses")
    apply_update(project, installer, copy=body.copy_source and uploaded is None, move=uploaded is not None,
                 contents=contents, remove_old=body.remove_old, download=download, watch_feed=body.watch_feed)
    project = load_project(d)
    if (incoming / "icon.png").is_file():            # where the builder puts the extracted icon
        (d / "dist").mkdir(exist_ok=True)
        shutil.copy2(incoming / "icon.png", d / "dist" / f"{_safe(project.name)}.png")
    shutil.rmtree(incoming, ignore_errors=True)
    log.info("project %s: installer is now %s", d, project.source)
    return get_project(name, ctx)
