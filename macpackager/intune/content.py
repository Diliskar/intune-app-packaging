"""Platform-neutral Intune plumbing: app content upload, assignments, group lookup.

The content flow is the same for every app type that carries an encrypted file
(macOSPkgApp now, win32LobApp later); only the Graph cast differs:

  1. POST   mobileApps/{id}/{cast}/contentVersions       new content version
  2. POST   .../contentVersions/{v}/files                announce file + sizes
  3. poll   until uploadState == azureStorageUriRequestSuccess
  4. PUT    blocks + block list to the Azure SAS URI     (encrypted file)
  5. POST   .../files/{f}/commit                         with fileEncryptionInfo
  6. poll   until uploadState == commitFileSuccess
  7. PATCH  mobileApps/{id} committedContentVersion = v
"""
from __future__ import annotations

import base64
import re
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

import requests

from ..events import ProgressLike, Reporter, as_reporter
from ..project import Assignment
from ..util import PackagingError
from .encrypt import encrypt_file
from .graph import GraphClient, GraphError, network_reason

APPS = "/deviceAppManagement/mobileApps"
BLOCK_SIZE = 6 * 1024 * 1024
SAS_RENEW_AFTER = 7 * 60  # SAS URIs are short-lived; renew well before expiry
PUT_ATTEMPTS = 5
GUID = re.compile(r"^[0-9a-fA-F-]{36}$")
SPECIAL_TARGETS = ("allDevices", "allUsers")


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


def _put(url: str, data: bytes, headers: dict, timeout: int, what: str, reporter: Reporter) -> None:
    """PUT to Azure storage; a failed or interrupted request is repeated, so a dropped
    connection doesn't throw away a long upload. The URL carries the upload signature
    and is kept out of every message."""
    for attempt in range(PUT_ATTEMPTS):
        try:
            r = requests.put(url, data=data, headers=headers, timeout=timeout)
            if r.ok:
                return
            problem = f"{r.status_code} {r.text[:300]}"
        except requests.RequestException as exc:
            problem = network_reason(exc)
        if attempt == PUT_ATTEMPTS - 1:
            raise PackagingError(f"{what} failed: {problem}")
        wait = min(2 ** attempt, 30)
        reporter.warn(f"{what} failed ({problem}): trying again in {wait}s")
        time.sleep(wait)


def _upload_blob(graph: GraphClient, file_url: str, sas_uri: str, path: Path, reporter: Reporter) -> None:
    size = path.stat().st_size
    total = (size + BLOCK_SIZE - 1) // BLOCK_SIZE
    block_ids: List[str] = []
    sas_time = time.time()
    with path.open("rb") as fh, reporter.task("uploading", size) as task:
        for i in range(total):
            if time.time() - sas_time > SAS_RENEW_AFTER:
                reporter.log("renewing upload URL")
                graph.post(f"{file_url}/renewUpload", {})
                sas_uri = _wait_for(graph, file_url, "azureStorageUriRenewal")["azureStorageUri"]
                sas_time = time.time()
            chunk = fh.read(BLOCK_SIZE)
            block_id = base64.b64encode(f"{i:06d}".encode()).decode()
            _put(f"{sas_uri}&comp=block&blockid={quote(block_id)}", chunk, {"x-ms-blob-type": "BlockBlob"}, 300,
                 f"upload of block {i + 1} of {total}", reporter)
            block_ids.append(block_id)
            task.advance(len(chunk))

    xml = '<?xml version="1.0" encoding="utf-8"?><BlockList>' + \
        "".join(f"<Latest>{b}</Latest>" for b in block_ids) + "</BlockList>"
    _put(f"{sas_uri}&comp=blocklist", xml.encode(), {"Content-Type": "application/xml"}, 120,
         "block list commit", reporter)


def upload_content(graph: GraphClient, app_id: str, file: Path, cast: str,
                   progress: ProgressLike = None) -> str:
    """Upload `file` as a new content version of app_id and commit it. Returns the version id.

    cast: Graph type of the app, e.g. "microsoft.graph.macOSPkgApp".
    """
    reporter = as_reporter(progress)
    base = f"{APPS}/{app_id}/{cast}"
    # Intune answers 412 ConditionNotMet while the app is still processing a
    # recent change (e.g. a metadata PATCH); it clears after a short wait.
    for attempt in range(8):
        try:
            cv = graph.post(f"{base}/contentVersions", {})
            break
        except GraphError as exc:
            if exc.status != 412 or attempt == 7:
                raise
            reporter.log("app is busy in Intune (412), retrying in 15s")
            time.sleep(15)
    cv_id = cv["id"]
    reporter.log(f"content version {cv_id}")

    with tempfile.TemporaryDirectory(prefix="macpkg-enc-") as tmp:
        with reporter.task("encrypting", file.stat().st_size) as task:
            enc = encrypt_file(file, Path(tmp) / (file.name + ".bin"), on_progress=task.advance)
        f = graph.post(f"{base}/contentVersions/{cv_id}/files", {
            "@odata.type": "#microsoft.graph.mobileAppContentFile",
            "name": file.name,
            "size": enc.size,
            "sizeEncrypted": enc.size_encrypted,
            "manifest": None,
            "isDependency": False,
        })
        file_url = f"{base}/contentVersions/{cv_id}/files/{f['id']}"
        f = _wait_for(graph, file_url, "azureStorageUriRequest")
        _upload_blob(graph, file_url, f["azureStorageUri"], enc.encrypted_path, reporter)

    reporter.log("committing file")
    graph.post(f"{file_url}/commit", {"fileEncryptionInfo": enc.file_encryption_info})
    _wait_for(graph, file_url, "commitFile")
    graph.patch(f"{APPS}/{app_id}", {"@odata.type": f"#{cast}", "committedContentVersion": cv_id})
    reporter.log("content committed")
    return cv_id


# -- groups ------------------------------------------------------------------

def resolve_group(graph: GraphClient, name_or_id: str) -> str:
    if GUID.match(name_or_id):
        return name_or_id
    safe = name_or_id.replace("'", "''")
    groups = graph.get(f"/groups?$filter=displayName eq '{quote(safe)}'&$select=id,displayName")["value"]
    if len(groups) != 1:
        raise PackagingError(f"group '{name_or_id}' matched {len(groups)} groups; use the object id")
    return groups[0]["id"]


def search_groups(graph: GraphClient, query: str, top: int = 25) -> List[dict]:
    """Groups whose display name contains a word starting with `query` (Graph $search).

    Returns [{"id", "displayName", "description"}], sorted by name.
    """
    q = re.sub(r'["\\]', "", query).strip()
    if not q:
        return []
    term = quote('"displayName:' + q + '"')
    path = (f"/groups?$search={term}"
            f"&$select=id,displayName,description&$top={int(top)}&$orderby=displayName")
    groups = graph.get(path, headers={"ConsistencyLevel": "eventual"}).get("value", [])
    return [{"id": g["id"], "displayName": g.get("displayName", ""), "description": g.get("description")}
            for g in groups]


def group_names(graph: GraphClient, ids: List[str]) -> Dict[str, str]:
    """Map group object ids to display names (unknown ids are left out)."""
    ids = [i for i in dict.fromkeys(ids) if GUID.match(i)]
    names: Dict[str, str] = {}
    for start in range(0, len(ids), 1000):  # getByIds accepts up to 1000 ids
        resp = graph.post("/directoryObjects/getByIds", {"ids": ids[start:start + 1000], "types": ["group"]})
        for obj in (resp or {}).get("value", []):
            names[obj["id"]] = obj.get("displayName", "")
    return names


# -- assignments -------------------------------------------------------------

def assignment_body(graph: GraphClient, assignments: List[Assignment]) -> dict:
    items = []
    for a in assignments:
        if a.target == "allDevices":
            target = {"@odata.type": "#microsoft.graph.allDevicesAssignmentTarget"}
        elif a.target == "allUsers":
            target = {"@odata.type": "#microsoft.graph.allLicensedUsersAssignmentTarget"}
        else:
            kind = "exclusionGroupAssignmentTarget" if a.exclude else "groupAssignmentTarget"
            target = {"@odata.type": f"#microsoft.graph.{kind}", "groupId": resolve_group(graph, a.target)}
        items.append({"@odata.type": "#microsoft.graph.mobileAppAssignment",
                      "intent": a.intent, "target": target, "settings": None})
    return {"mobileAppAssignments": items}


def assign(graph: GraphClient, app_id: str, assignments: List[Assignment],
           progress: ProgressLike = None, existing: bool = True) -> None:
    """Make `assignments` the app's assignments. /assign REPLACES all that the app has.

    An empty list therefore removes them all (tried against the tenant, 2026-12-20). It is only
    sent when there is something to remove, and that is said: taking an app away from everybody
    should not pass unnoticed. existing=False: the app was just created and has none.
    """
    reporter = as_reporter(progress)
    if assignments:
        graph.post(f"{APPS}/{app_id}/assign", assignment_body(graph, assignments))
        reporter.log(f"set {len(assignments)} assignment(s)")
        return
    if not existing:
        return
    current = graph.get_all(f"{APPS}/{app_id}/assignments")
    if current:
        graph.post(f"{APPS}/{app_id}/assign", {"mobileAppAssignments": []})
        reporter.warn(f"removed all {len(current)} assignment(s) of the app: the recipe has none")


def portal_url(app_id: str) -> str:
    """Link to the app in the Intune admin center."""
    return f"https://intune.microsoft.com/#view/Microsoft_Intune_Apps/SettingsMenu/~/0/appId/{app_id}"
