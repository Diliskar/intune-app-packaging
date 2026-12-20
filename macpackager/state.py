"""Per-project publish state (<project>/.macpackager-state.json).

Remembers what was last uploaded to Intune, so `publish` can skip rebuilding and
re-uploading when only metadata (description, scripts, assignments, ...) changed.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .project import Project

STATE_FILE = ".macpackager-state.json"
_CHUNK = 1024 * 1024


def _hash_path(h, path: Path) -> None:
    """Hash file contents (and relative names/symlinks for directories, e.g. .app bundles)."""
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                h.update(chunk)
        return
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted(filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]):
            p = Path(dirpath) / name
            h.update(str(p.relative_to(path)).encode() + b"\0")
            if p.is_symlink():
                h.update(b"->" + os.readlink(p).encode())
            else:
                _hash_path(h, p)


def package_fingerprint(project: Project, sign_identity: Optional[str]) -> str:
    """Hash of every input that changes the built package (not Intune metadata)."""
    h = hashlib.sha256()

    def field(name: str, value) -> None:
        h.update(f"{name}={value}\0".encode())

    field("identifier", project.identifier)
    field("version", project.version)
    field("app_install_dir", project.app_install_dir)
    field("sign", sign_identity)
    field("source", project.source.name)
    _hash_path(h, project.source)
    for item in project.files:
        field("file", f"{item.dest}:{item.mode}")
        _hash_path(h, item.src)
    for name, script in (("preinstall", project.preinstall), ("postinstall", project.postinstall)):
        field(name, bool(script))
        if script:
            _hash_path(h, script)
    return h.hexdigest()


def load_state(project: Project) -> dict:
    path = project.base_dir / STATE_FILE
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(project: Project, **values) -> None:
    state = load_state(project)
    state.update(values, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    (project.base_dir / STATE_FILE).write_text(json.dumps(state, indent=2) + "\n")


def save_import(project: Project, app_id: str, content_version: Optional[str], version: Optional[str],
                pkg: Optional[str], warnings: Optional[list] = None, bundle_id: Optional[str] = None) -> None:
    """The project was made from an app that is already in Intune (importer.py).

    Its package counts as uploaded, so a publish without the installer still updates metadata
    and assignments. There is no fingerprint: nothing built here is known to match that
    package, so the first publish with an installer uploads. `updated` (the last upload from
    this project) stays unset; `warnings` are what the recipe could not take over.
    """
    state = {"app_id": app_id, "content_version": content_version, "version": version, "pkg": pkg,
             "bundle_id": bundle_id,
             "imported": {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "warnings": list(warnings or [])}}
    (project.base_dir / STATE_FILE).write_text(json.dumps(state, indent=2) + "\n")


def import_warnings(project: Project) -> list:
    """What an import could not take over, for as long as nothing was published from the project."""
    state = load_state(project)
    imported = state.get("imported")
    if not isinstance(imported, dict) or state.get("updated"):
        return []
    return list(imported.get("warnings") or [])


# -- what the installer contains (payload tree in the web UI) --------------------------
# Finding out means mounting the disk image or expanding the pkg, so the answer of the last
# build or inspection is kept, together with the identity of the installer file it is for.

def source_signature(source: Path) -> Optional[list]:
    """[name, size, mtime] of the installer; None if it isn't there."""
    try:
        st = source.stat()
    except OSError:
        return None
    return [source.name, st.st_size if source.is_file() else 0, st.st_mtime_ns]


def save_contents(project: Project, contents: dict) -> None:
    """Keep sources.describe_contents() for this installer. `updated` (the last upload) is left alone."""
    sig = source_signature(project.source)
    if sig is None:
        return
    state = load_state(project)
    state["installer"] = {**contents, "sig": sig}
    (project.base_dir / STATE_FILE).write_text(json.dumps(state, indent=2) + "\n")


def load_contents(project: Project) -> Optional[dict]:
    """The kept contents, or None if unknown or the installer file is another one by now."""
    info = load_state(project).get("installer")
    if not isinstance(info, dict) or info.get("sig") != source_signature(project.source):
        return None
    return {k: v for k, v in info.items() if k != "sig"}


# -- cached fingerprint (web UI: project list refreshes often, sources can be GBs) --

_FP_CACHE: dict = {}
_FP_CACHE_MAX = 256


def _stat_signature(path: Path) -> tuple:
    """Cheap change signature: (relative name, size, mtime_ns) of every file below path."""
    def one(p: Path, rel: str) -> tuple:
        st = p.lstat()
        return (rel, st.st_size, st.st_mtime_ns)

    if not path.is_dir() or path.is_symlink():
        return (one(path, ""),)
    sig = [one(path, "")]
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted(filenames + dirnames):
            p = Path(dirpath) / name
            sig.append(one(p, str(p.relative_to(path))))
    return tuple(sig)


def package_fingerprint_cached(project: Project, sign_identity: Optional[str]) -> str:
    """Same value as package_fingerprint(), but only re-hashes when an input's size/mtime changed."""
    paths = [project.source] + [f.src for f in project.files] + \
        [s for s in (project.preinstall, project.postinstall) if s]
    key = (project.identifier, project.version, project.app_install_dir, sign_identity,
           tuple((f.dest, f.mode) for f in project.files), bool(project.preinstall), bool(project.postinstall),
           tuple((str(p), _stat_signature(p)) for p in paths))
    fp = _FP_CACHE.get(key)
    if fp is None:
        fp = package_fingerprint(project, sign_identity)
        if len(_FP_CACHE) >= _FP_CACHE_MAX:
            _FP_CACHE.clear()
        _FP_CACHE[key] = fp
    return fp
