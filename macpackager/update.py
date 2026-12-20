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
from .sources import contents_primary
from .state import load_contents, load_state, save_contents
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
    version_pinned: Optional[str] = None     # the recipe's own `version:`, which follows the new installer
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def check_update(project: Project, contents: dict, installer_name: str) -> UpdateCheck:
    """Compare a new installer (`contents`: sources.describe_contents) with what the project has now."""
    new_bundle, new_version = contents_primary(contents)
    state = load_state(project)
    own_bundle, own_version = contents_primary(load_contents(project))
    app_id = project.intune.app_id if project.intune else None
    if app_id and state.get("app_id") == app_id and state.get("version"):
        current_version, current_bundle, where = str(state["version"]), state.get("bundle_id") or own_bundle, "intune"
    elif own_version:
        current_version, current_bundle, where = own_version, own_bundle, "installer"
    else:
        current_version, current_bundle, where = None, own_bundle, None
    check = UpdateCheck(installer=installer_name, kind=contents.get("kind"), inner=contents.get("inner"),
                        new_version=new_version, new_bundle_id=new_bundle, current_version=current_version,
                        current_bundle_id=current_bundle, current_from=where, current_source=project.source.name,
                        version_pinned=project.version)
    order = compare_versions(new_version, current_version)
    check.relation = {1: "newer", 0: "same", -1: "older", None: "unknown"}[order]
    place = "in Intune" if where == "intune" else "in the project now"
    if order == 0:
        check.warnings.append(f"this installer has the same version as the one {place} ({current_version})"
                              + (": Publish uploads it again as a new content version" if app_id else ""))
    elif order == -1:
        check.warnings.append(f"this installer ({new_version}) is older than the version {place} ({current_version})")
    if new_bundle and current_bundle and new_bundle.lower() != current_bundle.lower():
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
    return check


def _a(kind: str) -> str:
    return {"app": "an app", "pkg": "a pkg"}.get(kind, kind)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def apply_update(project: Project, installer: Path, *, copy: bool = False, move: bool = False,
                 contents: Optional[dict] = None, remove_old: bool = False) -> Project:
    """Make `installer` the project's installer. Returns the project as it is afterwards.

    copy / move: put the file into the project's source/ folder (replacing one of the same
    name); otherwise the recipe points at it where it is. contents: what an inspection found
    in it, kept for the payload tree and the publish preview. remove_old: delete the previous
    installer, if it was a different file inside the project folder.
    """
    from .recipe_io import set_value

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
    updated = load_project(project.recipe)
    if contents:
        try:
            save_contents(updated, contents)
        except OSError:
            pass                                               # a cache: the next build finds out again
    try:
        inside = old.resolve().is_relative_to(base.resolve())
    except OSError:
        inside = False
    if remove_old and inside and old.exists() and old.resolve() != target.resolve():
        _remove(old)
    return updated
