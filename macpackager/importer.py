"""Turn an app that is already in Intune into a project ("Import from Intune").

  snap = load_app(graph, app_id)                  # what a project can hold of the app
  s = suggest(snap, prefix)                       # name, folder, identifier
  project = create_project(snap, project_dir, name=s["name"], identifier=s["identifier"])

The package itself can't be fetched: Intune hands the upload out to devices only. The
project therefore starts without an installer (`source:` names a file that isn't there
yet). Its state file records the app's package as uploaded, so Publish updates metadata
and assignments (workflow.uploaded_before), and the first Publish after an installer was
put in place uploads a new content version of the same app.

Kept true by the tests: publishing an imported project unchanged sends Intune the values
it already has. What a recipe can't express is reported in `warnings` instead of being
dropped silently, because a publish replaces all assignments of the app with the recipe's
(an empty list included) and removes a script the recipe doesn't have.
"""
from __future__ import annotations

import base64
import binascii
import re
import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional

from .project import VALID_INTENTS, Assignment, Project
from .scaffold import DEFAULT_PREFIX, _strip_version, slugify
from .util import PackagingError

DEFAULT_MINIMUM_OS = "13.0"
ICON_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg"}
INSTALLER_SUFFIXES = (".pkg", ".mpkg", ".dmg")
SCRIPT_FILES = {"preInstallScript": "scripts/intune-pre.sh", "postInstallScript": "scripts/intune-post.sh"}
_MIN_OS_KEY = re.compile(r"^v(\d+)_(\d+)$")
_TARGETS = {  # Graph assignment target -> (recipe group, exclude); None = the target's groupId
    "allDevicesAssignmentTarget": ("allDevices", False),
    "allLicensedUsersAssignmentTarget": ("allUsers", False),
    "groupAssignmentTarget": (None, False),
    "exclusionGroupAssignmentTarget": (None, True),
}


@dataclass
class AppSnapshot:
    """An Intune app, reduced to what a recipe holds."""
    app_id: str
    display_name: str
    publisher: str = ""
    description: str = ""
    minimum_os: str = DEFAULT_MINIMUM_OS
    ignore_version_detection: bool = False
    developer: str = ""
    owner: str = ""
    notes: str = ""
    information_url: str = ""
    privacy_url: str = ""
    pre_install_script: Optional[bytes] = None    # as stored in Intune, byte for byte
    post_install_script: Optional[bytes] = None
    icon: Optional[bytes] = None
    icon_type: Optional[str] = None               # image/png | image/jpeg
    assignments: List[Assignment] = field(default_factory=list)
    scope_tags: List[str] = field(default_factory=list)          # ids; empty when it only has the default one
    group_names: Dict[str, str] = field(default_factory=dict)   # group id -> display name, where known
    file_name: str = ""                           # name of the package file in Intune
    bundle_id: str = ""
    version: str = ""
    content_version: Optional[str] = None         # None: no package was ever committed
    publishing_state: str = ""
    warnings: List[str] = field(default_factory=list)


def minimum_os(flags: Optional[dict]) -> Optional[str]:
    """{"v13_0": true, ...} -> "13.0" (the lowest version that is switched on)."""
    versions = []
    for key, on in (flags or {}).items():
        m = _MIN_OS_KEY.match(str(key))
        if m and on is True:
            versions.append((int(m[1]), int(m[2])))
    return "{}.{}".format(*min(versions)) if versions else None


def _script(app: dict, key: str, warnings: List[str]) -> Optional[bytes]:
    content = (app.get(key) or {}).get("scriptContent")
    if not content:
        return None
    try:
        return base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        warnings.append(f"the app's {key} could not be read and was not taken over: the next Publish removes it "
                        "from the app")
        return None


def parse_assignment(a: dict) -> dict:
    """One assignment as Graph returns it, in recipe terms.

    group: allDevices, allUsers or a group id; None for a target a recipe can't name.
    filter: the type of its assignment filter (include | exclude), None without one.
    """
    target = a.get("target") or {}
    kind = str(target.get("@odata.type", "")).rsplit(".", 1)[-1]
    group, exclude = _TARGETS.get(kind, (None, False))
    if kind in _TARGETS and group is None:
        group = target.get("groupId")
    filter_type = target.get("deviceAndAppManagementAssignmentFilterType")
    has_filter = bool(target.get("deviceAndAppManagementAssignmentFilterId")) and filter_type not in (None, "none")
    return {"intent": str(a.get("intent", "")), "group": str(group) if group else None, "exclude": exclude,
            "kind": kind, "filter": str(filter_type) if has_filter else None}


def target_label(group: Optional[str], names: Dict[str, str], kind: str = "", exclude: bool = False) -> str:
    """An assignment target in words: All devices, 'Mac - Pilot', group <id>."""
    label = {"allDevices": "All devices", "allUsers": "All users"}.get(group) or \
        (f"'{names[group]}'" if group in names else f"group {group}" if group else f"a target of type {kind}")
    return f"{label} (excluded)" if exclude else label


def _assignments(app: dict, names: Dict[str, str], warnings: List[str]) -> List[Assignment]:
    kept, left_out = [], 0
    for a in app.get("assignments") or []:
        p = parse_assignment(a)
        intent, group = p["intent"], p["group"]
        label = target_label(group, names, p["kind"], p["exclude"])
        if not group:
            warnings.append(f"the {intent} assignment to {label} can't be kept in a recipe")
        elif intent not in VALID_INTENTS:
            warnings.append(f"the assignment to {label} has the intent '{intent}', which a recipe can't hold "
                            f"(only {', '.join(sorted(VALID_INTENTS))})")
        elif intent == "available" and group == "allDevices":
            warnings.append("the available assignment to All devices can't be kept in a recipe")
        else:
            if p["filter"]:
                warnings.append(f"the {intent} assignment to {label} uses an assignment filter ({p['filter']}). "
                                "Recipes don't hold filters: the next Publish sets this assignment without it")
            kept.append(Assignment(intent=intent, target=group, exclude=p["exclude"]))
            continue
        left_out += 1
    if left_out and kept:
        warnings.append(f"Publish replaces the app's assignments with the recipe's list: the {left_out} left out "
                        "would be removed from the app")
    elif left_out:
        warnings.append("None of the app's assignments could be taken over. Publish replaces the app's "
                        f"assignments with the recipe's list, which is empty: all {left_out} would be removed from "
                        "the app")
    return kept


def read_app(app: dict, group_names: Optional[Dict[str, str]] = None) -> AppSnapshot:
    """`app` as macos.get_app() returns it (with "assignments")."""
    names = dict(group_names or {})
    warnings: List[str] = []
    snap = AppSnapshot(
        app_id=app["id"],
        display_name=str(app.get("displayName") or ""),
        publisher=str(app.get("publisher") or ""),
        description=str(app.get("description") or ""),
        ignore_version_detection=bool(app.get("ignoreVersionDetection")),
        developer=str(app.get("developer") or ""),
        owner=str(app.get("owner") or ""),
        notes=str(app.get("notes") or ""),
        information_url=str(app.get("informationUrl") or ""),
        privacy_url=str(app.get("privacyInformationUrl") or ""),
        group_names=names,
        file_name=str(app.get("fileName") or ""),
        bundle_id=str(app.get("primaryBundleId") or ""),
        version=str(app.get("primaryBundleVersion") or ""),
        content_version=str(app["committedContentVersion"]) if app.get("committedContentVersion") else None,
        publishing_state=str(app.get("publishingState") or ""),
        warnings=warnings,
    )
    if not snap.content_version:
        warnings.append("the app has no package in Intune yet: its first Publish needs the installer")
    found = minimum_os(app.get("minimumSupportedOperatingSystem"))
    if found:
        snap.minimum_os = found
    else:
        warnings.append(f"the app has no minimum macOS version: the recipe says {DEFAULT_MINIMUM_OS}, and Publish sets that")
    snap.pre_install_script = _script(app, "preInstallScript", warnings)
    snap.post_install_script = _script(app, "postInstallScript", warnings)
    icon = app.get("largeIcon") or {}
    if icon.get("value"):
        kind = str(icon.get("type") or "").lower()
        try:
            data = base64.b64decode(icon["value"], validate=True)
        except (binascii.Error, ValueError):
            data = None
        if data and kind in ICON_SUFFIXES:
            snap.icon, snap.icon_type = data, kind
        else:
            warnings.append(f"the app's icon ({kind or 'unknown type'}) is not a PNG or JPEG and was not taken "
                            "over; it stays as it is in Intune")
    tags = [str(t) for t in app.get("roleScopeTagIds") or []]
    if tags != ["0"]:           # "Default" alone is what an app without tags has: nothing to keep
        snap.scope_tags = tags
    snap.assignments = _assignments(app, names, warnings)
    return snap


def load_app(graph, app_id: str) -> AppSnapshot:
    """Read the app, its assignments and the names of the assigned groups from Intune."""
    from .intune.content import group_names
    from .intune.graph import GraphError
    from .intune.macos import get_app

    app = get_app(graph, app_id)
    ids = [t.get("groupId") for t in (a.get("target") or {} for a in app["assignments"]) if t.get("groupId")]
    try:
        names = group_names(graph, ids) if ids else {}
    except GraphError:      # names are for reading only; the ids are what the recipe holds
        names = {}
    return read_app(app, names)


def suggest(snap: AppSnapshot, prefix: Optional[str] = None) -> dict:
    """Suggested project values: name (used for the pkg file name), folder, package identifier."""
    name = _strip_version(snap.display_name.strip()).strip() or snap.bundle_id or "App"
    slug = slugify(name)
    return {"name": name, "folder": slug, "identifier": f"{prefix or DEFAULT_PREFIX}.{slug}"}


def installer_placeholder(file_name: str) -> str:
    """Where the recipe expects the installer: the name Intune has for the package, in source/."""
    name = Path(file_name or "").name
    if not name or name.startswith(".") or Path(name).suffix.lower() not in INSTALLER_SUFFIXES:
        name = "installer.pkg"
    return f"source/{name}"


def _tidy(text: str, snap: AppSnapshot, set_keys) -> str:
    """The template's commented examples for keys the import has set are dropped, and a first
    line says where the project came from."""
    examples = re.compile(r"^\s*#\s*(%s):" % "|".join(map(re.escape, set_keys)))
    lines = [line for line in text.splitlines(keepends=True) if not examples.match(line)]
    origin = f"# Imported from Intune on {date.today().isoformat()}: {' '.join(snap.display_name.split())} ({snap.app_id})\n"
    return "".join(lines[:1] + [origin] + lines[1:])


def create_project(snap: AppSnapshot, project_dir: Path, *, name: str, identifier: str) -> Project:
    """Write project_dir: recipe.yaml (linked to the app), the Intune scripts, the icon and the state file.

    Nothing that is already there is overwritten; on an error, what was written is removed again.
    """
    from . import scaffold
    from .recipe_io import read_recipe, render_recipe, write_text_validated
    from .state import STATE_FILE, save_import

    project_dir = Path(project_dir)
    recipe = project_dir / "recipe.yaml"
    if recipe.exists():
        raise PackagingError(f"{recipe} already exists")
    made_folder = not project_dir.exists()
    written: List[Path] = []

    def put(rel: str, data: bytes, mode: int) -> str:
        path = project_dir / rel
        if path.exists():
            raise PackagingError(f"{path} already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        written.append(path)
        return rel

    try:
        files: Dict[str, str] = {}
        for key, data in (("preInstallScript", snap.pre_install_script),
                          ("postInstallScript", snap.post_install_script)):
            if data:
                files[key] = put(SCRIPT_FILES[key], data, 0o755)
        if snap.icon:
            files["icon"] = put(f"files/icon{ICON_SUFFIXES[snap.icon_type]}", snap.icon, 0o644)
        (project_dir / "source").mkdir(parents=True, exist_ok=True)

        written.append(recipe)
        scaffold.create_project(
            project_dir, name=name, source=installer_placeholder(snap.file_name), identifier=identifier,
            version=snap.version or "1.0", publisher=snap.publisher or "Unknown",
            display_name=snap.display_name or name, description=snap.description or None)
        data = read_recipe(recipe)
        data["intune"].update({
            "minimumOS": snap.minimum_os,
            "ignoreVersionDetection": snap.ignore_version_detection,
            "appId": snap.app_id,
            **files,
            "developer": snap.developer or None,
            "owner": snap.owner or None,
            "notes": snap.notes or None,
            "informationUrl": snap.information_url or None,
            "privacyUrl": snap.privacy_url or None,
            "scopeTags": snap.scope_tags or None,
        })
        if snap.assignments:
            data["intune"]["assignments"] = [
                {"intent": a.intent, "group": a.target, **({"exclude": True} if a.exclude else {})}
                for a in snap.assignments]
        project = write_text_validated(recipe, _tidy(render_recipe(recipe, data), snap, ["appId", *files, *(["scopeTags"] if snap.scope_tags else [])]))
        written.append(project_dir / STATE_FILE)
        save_import(project, snap.app_id, snap.content_version, snap.version or None, snap.file_name or None,
                    snap.warnings, bundle_id=snap.bundle_id or None)
    except BaseException:
        if made_folder:
            shutil.rmtree(project_dir, ignore_errors=True)
        else:
            for path in written:
                path.unlink(missing_ok=True)
        raise
    return project
