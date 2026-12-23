"""High-level build/publish workflows shared by the CLI and the web UI.

Both front ends call these with a Reporter; neither contains packaging logic.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from .builder import BuildResult, build
from .config import load_config, resolve_signing_identity
from .events import ProgressLike, Reporter, as_reporter
from .project import Project
from .state import (forget_app, history_with, import_warnings, load_state, package_fingerprint, package_fingerprint_cached,
                    save_contents, save_state, upload_entry)
from .util import Cancelled, PackagingError, no_longer_cancellable


@dataclass
class PublishResult:
    app_id: str
    created: bool                      # a new Intune app was created
    uploaded: bool                     # False = metadata/assignments only, no new content
    content_version: Optional[str] = None
    version: Optional[str] = None
    pkg: Optional[str] = None
    app_id_saved: bool = False         # appId was written back into recipe.yaml
    warnings: List[str] = field(default_factory=list)   # assignment check, missing installer

    def to_dict(self) -> dict:
        return asdict(self)


def signing_identity(project: Project, sign: Optional[bool] = None) -> Optional[str]:
    """Effective signing identity: `sign` (CLI flag / UI toggle) > recipe > global default."""
    return resolve_signing_identity(load_config(), project.signing_enabled, project.signing_identity, sign)


def missing_installer(project: Project) -> str:
    return (f"installer not found: {project.source}\nChoose it again (Update… or Edit, then Source, in the web UI; "
            "'macpackager update' or 'source:' in recipe.yaml on the command line).")


def uploaded_before(project: Project) -> bool:
    """The recipe's Intune app has a package upload on record (in the project's state file)."""
    state = load_state(project)
    return bool(project.intune and project.intune.app_id and state.get("app_id") == project.intune.app_id
                and state.get("content_version"))


def build_project(project: Project, progress: ProgressLike = None, sign: Optional[bool] = None,
                  out_dir: Optional[Path] = None, keep_workdir: bool = False) -> BuildResult:
    reporter = as_reporter(progress)
    if not project.source.exists():
        raise PackagingError(missing_installer(project))
    reporter.stage("build", "start")
    try:
        result = build(project, out_dir or project.base_dir / "dist", keep_workdir=keep_workdir,
                       sign_identity=signing_identity(project, sign), progress=reporter)
    except (Cancelled, KeyboardInterrupt):
        reporter.stage("build", "cancelled")
        raise
    except BaseException:
        reporter.stage("build", "failed")
        raise
    reporter.stage("build", "done", result.pkg_path.name)
    if result.contents:
        try:
            save_contents(project, result.contents)     # for the payload tree; never worth failing a build
        except OSError:
            pass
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


def check_assignments(project: Project, graph, reporter: Reporter) -> List[str]:
    """Look the assignment groups and scope tags up before anything is built, created or uploaded.

    Raises for what would make the publish fail at its last step (a group that doesn't
    exist, an ambiguous name); returns the warnings, which are reported as well.
    """
    from .intune.groups import check_assignments as check, problems
    from .intune.scopetags import check_scope_tags

    errors, warnings = problems(check(graph, project.intune.assignments))
    tags = check_scope_tags(graph, project.intune.scope_tags)
    warnings += tags.warnings
    for message in warnings:
        reporter.warn(message)
    if errors:
        raise PackagingError("the assignments can't be applied (nothing was changed in Intune):\n"
                             + "\n".join(f"- {e}" for e in errors))
    if tags.errors:
        raise PackagingError("the scope tags can't be set (nothing was changed in Intune):\n"
                             + "\n".join(f"- {e}" for e in tags.errors))
    return warnings


def delete_from_intune(project: Project, graph, app_id: str, progress: ProgressLike = None) -> dict:
    """Delete the project's app in Intune. The project stays, unlinked: its next publish creates a new app.

    app_id: the app the user agreed to delete; refused if the recipe names another one by now.
    """
    from .intune.macos import delete_app
    from .recipe_io import clear_app_id

    reporter = as_reporter(progress)
    if not project.intune or not project.intune.app_id:
        raise PackagingError("the project has no app in Intune")
    if project.intune.app_id != app_id:
        raise PackagingError("the recipe names another Intune app by now: nothing was deleted")
    name = delete_app(graph, app_id)
    reporter.log(f"deleted '{name}' ({app_id}) from Intune" if name else f"app {app_id} was no longer in Intune")
    try:
        clear_app_id(project.recipe)
    except (PackagingError, OSError) as exc:
        raise PackagingError(f"the app is deleted in Intune, but its appId could not be removed from the recipe: {exc}. "
                             "Remove 'appId' under intune: by hand") from exc
    forget_app(project)
    reporter.log("the project was kept; Publish would create a new app")
    return {"app_id": app_id, "name": name, "existed": name is not None}


def publish_project(project: Project, graph, progress: ProgressLike = None, sign: Optional[bool] = None,
                    force_upload: bool = False, out_dir: Optional[Path] = None, keep_workdir: bool = False,
                    on_build: Optional[Callable[[BuildResult], None]] = None) -> PublishResult:
    """Build (if needed), upload and assign. Writes state and, on first publish, appId to the recipe.

    - First the assignment groups are checked (see check_assignments).
    - Package inputs unchanged since the last upload to this app: metadata and
      assignments only (no build, no new content version), unless force_upload.
    - Installer file gone, but the app has an upload on record: the same, with a warning.
      Changing a description or an assignment must not need the installer again.
      (An imported project starts like this: importer.py.)
    - Otherwise: build, upload a new content version, then metadata + assignments.
    - It can be cancelled (util.CancelToken) until the first change in Intune.
    """
    from .intune.macos import publish, update_metadata
    from .recipe_io import set_app_id

    reporter = as_reporter(progress)
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    identity = signing_identity(project, sign)
    have_installer = project.source.exists()
    if not have_installer and (force_upload or not uploaded_before(project)):
        raise PackagingError(missing_installer(project))
    fingerprint = package_fingerprint(project, identity) if have_installer else None
    graph.token_provider()  # sign in before the (possibly long) build
    warnings = check_assignments(project, graph, reporter)
    # First publish of an imported project: say once more what the recipe could not take over.
    for message in import_warnings(project):
        warnings.append(f"imported from Intune: {message}")
        reporter.warn(warnings[-1])

    if not have_installer or (not force_upload and not needs_upload(project, sign)):
        state = load_state(project)
        if have_installer:
            reporter.log(f"package unchanged since last upload (version {state.get('version')}): "
                         "updating metadata and assignments only")
        else:
            warnings.append(f"installer not found ({project.source}): the package can't be rebuilt, so only "
                            f"metadata and assignments are updated (version {state.get('version')} stays in Intune)")
            reporter.warn(warnings[-1])
        no_longer_cancellable()
        reporter.stage("publish", "start")
        update_metadata(graph, project.intune, reporter)
        save_state(project, metadata_updated=True)
        reporter.stage("publish", "done")
        return PublishResult(project.intune.app_id, created=False, uploaded=False,
                             content_version=state.get("content_version"), version=state.get("version"),
                             warnings=warnings)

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
        # bundle_id: what Intune detects the package by (see intune.macos.detection_body)
        values = dict(app_id=app_id, fingerprint=fingerprint, version=result.version, content_version=cv_id,
                      pkg=result.pkg_path.name,
                      bundle_id=result.primary_bundle.bundle_id if result.primary_bundle else result.pkg_identifier,
                      # the app's build number, where it has one: what a version an update source
                      # names in its long form is compared with (update.compare_offered)
                      build=result.primary_bundle.build if result.primary_bundle else None,
                      # who signed the installer it was built from: the next one is compared with it (update.py)
                      signer=(result.contents or {}).get("signer"))
        try:        # the list of uploads is a record, never a reason to lose the state of this one
            values["history"] = history_with(project, {**upload_entry(project, result, cv_id), "app_id": app_id})
        except OSError as exc:
            reporter.warn(f"the upload could not be added to the project's history ({exc})")
        save_state(project, **values)
        saved["uploaded"] = app_id

    no_longer_cancellable()         # what follows changes Intune, step by step: it runs to its end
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
                         version=result.version, pkg=result.pkg_path.name, app_id_saved=saved["app_id"],
                         warnings=warnings)
