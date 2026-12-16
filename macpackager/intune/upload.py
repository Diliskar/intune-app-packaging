"""Publish a built pkg to Intune as a "macOS app (PKG)" (Graph type macOSPkgApp).

Flow (same for create and update; update just skips step 1):
  1. POST   mobileApps                                   create app metadata
  2. POST   .../contentVersions                          new content version
  3. POST   .../contentVersions/{v}/files                announce file + sizes
  4. poll   until uploadState == azureStorageUriRequestSuccess
  5. PUT    blocks + block list to the Azure SAS URI     (encrypted file)
  6. POST   .../files/{f}/commit                         with fileEncryptionInfo
  7. poll   until uploadState == commitFileSuccess
  8. PATCH  mobileApps/{id} committedContentVersion = v
  9. POST   mobileApps/{id}/assign                       (replaces assignments)
"""
from __future__ import annotations

import base64
import re
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from urllib.parse import quote

import requests

from ..builder import BuildResult
from ..project import ICON_TYPES, Assignment, IntuneSettings
from ..util import PackagingError, log
from ..progress import ProgressBar
from .encrypt import encrypt_file
from .graph import GraphClient, GraphError

APPS = "/deviceAppManagement/mobileApps"
CAST = "microsoft.graph.macOSPkgApp"
BLOCK_SIZE = 6 * 1024 * 1024
SAS_RENEW_AFTER = 7 * 60  # SAS URIs are short-lived; renew well before expiry
GUID = re.compile(r"^[0-9a-fA-F-]{36}$")

Progress = Callable[[str], None]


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
    for field, script in (("preInstallScript", settings.pre_install_script),
                          ("postInstallScript", settings.post_install_script)):
        if script:
            body[field] = {"@odata.type": "#microsoft.graph.macOSAppScript", "scriptContent": _b64file(script)}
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


def app_body(settings: IntuneSettings, build: BuildResult) -> dict:
    return {**metadata_body(settings, build.icon_png), **detection_body(build)}


def _wait_for(graph: GraphClient, file_url: str, stage: str, timeout: int = 600) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        f = graph.get(file_url)
        state = f.get("uploadState", "")
        if state == f"{stage}Success":
            return f
        if state.endswith("Failed") or state.endswith("TimedOut"):
            raise PackagingError(f"Intune file processing failed in state {state}")
        time.sleep(3)
    raise PackagingError(f"timed out waiting for {stage}Success")


def _upload_blob(graph: GraphClient, file_url: str, sas_uri: str, path: Path, progress: Progress) -> None:
    size = path.stat().st_size
    total = (size + BLOCK_SIZE - 1) // BLOCK_SIZE
    block_ids: List[str] = []
    sas_time = time.time()
    with path.open("rb") as fh, ProgressBar("uploading ", size) as bar:
        for i in range(total):
            if time.time() - sas_time > SAS_RENEW_AFTER:
                progress("renewing upload URL")
                graph.post(f"{file_url}/renewUpload", {})
                sas_uri = _wait_for(graph, file_url, "azureStorageUriRenewal")["azureStorageUri"]
                sas_time = time.time()
            chunk = fh.read(BLOCK_SIZE)
            block_id = base64.b64encode(f"{i:06d}".encode()).decode()
            for attempt in range(3):
                r = requests.put(f"{sas_uri}&comp=block&blockid={quote(block_id)}", data=chunk,
                                 headers={"x-ms-blob-type": "BlockBlob"}, timeout=300)
                if r.ok:
                    break
                if attempt == 2:
                    raise PackagingError(f"block upload failed: {r.status_code} {r.text[:300]}")
                time.sleep(2 ** attempt)
            block_ids.append(block_id)
            bar.advance(len(chunk))

    xml = '<?xml version="1.0" encoding="utf-8"?><BlockList>' + \
        "".join(f"<Latest>{b}</Latest>" for b in block_ids) + "</BlockList>"
    r = requests.put(f"{sas_uri}&comp=blocklist", data=xml.encode(),
                     headers={"Content-Type": "application/xml"}, timeout=120)
    if not r.ok:
        raise PackagingError(f"block list commit failed: {r.status_code} {r.text[:300]}")


def upload_content(graph: GraphClient, app_id: str, pkg: Path, progress: Progress = log.info) -> str:
    """Upload pkg as a new content version of app_id and commit it. Returns the version id."""
    base = f"{APPS}/{app_id}/{CAST}"
    # Intune answers 412 ConditionNotMet while the app is still processing a
    # recent change (e.g. a metadata PATCH); it clears after a short wait.
    for attempt in range(8):
        try:
            cv = graph.post(f"{base}/contentVersions", {})
            break
        except GraphError as exc:
            if exc.status != 412 or attempt == 7:
                raise
            progress("app is busy in Intune (412), retrying in 15s")
            time.sleep(15)
    cv_id = cv["id"]
    progress(f"content version {cv_id}")

    with tempfile.TemporaryDirectory(prefix="macpkg-enc-") as tmp:
        with ProgressBar("encrypting", pkg.stat().st_size) as bar:
            enc = encrypt_file(pkg, Path(tmp) / (pkg.name + ".bin"), on_progress=bar.advance)
        f = graph.post(f"{base}/contentVersions/{cv_id}/files", {
            "@odata.type": "#microsoft.graph.mobileAppContentFile",
            "name": pkg.name,
            "size": enc.size,
            "sizeEncrypted": enc.size_encrypted,
            "manifest": None,
            "isDependency": False,
        })
        file_url = f"{base}/contentVersions/{cv_id}/files/{f['id']}"
        f = _wait_for(graph, file_url, "azureStorageUriRequest")
        _upload_blob(graph, file_url, f["azureStorageUri"], enc.encrypted_path, progress)

    progress("committing file")
    graph.post(f"{file_url}/commit", {"fileEncryptionInfo": enc.file_encryption_info})
    _wait_for(graph, file_url, "commitFile")
    graph.patch(f"{APPS}/{app_id}", {"@odata.type": f"#{CAST}", "committedContentVersion": cv_id})
    progress("content committed")
    return cv_id


def _resolve_group(graph: GraphClient, name_or_id: str) -> str:
    if GUID.match(name_or_id):
        return name_or_id
    safe = name_or_id.replace("'", "''")
    groups = graph.get(f"/groups?$filter=displayName eq '{quote(safe)}'&$select=id,displayName")["value"]
    if len(groups) != 1:
        raise PackagingError(f"group '{name_or_id}' matched {len(groups)} groups; use the object id")
    return groups[0]["id"]


def assignment_body(graph: GraphClient, assignments: List[Assignment]) -> dict:
    items = []
    for a in assignments:
        if a.target == "allDevices":
            target = {"@odata.type": "#microsoft.graph.allDevicesAssignmentTarget"}
        elif a.target == "allUsers":
            target = {"@odata.type": "#microsoft.graph.allLicensedUsersAssignmentTarget"}
        else:
            kind = "exclusionGroupAssignmentTarget" if a.exclude else "groupAssignmentTarget"
            target = {"@odata.type": f"#microsoft.graph.{kind}", "groupId": _resolve_group(graph, a.target)}
        items.append({"@odata.type": "#microsoft.graph.mobileAppAssignment",
                      "intent": a.intent, "target": target, "settings": None})
    return {"mobileAppAssignments": items}


def _assign(graph: GraphClient, app_id: str, settings: IntuneSettings, progress: Progress) -> None:
    if settings.assignments:
        graph.post(f"{APPS}/{app_id}/assign", assignment_body(graph, settings.assignments))
        progress(f"set {len(settings.assignments)} assignment(s)")


def publish(graph: GraphClient, settings: IntuneSettings, build: BuildResult,
            progress: Progress = log.info) -> Tuple[str, str]:
    """Create the app, or upload a new package to settings.app_id. Returns (app_id, content_version)."""
    if settings.app_id:
        app_id = settings.app_id
        progress(f"uploading new package to existing app {app_id}")
        # Content first: a metadata PATCH right before contentVersions triggers 412s.
        cv_id = upload_content(graph, app_id, build.pkg_path, progress)
        graph.patch(f"{APPS}/{app_id}", app_body(settings, build))
        progress("metadata and detection info updated")
    else:
        app = graph.post(APPS, app_body(settings, build))
        app_id = app["id"]
        progress(f"created app {app_id} ({settings.display_name})")
        cv_id = upload_content(graph, app_id, build.pkg_path, progress)
    _assign(graph, app_id, settings, progress)
    return app_id, cv_id


def update_metadata(graph: GraphClient, settings: IntuneSettings, progress: Progress = log.info) -> None:
    """Update metadata, Intune scripts and assignments of settings.app_id without new content."""
    graph.patch(f"{APPS}/{settings.app_id}", metadata_body(settings))
    progress(f"metadata updated on {settings.app_id}")
    _assign(graph, settings.app_id, settings, progress)


def list_pkg_apps(graph: GraphClient) -> list:
    return graph.get_all(
        f"{APPS}?$filter=isof('{CAST}')"
    )
