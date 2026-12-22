"""Publish a built pkg to Intune as a "macOS app (PKG)" (Graph type macOSPkgApp).

Create:  POST mobileApps → upload content (content.py) → assign
Update:  upload content → PATCH metadata + detection info → assign
         (content first: a metadata PATCH right before contentVersions triggers 412s)
"""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Callable, Optional, Tuple

from ..builder import BuildResult
from ..events import ProgressLike, as_reporter
from ..project import ICON_TYPES, IntuneSettings
from ..util import PackagingError
from .content import APPS, GUID, assign, upload_content
from .graph import GraphClient, GraphError
from .scopetags import check_scope_tags

CAST = "microsoft.graph.macOSPkgApp"
SCRIPT_KEYS = ("preInstallScript", "postInstallScript")


class AppUnavailable(PackagingError):
    """The app id names nothing in Intune that can be updated as a macOS PKG app."""


def _b64file(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode()


def _min_os(version: str) -> dict:
    parts = version.split(".")
    major = parts[0]
    minor = parts[1] if len(parts) > 1 else "0"
    key = f"v{major}_{minor}"
    return {"@odata.type": "#microsoft.graph.macOSMinimumOperatingSystem", key: True}


def metadata_body(settings: IntuneSettings, icon: Optional[Path] = None) -> dict:
    """App properties that can change without uploading new content."""
    body = {
        "@odata.type": f"#{CAST}",
        "displayName": settings.display_name,
        "description": settings.description,
        "publisher": settings.publisher,
        "developer": settings.developer,
        "owner": settings.owner,
        "notes": settings.notes,
        "informationUrl": settings.information_url or None,
        "privacyInformationUrl": settings.privacy_url or None,
        "ignoreVersionDetection": settings.ignore_version_detection,
        "minimumSupportedOperatingSystem": _min_os(settings.minimum_os),
    }
    # A script the recipe doesn't have is sent as null, which removes it from the app (an empty
    # scriptContent would leave an empty script there; tried against the tenant, 2026-12-20).
    for field, script in (("preInstallScript", settings.pre_install_script),
                          ("postInstallScript", settings.post_install_script)):
        body[field] = {"@odata.type": "#microsoft.graph.macOSAppScript", "scriptContent": _b64file(script)} \
            if script else None
    icon = settings.icon or icon
    if icon and Path(icon).is_file():
        body["largeIcon"] = {"@odata.type": "#microsoft.graph.mimeContent",
                             "type": ICON_TYPES.get(Path(icon).suffix.lower(), "image/png"),
                             "value": _b64file(Path(icon))}
    return body


def detection_body(build: BuildResult) -> dict:
    """Properties tied to the uploaded package."""
    if build.bundles:
        included = [{"@odata.type": "#microsoft.graph.macOSIncludedApp",
                     "bundleId": b.bundle_id, "bundleVersion": b.version} for b in build.bundles]
        primary_id, primary_ver = build.bundles[0].bundle_id, build.bundles[0].version
    else:
        # No .app in the payload (e.g. config-only pkg): fall back to the package
        # identifier. Validate detection behaviour for this case in the test tenant.
        primary_id, primary_ver = build.pkg_identifier, build.version
        included = [{"@odata.type": "#microsoft.graph.macOSIncludedApp",
                     "bundleId": primary_id, "bundleVersion": primary_ver}]
    return {
        "fileName": build.pkg_path.name,
        "primaryBundleId": primary_id,
        "primaryBundleVersion": primary_ver,
        "includedApps": included,
    }


def scope_tags_body(graph: GraphClient, settings: IntuneSettings) -> dict:
    """The scope tags, by id. Nothing for a recipe without any: the app then keeps the tags it has."""
    if not settings.scope_tags:
        return {}
    check = check_scope_tags(graph, settings.scope_tags)
    if check.errors:
        raise PackagingError("\n".join(check.errors))
    return {"roleScopeTagIds": check.ids}


def app_body(settings: IntuneSettings, build: BuildResult) -> dict:
    return {**metadata_body(settings, build.icon_png), **detection_body(build)}


def publish(graph: GraphClient, settings: IntuneSettings, build: BuildResult,
            progress: ProgressLike = None,
            on_created: Optional[Callable[[str], None]] = None,
            on_uploaded: Optional[Callable[[str, str], None]] = None) -> Tuple[str, str]:
    """Create the app, or upload a new package to settings.app_id. Returns (app_id, content_version).

    on_created(app_id) runs right after a new app exists, on_uploaded(app_id, cv_id) right
    after the package is committed: callers persist those immediately, so a failure in a
    later step (e.g. assignments) never leaves an app in Intune that the recipe doesn't know.
    """
    reporter = as_reporter(progress)
    tags = scope_tags_body(graph, settings)
    if settings.app_id:
        app_id = settings.app_id
        reporter.log(f"uploading new package to existing app {app_id}")
        # Content first: a metadata PATCH right before contentVersions triggers 412s.
        cv_id = upload_content(graph, app_id, build.pkg_path, CAST, reporter)
        graph.patch(f"{APPS}/{app_id}", {**app_body(settings, build), **tags})
        reporter.log("metadata and detection info updated")
    else:
        # A new app has no scripts to remove: leave the empty ones out, as before.
        body = {k: v for k, v in app_body(settings, build).items() if not (k in SCRIPT_KEYS and v is None)}
        app = graph.post(APPS, {**body, **tags})
        app_id = app["id"]
        reporter.log(f"created app {app_id} ({settings.display_name})")
        if on_created:
            on_created(app_id)
        cv_id = upload_content(graph, app_id, build.pkg_path, CAST, reporter)
    if on_uploaded:
        on_uploaded(app_id, cv_id)
    assign(graph, app_id, settings.assignments, reporter, existing=bool(settings.app_id))
    return app_id, cv_id


def update_metadata(graph: GraphClient, settings: IntuneSettings, progress: ProgressLike = None) -> None:
    """Update metadata, Intune scripts and assignments of settings.app_id without new content.

    Intune refuses this for an app that has no committed package yet (PublishingState is not
    'Published'); workflow.publish_project only comes here for an app with an upload on record.
    """
    reporter = as_reporter(progress)
    graph.patch(f"{APPS}/{settings.app_id}", {**metadata_body(settings), **scope_tags_body(graph, settings)})
    reporter.log(f"metadata updated on {settings.app_id}")
    assign(graph, settings.app_id, settings.assignments, reporter)


def list_pkg_apps(graph: GraphClient) -> list:
    """The tenant's macOS PKG apps. Note: `largeIcon` is always null in a list answer."""
    return graph.get_all(f"{APPS}?$filter=isof('{CAST}')")


def get_app(graph: GraphClient, app_id: str) -> dict:
    """One macOS PKG app as Intune has it (icon and scripts included), its assignments under "assignments"."""
    try:
        app = graph.get(f"{APPS}/{app_id}")
    except GraphError as exc:
        if exc.status == 404:
            raise AppUnavailable(f"no app with the id {app_id} in Intune") from exc
        raise
    kind = str(app.get("@odata.type", "")).rsplit(".", 1)[-1]
    if kind != CAST.rsplit(".", 1)[-1]:
        raise AppUnavailable(f"'{app.get('displayName')}' is a {kind or 'different kind of app'}, not a macOS app "
                             "(PKG): only macOSPkgApp can be imported and updated")
    app["assignments"] = graph.get_all(f"{APPS}/{app_id}/assignments")
    return app


def delete_app(graph: GraphClient, app_id: str) -> Optional[str]:
    """Delete a macOS PKG app, its packages and its assignments. Returns its name, None if it was gone already.

    The app is read first: an id that names another kind of app (a typo in a recipe) is refused."""
    try:
        name = get_app(graph, app_id).get("displayName") or app_id
        graph.delete(f"{APPS}/{app_id}")
    except AppUnavailable as exc:
        if isinstance(exc.__cause__, GraphError):       # 404: nothing there
            return None
        raise
    except GraphError as exc:
        if exc.status == 404:                           # deleted by somebody else in between
            return None
        raise
    return name


def find_app(graph: GraphClient, ref: str) -> str:
    """The id of a macOS PKG app, given its id or its (unique) display name."""
    ref = ref.strip()
    if GUID.match(ref):
        return ref
    matches = [a for a in list_pkg_apps(graph) if str(a.get("displayName", "")).casefold() == ref.casefold()]
    if len(matches) != 1:
        found = "no macOS PKG app" if not matches else f"{len(matches)} macOS PKG apps"
        raise PackagingError(f"{found} named '{ref}' in Intune: use the app id (macpackager apps)")
    return matches[0]["id"]
