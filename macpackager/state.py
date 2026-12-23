"""Per-project publish state (<project>/.macpackager-state.json).

Remembers what was last uploaded to Intune, so `publish` can skip rebuilding and
re-uploading when only metadata (description, scripts, assignments, ...) changed.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .project import Project
from .util import check_cancelled

STATE_FILE = ".macpackager-state.json"
_CHUNK = 1024 * 1024
# The page's server changes a state file from more than one thread (a publish job, an update
# check in the background): each change reads the file, changes one part and writes it back.
_LOCK = threading.RLock()


def _hash_path(h, path: Path) -> None:
    """Hash file contents (and relative names/symlinks for directories, e.g. .app bundles)."""
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                check_cancelled()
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


def _write(project: Project, state: dict) -> None:
    """Replace the state file in one step, so nobody ever reads half of it."""
    path = project.base_dir / STATE_FILE
    tmp = path.with_name(f"{STATE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_state(project: Project, **values) -> None:
    with _LOCK:
        state = load_state(project)
        state.update(values, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        _write(project, state)


# -- upload history ---------------------------------------------------------------------
# Every package that was uploaded from the project, oldest first, with what is needed to
# upload the kept file (dist/<pkg>) again: its checksum and the detection info of the build.

HISTORY_MAX = 50


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_entry(project: Project, result, content_version: str) -> dict:
    """The history entry for a package that was just committed (`result`: builder.BuildResult)."""
    pkg = result.pkg_path
    return {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": result.version,
            "content_version": content_version, "pkg": pkg.name, "size": pkg.stat().st_size,
            "sha256": file_sha256(pkg), "pkg_identifier": result.pkg_identifier,
            "bundles": [{"bundle_id": b.bundle_id, "version": b.version, "build": b.build,
                         "install_path": b.install_path} for b in result.bundles],
            "passthrough": bool(result.passthrough), "source": project.source.name}


def history_with(project: Project, entry: dict) -> list:
    """The project's upload history with `entry` added (for save_state(history=...))."""
    history = load_state(project).get("history")
    return ([e for e in history if isinstance(e, dict)] if isinstance(history, list) else [])[-(HISTORY_MAX - 1):] + [entry]


def upload_history(project: Project) -> list:
    """Uploads from this project, newest first. `kept`: the package file is still in dist/ with the
    size it had (its checksum is only compared when the file is used again)."""
    history = load_state(project).get("history")
    out = []
    for entry in reversed(history if isinstance(history, list) else []):
        if not isinstance(entry, dict) or not entry.get("pkg"):
            continue
        path = project.base_dir / "dist" / Path(str(entry["pkg"])).name
        try:
            kept = path.is_file() and path.stat().st_size == entry.get("size")
        except OSError:
            kept = False
        out.append({**entry, "kept": kept})
    return out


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
    with _LOCK:
        _write(project, state)


# What the state says about the app in Intune. The rest (installer contents, download, the last
# update check, the list of uploads) is about the project and outlives the app.
_APP_KEYS = ("app_id", "content_version", "fingerprint", "version", "pkg", "bundle_id", "build", "signer",
             "updated", "metadata_updated", "imported")


def forget_app(project: Project) -> None:
    """The app was deleted in Intune: nothing is uploaded any more."""
    with _LOCK:
        _write(project, {k: v for k, v in load_state(project).items() if k not in _APP_KEYS})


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


# Raised when sources.py finds more in an installer than it did before. 2: a pkg that names its
# bundles only inside <bundle-version> (sources._parse_package_info).
CONTENTS_READER = 2


def save_contents(project: Project, contents: dict) -> None:
    """Keep sources.describe_contents() for this installer. `updated` (the last upload) is left alone."""
    sig = source_signature(project.source)
    if sig is None:
        return
    with _LOCK:
        state = load_state(project)
        state["installer"] = {**contents, "sig": sig, "reader": CONTENTS_READER}
        _write(project, state)


def load_contents(project: Project) -> Optional[dict]:
    """The kept contents, or None if unknown or the installer file is another one by now.

    Also None for a pkg in which an earlier reader found no app: it may have missed it (the
    package's own version then stood in for the app's), so the installer is looked at again."""
    info = load_state(project).get("installer")
    if not isinstance(info, dict) or info.get("sig") != source_signature(project.source):
        return None
    missed = (info.get("kind") == "pkg" and info.get("reader") != CONTENTS_READER
              and not any(str(i.get("path", "")).endswith(".app") for i in info.get("items") or []))
    if missed:
        return None
    return {k: v for k, v in info.items() if k not in ("sig", "reader")}


# -- the installer's download (download.py) ------------------------------------------------
# What the link served when the installer was fetched: its checksum, and the server's ETag and
# date, by which a later look at the link can tell whether it serves something new.

def save_download(project: Project, record: Optional[dict]) -> None:
    """Keep download.Download.record() of the project's installer. `updated` is left alone."""
    with _LOCK:
        state = load_state(project)
        if record:
            state["download"] = dict(record)
        else:
            state.pop("download", None)
        _write(project, state)


def load_download(project: Project) -> Optional[dict]:
    """The record of the last download, None if the installer was never downloaded."""
    record = load_state(project).get("download")
    return record if isinstance(record, dict) and record.get("url") else None


# -- the last look for a new version (tracker.py) ------------------------------------------
# What the update source said when it was asked last, so the page and the command line can show
# it without asking again. Never a fact about the project: only what was found, and when.

def save_update_check(project: Project, record: Optional[dict]) -> None:
    """Keep tracker.check()'s answer. `updated` (the last upload) is left alone."""
    with _LOCK:
        state = load_state(project)
        if record:
            state["update_check"] = dict(record)
        else:
            state.pop("update_check", None)
        _write(project, state)


def load_update_check(project: Project) -> Optional[dict]:
    """The answer of the last check, None if there was none."""
    record = load_state(project).get("update_check")
    return record if isinstance(record, dict) and record.get("at") else None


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
