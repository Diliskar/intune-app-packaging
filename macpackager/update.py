"""A new installer for an existing project ("Update…").

  contents = scaffold.inspect_installer(installer)["contents"]     # what the new installer holds
  check = check_update(project, contents, installer.name)          # against what is there now
  project = apply_update(project, installer, copy=True, contents=contents)

The project keeps its files, scripts, Intune details and assignments; only `source:` in the
recipe changes (and `version:`, if the recipe pins one). The next Publish then builds the new
installer and uploads it as a new content version of the same app (workflow.needs_upload).
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from .project import Project, load_project
from .sources import contents_build, contents_primary
from .state import load_contents, load_download, load_state, load_update_check, save_contents, save_download
from .util import PackagingError


def compare_versions(a: Optional[str], b: Optional[str]) -> Optional[int]:
    """-1, 0 or 1 for a < b, a == b, a > b by their numbers; None if that can't be told."""
    if not a or not b:
        return None
    if a.strip() == b.strip():
        return 0
    na, nb = ([int(n) for n in re.findall(r"\d+", v)] for v in (a, b))
    if not na or not nb:
        return None
    width = max(len(na), len(nb))
    na, nb = na + [0] * (width - len(na)), nb + [0] * (width - len(nb))
    if na == nb:
        return None                 # 1.0 and 1.0-beta: the numbers don't say which is newer
    return -1 if na < nb else 1


def _extends(long: Optional[str], short: Optional[str]) -> bool:
    """Is `long` a longer form of `short`: the same numbers, and more (8.38.26343.13002 of 8.38)?"""
    nl, ns = ([int(n) for n in re.findall(r"\d+", v or "")] for v in (long, short))
    return bool(ns) and len(nl) > len(ns) and nl[:len(ns)] == ns


def compare_offered(found: Optional[str], version: Optional[str], build=None) -> Optional[int]:
    """compare_versions(found, version) for a version an update source names against an app's.

    Some apps show a short version and keep the whole one as their build number: Rhino 8 says
    8.38 (CFBundleShortVersionString) and 8.38.26343.13002 (CFBundleVersion), and the Homebrew
    catalogue names the latter. By the numbers 8.38 is older than 8.38.26343.13002, so that
    version was "available" for ever, also once the project had it. Where `found` is a longer
    form of `version` and the app's build number is one too, the two long forms are compared.

    build: the app's build number, or a function that gives it (only asked where it decides)."""
    order = compare_versions(found, version)
    if order != 1 or not _extends(found, version):
        return order
    if callable(build):
        build = build()
    if not build or not _extends(build, version):
        return order                # a count of builds (112), or none: the short version is all there is
    return 0 if _numbers_equal(found, build) else compare_versions(found, build)


def _numbers_equal(a: str, b: str) -> bool:
    return re.findall(r"\d+", a) == re.findall(r"\d+", b)


@dataclass
class UpdateCheck:
    installer: str                           # file name of the new installer
    kind: Optional[str]                      # app | pkg: what it holds
    inner: Optional[str]                     # the app or pkg inside
    new_version: Optional[str]
    new_bundle_id: Optional[str]
    current_version: Optional[str]
    current_bundle_id: Optional[str]
    current_from: Optional[str]              # intune (the package uploaded last) | installer (the project's) | None
    current_source: str                      # the installer the recipe names now
    relation: str = "unknown"                # newer | same | older | unknown
    new_build: Optional[str] = None          # the build numbers (CFBundleVersion) of the two, where they are
    current_build: Optional[str] = None      # what tells them apart: both show the same version
    version_pinned: Optional[str] = None     # the recipe's own `version:`, which follows the new installer
    new_signer: Optional[dict] = None        # {"team_id", "name"}: who signed it; None = unsigned or unknown
    feed: Optional[str] = None               # the update feed the new installer's app names, if any
    feed_watched: Optional[str] = None       # the feed the recipe watches (updates: sparkle:), if any
    current_signer: Optional[dict] = None    # the same for the installer so far, if that is on record
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def signer_text(signer: Optional[dict]) -> str:
    if not signer or not signer.get("team_id"):
        return "nobody (unsigned)"
    return f"{signer.get('name') or 'team'} ({signer['team_id']})"


def current_package(project: Project) -> tuple:
    """(version, bundle id, where) of what a new version is compared with: the package in Intune
    (where "intune": the one uploaded last for the recipe's appId), else the project's own
    installer ("installer"), else unknown (where None)."""
    state = load_state(project)
    own_bundle, own_version = contents_primary(load_contents(project))
    app_id = project.intune.app_id if project.intune else None
    if app_id and state.get("app_id") == app_id and state.get("version"):
        return str(state["version"]), state.get("bundle_id") or own_bundle, "intune"
    if own_version:
        return own_version, own_bundle, "installer"
    return None, own_bundle, None


def package_number(project: Project) -> bool:
    """Is the version current_package() gives the installer package's own number, because no app
    was found in the installer (sources.contents_primary's second choice)?

    Vendors number their packages as they like: Foxit PDF Reader 2026.2.2 comes in a package
    numbered 12.1. An update source names the app's version, so against it such a number says
    little. False where it isn't known how the version came about (an imported app) and where
    the recipe sets the version itself."""
    if project.version:
        return False
    state = load_state(project)
    app_id = project.intune.app_id if project.intune else None
    if app_id and state.get("app_id") == app_id and state.get("version"):
        history = state.get("history")
        last = history[-1] if isinstance(history, list) and history else None
        if not isinstance(last, dict) or last.get("content_version") != state.get("content_version"):
            return False
        return not last.get("bundles")
    contents = load_contents(project)
    return bool(contents) and contents.get("kind") == "pkg" and bool(contents.get("pkg_version")) \
        and not any(str(i.get("path", "")).endswith(".app") for i in contents.get("items") or [])


def current_build(project: Project) -> Optional[str]:
    """The build number (CFBundleVersion) of the app whose version current_package() gives; None
    if it has none or it isn't known.

    For the package in Intune it is kept with the upload. An upload from before that was kept
    has none on record: then the project's own installer tells, if the package in Intune was
    built from it (nothing changed since: workflow.needs_upload, which may read the installer once)."""
    state = load_state(project)
    contents = load_contents(project)
    own = contents_build(contents)[0]
    app_id = project.intune.app_id if project.intune else None
    if not (app_id and state.get("app_id") == app_id and state.get("version")):
        return own
    if "build" in state:
        return str(state["build"]) if state.get("build") else None
    if not own or contents_primary(contents)[1] != str(state["version"]):
        return None
    from .workflow import needs_upload
    try:
        return None if needs_upload(project, cached=True) else own
    except (PackagingError, OSError):
        return None


def found_by_check(project: Project, download: Optional[dict]) -> Optional[dict]:
    """What the last update check found (tracker.Found as a dict), if `download` is the installer it
    pointed at; else None. Such a link belongs to one version: it is not the recipe's download link."""
    found = (load_update_check(project) or {}).get("found")
    if not download or not isinstance(found, dict) or not found.get("url") or download.get("url") != found["url"]:
        return None
    return found


def check_update(project: Project, contents: dict, installer_name: str,
                 download: Optional[dict] = None) -> UpdateCheck:
    """Compare a new installer (`contents`: sources.describe_contents) with what the project has now.

    download: the record of its download (download.Download.record()), if it came from a link.
    """
    new_bundle, new_version = contents_primary(contents)
    state = load_state(project)
    own = load_contents(project)
    app_id = project.intune.app_id if project.intune else None
    current_version, current_bundle, where = current_package(project)
    check = UpdateCheck(installer=installer_name, kind=contents.get("kind"), inner=contents.get("inner"),
                        new_version=new_version, new_bundle_id=new_bundle, current_version=current_version,
                        current_bundle_id=current_bundle, current_from=where, current_source=project.source.name,
                        version_pinned=project.version, new_signer=contents.get("signer") or None,
                        feed=contents.get("feed") or None,
                        feed_watched=project.updates.ref if project.updates and project.updates.kind == "sparkle" else None)
    # Who signed the installer so far: recorded with the upload, else what an inspection of the
    # project's own installer found. Unknown for packages that were uploaded before this was kept.
    recorded = state.get("signer") if where == "intune" else None
    check.current_signer = (recorded if isinstance(recorded, dict) else None) or (own or {}).get("signer") or None
    order = compare_versions(new_version, current_version)
    place = "in Intune" if where == "intune" else "in the project now"
    # The same version on both sides can be two builds of it (Rhino 8.38: 8.38.26343.13002 and a
    # later one): where both build numbers are long forms of the version, they tell which is newer.
    new_build = contents_build(contents)[0]
    old_build = current_build(project) if order == 0 and new_build and _extends(new_build, new_version) else None
    builds = bool(old_build) and _extends(old_build, current_version) and not _numbers_equal(new_build, old_build)
    if builds:
        check.new_build, check.current_build = new_build, old_build
        order = compare_versions(new_build, old_build)
    check.relation = {1: "newer", 0: "same", -1: "older", None: "unknown"}[order]
    if builds and order == 1:
        check.warnings.append(f"both show version {new_version}; this installer is a newer build of it ({new_build}) "
                              f"than the one {place} ({old_build})"
                              + (". Intune detects the app by the version it shows, so Macs that have the older "
                                 "build already count as up to date" if app_id else ""))
    elif order == 0:
        check.warnings.append(f"this installer has the same version as the one {place} ({current_version})"
                              + (": Publish uploads it again as a new content version" if app_id else ""))
    elif order == -1:
        check.warnings.append(f"this installer ({new_build if builds else new_version}) is older than the version {place} "
                              f"({old_build if builds else current_version})")
    if new_bundle and current_bundle and current_bundle.lower() == str(contents.get("pkg_identifier") or "").lower() \
            and new_bundle.lower() != current_bundle.lower():
        # the same package as before, in which no app was found then (sources._parse_package_info)
        check.warnings.append(f"the package {place} is detected by the installer's package identifier ({current_bundle}), "
                              f"because no app was found in it; this one is detected by its app ({new_bundle})")
    elif new_bundle and current_bundle and new_bundle.lower() != current_bundle.lower():
        check.warnings.append(f"this looks like a different app: it is detected as {new_bundle}, the one {place} as "
                              f"{current_bundle}. Macs would get this one under the app's name in Intune")
    if not any(str(i.get("path", "")).endswith(".app") for i in contents.get("items") or []):
        check.warnings.append("no app was found in this installer: Intune detects the package by its identifier "
                              f"({new_bundle or 'unknown'}) instead")
    old_kind = (load_contents(project) or {}).get("kind")
    if old_kind and contents.get("kind") and old_kind != contents["kind"]:
        check.warnings.append(f"the installer so far held {_a(old_kind)}, this one holds {_a(contents['kind'])}: "
                              "look at the payload and the scripts (Edit) before you publish")
    if project.version and new_version and project.version != new_version:
        check.warnings.append(f"the recipe sets the version itself ({project.version}): it is changed to {new_version}")
    old_team = (check.current_signer or {}).get("team_id")
    new_team = (check.new_signer or {}).get("team_id")
    if old_team and new_team != old_team:
        check.warnings.append(f"this installer is signed by {signer_text(check.new_signer)}, the one so far by "
                              f"{signer_text(check.current_signer)}: make sure it really comes from the vendor")
    if check.feed and check.feed_watched and check.feed != check.feed_watched:
        from .download import host_of
        check.warnings.append(f"this version names another update feed ({host_of(check.feed)}) than the one the "
                              f"recipe watches ({host_of(check.feed_watched)})")
    listed = (found_by_check(project, download) or {}).get("sha256")
    if listed and download.get("sha256") and listed != download["sha256"]:
        check.warnings.insert(0, "the downloaded file is not the one the catalogue lists (its checksum differs): the "
                                 "vendor may have replaced the file, or the link leads somewhere else. Look at who "
                                 "signed it before you publish")
    last = load_download(project)
    if download and last and download.get("sha256") and download["sha256"] == last.get("sha256"):
        check.warnings.insert(0, f"the link serves the same file as at the last download ({str(last.get('at', ''))[:10]}): "
                                 "there is nothing new in it")
    return check


def _a(kind: str) -> str:
    return {"app": "an app", "pkg": "a pkg"}.get(kind, kind)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def apply_update(project: Project, installer: Path, *, copy: bool = False, move: bool = False,
                 contents: Optional[dict] = None, remove_old: bool = False,
                 download: Optional[dict] = None, watch_feed: bool = False) -> Project:
    """Make `installer` the project's installer. Returns the project as it is afterwards.

    copy / move: put the file into the project's source/ folder (replacing one of the same
    name); otherwise the recipe points at it where it is. contents: what an inspection found
    in it, kept for the payload tree and the publish preview. remove_old: delete the previous
    installer, if it was a different file inside the project folder. download: the record of the
    installer's download; its link becomes the recipe's `download: url:`, unless it is the link an
    update check found (that one is good for one version only). watch_feed: the update
    feed the installer's app names (contents["feed"]) becomes the recipe's `updates: sparkle:`.
    """
    from .recipe_io import set_update_source, set_value

    if not project.recipe:
        raise PackagingError("the project has no recipe file")
    installer = Path(installer).expanduser().resolve()
    if not installer.exists():
        raise PackagingError(f"installer not found: {installer}")
    base, old = project.base_dir, project.source
    if old.exists() and old.resolve() == installer:
        raise PackagingError("this is the installer the project already uses")
    if copy or move:
        target = base / "source" / installer.name
        if target.resolve() != installer:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.new")      # complete first, then swap
            _remove(tmp)
            try:
                if move:
                    shutil.move(str(installer), str(tmp))
                elif installer.is_dir():
                    shutil.copytree(installer, tmp, symlinks=True)
                else:
                    shutil.copy2(installer, tmp)
                if target.exists():
                    _remove(target)
                os.replace(tmp, target)
            except BaseException:
                if move and tmp.exists() and not installer.exists():
                    shutil.move(str(tmp), str(installer))        # give the file back
                _remove(tmp)
                raise
        value = f"source/{installer.name}"
    else:
        target, value = installer, str(installer)

    set_value(project.recipe, ["source"], value)
    new_version = contents_primary(contents)[1]
    if project.version and new_version and project.version != new_version:
        set_value(project.recipe, ["version"], new_version)
    if download and download.get("url") and download["url"] != project.download_url \
            and not found_by_check(project, download):
        set_value(project.recipe, ["download", "url"], download["url"])
    feed = (contents or {}).get("feed")
    if watch_feed and feed and not (project.updates and project.updates.kind == "sparkle" and project.updates.ref == feed):
        set_update_source(project.recipe, "sparkle", feed)
    updated = load_project(project.recipe)
    if contents:
        try:
            save_contents(updated, contents)
        except OSError:
            pass                                               # a cache: the next build finds out again
    if download:
        try:
            save_download(updated, download)
        except OSError:
            pass                                               # only costs a download that could have been skipped
    try:
        inside = old.resolve().is_relative_to(base.resolve())
    except OSError:
        inside = False
    if remove_old and inside and old.exists() and old.resolve() != target.resolve():
        _remove(old)
    return updated
