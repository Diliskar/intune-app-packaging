"""Packaging project ("recipe") model.

A project is a folder with a recipe.yaml plus the files/scripts it references,
so it can be versioned in git and reused when the app is updated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml

from .util import PackagingError

VALID_INTENTS = {"required", "available"}   # Intune has no uninstall assignment for macOS apps (PKG)
ICON_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


@dataclass
class FileItem:
    src: Path
    dest: str  # absolute path on the target Mac
    mode: Optional[int] = None  # e.g. 0o644; None keeps the source mode


@dataclass
class Assignment:
    intent: str  # required | available
    target: str  # group object id, group display name, "allDevices" or "allUsers"
    exclude: bool = False


@dataclass
class IntuneSettings:
    display_name: str
    publisher: str
    description: str
    app_id: Optional[str] = None  # set to update an existing Intune app instead of creating one
    minimum_os: str = "13.0"
    ignore_version_detection: bool = False
    pre_install_script: Optional[Path] = None   # run by the Intune agent, not by the pkg
    post_install_script: Optional[Path] = None
    icon: Optional[Path] = None  # PNG; if omitted the app icon is extracted when possible
    developer: str = ""
    owner: str = ""
    notes: str = ""
    information_url: str = ""
    privacy_url: str = ""
    assignments: List[Assignment] = field(default_factory=list)
    scope_tags: List[str] = field(default_factory=list)   # ids or names; empty = the app's tags are left alone


@dataclass
class UpdateSource:
    """Where new versions of the app are looked for (tracker.py)."""
    kind: str  # "sparkle": the app's own update feed; "cask": its entry in the Homebrew cask catalogue
    ref: str   # sparkle: the feed's address; cask: the entry's name ("token"), e.g. google-chrome


UPDATE_SOURCES = ("sparkle", "cask")
CASK_TOKEN = re.compile(r"^[a-z0-9][a-z0-9@+._-]{0,99}$")


@dataclass
class Project:
    base_dir: Path
    name: str
    source: Path
    identifier: str  # package identifier for the generated pkg
    version: Optional[str] = None  # defaults to the primary app version
    app_install_dir: str = "/Applications"
    files: List[FileItem] = field(default_factory=list)
    preinstall: Optional[Path] = None   # pkg scripts, run by macOS Installer
    postinstall: Optional[Path] = None
    # Signing: None = follow the global default (config.yaml sign_by_default).
    signing_enabled: Optional[bool] = None
    signing_identity: Optional[str] = None  # overrides the global identity
    intune: Optional[IntuneSettings] = None
    recipe: Optional[Path] = None  # the recipe file this project was loaded from
    download_url: Optional[str] = None  # where the installer comes from (download.py); `source` is the file
    updates: Optional[UpdateSource] = None  # where new versions are looked for; None = nowhere

    @property
    def has_customisations(self) -> bool:
        return bool(self.files or self.preinstall or self.postinstall)


def _path(base: Path, value: Optional[str]) -> Optional[Path]:
    if not value:
        return None
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def _mode(value) -> Optional[int]:
    if value is None:
        return None
    # Unquoted YAML numbers are ambiguous (0644 is octal, 644 is decimal), so require a string.
    if not isinstance(value, str) or not re.fullmatch(r"0?[0-7]{3}", value):
        raise PackagingError(f"file mode must be a quoted octal string like \"0644\", got {value!r}")
    return int(value, 8)


def _optional_bool(value, key: str) -> Optional[bool]:
    if value is None or isinstance(value, bool):
        return value
    raise PackagingError(f"{key} must be true or false, got {value!r}")


def _scope_tags(value) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(isinstance(t, bool) or not isinstance(t, (str, int)) or not str(t).strip()
                                          for t in value):
        raise PackagingError('intune.scopeTags must be a list of scope tag names or ids, e.g. ["Berlin"]')
    return list(dict.fromkeys(str(t).strip() for t in value))


def load_project(recipe: Path) -> Project:
    recipe = recipe.expanduser().resolve()
    if recipe.is_dir():
        recipe = recipe / "recipe.yaml"
    try:
        data = yaml.safe_load(recipe.read_text()) or {}
    except FileNotFoundError:
        raise PackagingError(f"recipe not found: {recipe}")
    except yaml.YAMLError as exc:
        raise PackagingError(f"{recipe.name} is not valid YAML: {exc}")
    if not isinstance(data, dict):
        raise PackagingError(f"{recipe.name} must be a YAML mapping (key: value)")
    base = recipe.parent

    for key in ("name", "source", "identifier"):
        if not data.get(key):
            raise PackagingError(f"recipe is missing required key '{key}'")

    files = []
    for item in data.get("files") or []:
        if not item.get("src") or not item.get("dest"):
            raise PackagingError(f"file entry needs 'src' and 'dest': {item}")
        if not str(item["dest"]).startswith("/"):
            raise PackagingError(f"file dest must be an absolute path: {item['dest']}")
        src = _path(base, item["src"])
        if not src.exists():
            raise PackagingError(f"file not found: {src}")
        files.append(FileItem(src=src, dest=str(item["dest"]), mode=_mode(item.get("mode"))))

    download = data.get("download")
    if download is not None and not isinstance(download, dict):
        raise PackagingError("download must be a mapping with a 'url', e.g.\ndownload:\n  url: https://example.com/App.dmg")
    download_url = (download or {}).get("url")
    if download_url is not None:
        from .download import check_url
        if not isinstance(download_url, str):
            raise PackagingError(f"download.url must be a link, got {download_url!r}")
        download_url = check_url(download_url)

    updates = data.get("updates")
    if updates is not None and not isinstance(updates, dict):
        raise PackagingError("updates must be a mapping that names where new versions are looked for, e.g.\n"
                             "updates:\n  sparkle: https://example.com/appcast.xml")
    update_source = None
    named = [k for k in (updates or {}) if (updates or {}).get(k) is not None]
    unknown = [k for k in named if k not in UPDATE_SOURCES]
    if unknown:
        raise PackagingError(f"updates: unknown source {unknown[0]!r} (known: {', '.join(UPDATE_SOURCES)})")
    if len(named) > 1:
        raise PackagingError(f"updates: name one source, not {len(named)} ({', '.join(named)})")
    if named and named[0] == "cask":
        ref = updates["cask"]
        if not isinstance(ref, str) or not CASK_TOKEN.match(ref.strip()):
            raise PackagingError(f"updates.cask must be the name of an entry in the Homebrew cask catalogue, "
                                 f"like google-chrome; got {ref!r}")
        update_source = UpdateSource(kind="cask", ref=ref.strip())
    elif named:
        from .download import check_url
        ref = updates[named[0]]
        if not isinstance(ref, str):
            raise PackagingError(f"updates.{named[0]} must be a link, got {ref!r}")
        try:
            update_source = UpdateSource(kind=named[0], ref=check_url(ref))
        except PackagingError as exc:
            raise PackagingError(f"updates.{named[0]}: {exc}") from None

    scripts = data.get("scripts") or {}
    project = Project(
        base_dir=base,
        name=data["name"],
        source=_path(base, data["source"]),
        identifier=data["identifier"],
        version=str(data["version"]) if data.get("version") else None,
        app_install_dir=data.get("app_install_dir", "/Applications"),
        files=files,
        preinstall=_path(base, scripts.get("preinstall")),
        postinstall=_path(base, scripts.get("postinstall")),
        signing_enabled=_optional_bool((data.get("signing") or {}).get("enabled"), "signing.enabled"),
        signing_identity=(data.get("signing") or {}).get("identity"),
        recipe=recipe,
        download_url=download_url,
        updates=update_source,
    )
    for script in (project.preinstall, project.postinstall):
        if script and not script.is_file():
            raise PackagingError(f"script not found: {script}")

    it = data.get("intune")
    if it:
        assignments = []
        for a in it.get("assignments") or []:
            intent = str(a.get("intent", "")).lower()
            if intent == "uninstall":
                raise PackagingError("assignment: Intune has no 'uninstall' assignment for macOS apps (PKG), only "
                                     "required and available: remove it from the recipe")
            if intent not in VALID_INTENTS:
                raise PackagingError(f"invalid assignment intent '{intent}', use one of {sorted(VALID_INTENTS)}")
            target = a.get("group") or a.get("target")
            if not target:
                raise PackagingError(f"assignment needs a 'group' (id/name, allDevices, allUsers): {a}")
            if intent == "available" and str(target) == "allDevices":
                raise PackagingError("assignment: 'available' can't target allDevices (Intune offers available "
                                     "apps to users only): use allUsers or a user group")
            assignments.append(Assignment(intent=intent, target=str(target), exclude=bool(a.get("exclude"))))
        project.intune = IntuneSettings(
            display_name=it.get("displayName") or project.name,
            publisher=it.get("publisher") or "Unknown",
            description=it.get("description") or project.name,
            app_id=it.get("appId"),
            minimum_os=str(it.get("minimumOS", "13.0")),
            ignore_version_detection=bool(it.get("ignoreVersionDetection", False)),
            pre_install_script=_path(base, it.get("preInstallScript")),
            post_install_script=_path(base, it.get("postInstallScript")),
            icon=_path(base, it.get("icon")),
            developer=it.get("developer", ""),
            owner=it.get("owner", ""),
            notes=it.get("notes", ""),
            information_url=it.get("informationUrl", ""),
            privacy_url=it.get("privacyUrl", ""),
            assignments=assignments,
            scope_tags=_scope_tags(it.get("scopeTags")),
        )
        s = project.intune
        for label, path in (("intune.icon", s.icon), ("intune.preInstallScript", s.pre_install_script),
                            ("intune.postInstallScript", s.post_install_script)):
            if path and not path.is_file():
                raise PackagingError(f"{label} not found: {path}")
        if s.icon and s.icon.suffix.lower() not in ICON_TYPES:
            raise PackagingError(f"intune.icon must be .png or .jpg/.jpeg, got {s.icon.name}")
    return project
