"""High-level build/publish workflows shared by the CLI and the web UI.

Both front ends call these with a Reporter; neither contains packaging logic.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

from .builder import BuildResult, build
from .config import load_config, resolve_signing_identity
from .events import ProgressLike, as_reporter
from .project import Project
from .state import load_state, package_fingerprint, package_fingerprint_cached, save_state
from .util import PackagingError


@dataclass
class PublishResult:
    app_id: str
    created: bool                      # a new Intune app was created
    uploaded: bool                     # False = metadata/assignments only, no new content
    content_version: Optional[str] = None
    version: Optional[str] = None
    pkg: Optional[str] = None
    app_id_saved: bool = False         # appId was written back into recipe.yaml

    def to_dict(self) -> dict:
        return asdict(self)


def signing_identity(project: Project, sign: Optional[bool] = None) -> Optional[str]:
    """Effective signing identity: `sign` (CLI flag / UI toggle) > recipe > global default."""
    return resolve_signing_identity(load_config(), project.signing_enabled, project.signing_identity, sign)


def build_project(project: Project, progress: ProgressLike = None, sign: Optional[bool] = None,
                  out_dir: Optional[Path] = None, keep_workdir: bool = False) -> BuildResult:
    reporter = as_reporter(progress)
    reporter.stage("build", "start")
    try:
        result = build(project, out_dir or project.base_dir / "dist", keep_workdir=keep_workdir,
                       sign_identity=signing_identity(project, sign))
    except BaseException:
        reporter.stage("build", "failed")
        raise
    reporter.stage("build", "done", result.pkg_path.name)
    return result


def needs_upload(project: Project, sign: Optional[bool] = None, cached: bool = False) -> bool:
    """False when the package inputs are unchanged since the last upload to the same app.

    cached: reuse fingerprints while input files keep their size/mtime (for the web UI's
    frequent status checks); publishing itself always hashes.
    """
    if not project.intune or not project.intune.app_id:
        return True
    state = load_state(project)
    if state.get("app_id") != project.intune.app_id:
        return True
    fingerprint = package_fingerprint_cached if cached else package_fingerprint
    return state.get("fingerprint") != fingerprint(project, signing_identity(project, sign))


def publish_project(project: Project, graph, progress: ProgressLike = None, sign: Optional[bool] = None,
                    force_upload: bool = False, out_dir: Optional[Path] = None, keep_workdir: bool = False,
                    on_build: Optional[Callable[[BuildResult], None]] = None) -> PublishResult:
    """Build (if needed), upload and assign. Writes state and, on first publish, appId to the recipe.

    - Package inputs unchanged since the last upload to this app: metadata and
      assignments only (no build, no new content version), unless force_upload.
    - Otherwise: build, upload a new content version, then metadata + assignments.
    """
    from .intune.macos import publish, update_metadata
    from .recipe_io import set_app_id

    reporter = as_reporter(progress)
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    identity = signing_identity(project, sign)
    fingerprint = package_fingerprint(project, identity)
    graph.token_provider()  # sign in before the (possibly long) build

    if not force_upload and not needs_upload(project, sign):
        state = load_state(project)
        reporter.log(f"package unchanged since last upload (version {state.get('version')}): "
                     "updating metadata and assignments only")
        reporter.stage("publish", "start")
        update_metadata(graph, project.intune, reporter)
        save_state(project, metadata_updated=True)
        reporter.stage("publish", "done")
        return PublishResult(project.intune.app_id, created=False, uploaded=False,
                             content_version=state.get("content_version"), version=state.get("version"))

    result = build_project(project, reporter, sign, out_dir, keep_workdir)
    if on_build:
        on_build(result)
    created = not project.intune.app_id
    saved = {"app_id": False, "uploaded": None}

    # Persist each step as soon as it succeeded (see macos.publish).
    def on_created(app_id: str) -> None:
        save_state(project, app_id=app_id)
        if project.recipe:
            try:
                set_app_id(project.recipe, app_id)
                saved["app_id"] = True
                reporter.log(f"saved appId {app_id} to {project.recipe.name}")
            except PackagingError as exc:  # never lose the id over a recipe problem
                reporter.log(f"warning: could not save appId to the recipe ({exc}); add 'appId: {app_id}' "
                             "under intune: manually")

    def on_uploaded(app_id: str, cv_id: str) -> None:
        save_state(project, app_id=app_id, fingerprint=fingerprint, version=result.version,
                   content_version=cv_id, pkg=result.pkg_path.name)
        saved["uploaded"] = app_id

    reporter.stage("publish", "start")
    try:
        app_id, cv_id = publish(graph, project.intune, result, reporter, on_created=on_created,
                                on_uploaded=on_uploaded)
    except PackagingError as exc:
        reporter.stage("publish", "failed")
        if saved["uploaded"]:
            raise PackagingError(
                f"{exc}\n\nThe app ({saved['uploaded']}) and its package are in Intune and recorded in the "
                "project. Fix the problem and Publish again: only metadata and assignments will be sent.") from exc
        raise
    if created and saved["app_id"]:
        project.intune.app_id = app_id
    reporter.stage("publish", "done")
    return PublishResult(app_id, created=created, uploaded=True, content_version=cv_id,
                         version=result.version, pkg=result.pkg_path.name, app_id_saved=saved["app_id"])
