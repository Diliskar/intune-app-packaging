"""What a Publish would do, worked out without changing anything (the "Publish preview").

  plan = publish_plan(project, graph)      # graph=None: only what the project itself tells
  plan.action         create | upload | metadata
  plan.errors         what would stop the publish
  plan.metadata       app details that differ from what Intune has
  plan.assignments    the recipe's assignments against the app's assignments in Intune

It follows workflow.publish_project decision by decision; a change to one needs its
counterpart in the other. The recipe is the whole truth for what it holds: a recipe without
assignments removes the app's assignments (content.assign), and an Intune script that is no
longer in the recipe is removed from the app (macos.metadata_body sends null for it). Both
are shown as removals here, and the first is a warning as well.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

from .project import Assignment, IntuneSettings, Project
from .state import import_warnings, load_contents, load_state
from .util import PackagingError

TEXT_FIELDS = (("displayName", "Name"), ("description", "Description"), ("publisher", "Publisher"),
               ("developer", "Developer"), ("owner", "Owner"), ("notes", "Notes"),
               ("informationUrl", "Information URL"), ("privacyInformationUrl", "Privacy URL"))
FILE_FIELDS = (("preInstallScript", "Intune pre-install script", "scriptContent"),
               ("postInstallScript", "Intune post-install script", "scriptContent"),
               ("largeIcon", "Icon", "value"))
SPECIAL = {"allDevices": "All devices", "allUsers": "All users"}


@dataclass
class PublishPlan:
    action: str                               # create | upload | metadata
    reason: str                               # why that, in words
    app_id: Optional[str] = None
    display_name: str = ""
    installer: str = ""                       # file name of the installer
    installer_missing: bool = False
    version_in_intune: Optional[str] = None   # the package this project has on record for the app
    version_new: Optional[str] = None         # what an upload would carry, where already known
    compared: bool = False                    # the app was read from Intune
    compare_note: str = ""                    # why it was not
    live: Optional[dict] = None               # {version, file_name, content_version, modified}
    metadata: List[dict] = field(default_factory=list)       # {field, label, change, before, after, note}
    assignment_mode: str = "none"             # new | replace | clear (all removed) | none | unknown
    assignments: List[dict] = field(default_factory=list)    # {change, intent, target, name, exclude, ...}
    scope_tags: str = ""                      # the recipe's, by name where known; "" = none named
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def uploads(self) -> bool:
        return self.action in ("create", "upload")

    def to_dict(self) -> dict:
        return asdict(self)


def expected_version(project: Project) -> Optional[str]:
    """The version a build of the project would get, if that is known without opening the installer."""
    from .sources import contents_primary
    return project.version or contents_primary(load_contents(project))[1]


def _decide(project: Project, state: dict, sign: Optional[bool], force_upload: bool, plan: PublishPlan) -> None:
    """action and reason, as publish_project would go."""
    from .workflow import missing_installer, needs_upload, uploaded_before

    app_id = project.intune.app_id
    recorded = uploaded_before(project)
    imported = bool(state.get("imported")) and not state.get("fingerprint")
    if not project.source.exists():
        plan.installer_missing = True
        if force_upload or not recorded:
            plan.action, plan.reason = ("upload" if app_id else "create"), "the installer file is missing"
            plan.errors.append(missing_installer(project))
            return
        plan.action, plan.reason = "metadata", "the installer file is missing"
        plan.warnings.append(f"installer not found ({project.source}): the package can't be rebuilt, so only "
                             f"metadata and assignments are updated (version {state.get('version')} stays in Intune)")
        return
    if not app_id:
        plan.action, plan.reason = "create", "the recipe has no appId yet"
        return
    if force_upload:
        plan.action, plan.reason = "upload", "Force upload is on"
        return
    try:
        changed = needs_upload(project, sign, cached=True)
    except PackagingError as exc:           # e.g. a signing identity that can't be resolved
        plan.action, plan.reason = "upload", "the package can't be compared with the last upload"
        plan.errors.append(str(exc))
        return
    if not changed:
        plan.action, plan.reason = "metadata", "the package is unchanged since the last upload"
    elif state.get("app_id") != app_id:
        plan.action, plan.reason = "upload", "no upload is on record for this app"
    elif imported:
        plan.action, plan.reason = "upload", "nothing was uploaded from this project since the import"
    else:
        plan.action, plan.reason = "upload", "the package inputs changed since the last upload"


def _text(value) -> str:
    return "" if value is None else str(value).replace("\r\n", "\n").strip()


def _minimum_os(value: str) -> str:
    parts = str(value).split(".")
    return f"{parts[0]}.{parts[1] if len(parts) > 1 else '0'}"


def _decoded(content: Optional[str]) -> Optional[bytes]:
    if not content:
        return None
    try:
        return base64.b64decode(content)
    except (binascii.Error, ValueError):
        return content.encode()


def metadata_changes(settings: IntuneSettings, live: dict) -> List[dict]:
    """App details that a publish would change: what macos.metadata_body sends against `live`."""
    from .importer import minimum_os
    from .intune.macos import metadata_body

    body = metadata_body(settings)
    rows: List[dict] = []

    def row(key, label, change, before="", after="", note=""):
        rows.append({"field": key, "label": label, "change": change, "before": before, "after": after, "note": note})

    for key, label in TEXT_FIELDS:
        before, after = _text(live.get(key)), _text(body.get(key))
        if before != after:
            row(key, label, "changed", before, after)
    before = minimum_os(live.get("minimumSupportedOperatingSystem")) or ""
    if before != _minimum_os(settings.minimum_os):
        row("minimumSupportedOperatingSystem", "Minimum macOS", "changed", before, _minimum_os(settings.minimum_os))
    detection = {False: "on", True: "ignored (any version counts as installed)"}
    if bool(live.get("ignoreVersionDetection")) != bool(settings.ignore_version_detection):
        row("ignoreVersionDetection", "Version detection", "changed",
            detection[bool(live.get("ignoreVersionDetection"))], detection[bool(settings.ignore_version_detection)])
    for key, label, part in FILE_FIELDS:
        mine, theirs = _decoded((body.get(key) or {}).get(part)), _decoded((live.get(key) or {}).get(part))
        if mine and not theirs:
            row(key, label, "added", note="new: the app has none in Intune")
        elif mine and mine != theirs:
            row(key, label, "changed", note="differs from the one in Intune, which is replaced")
        elif theirs and not mine and part == "scriptContent":
            row(key, label, "removed", note="not in the recipe: Publish removes it from the app in Intune")
    return rows


def assignment_changes(assignments: List[Assignment], checks: list, live: Optional[list],
                       names: Optional[Dict[str, str]] = None) -> List[dict]:
    """The recipe's assignments against the app's (`live`: Graph assignments, None = not known).

    change: add | keep | change (kept, but its filter goes) | remove | None (not compared).
    A recipe without assignments removes all the app has.
    """
    from .importer import parse_assignment
    from .intune.content import GUID

    names = dict(names or {})
    rows: List[dict] = []

    def row(change, intent, target, exclude, name=None, **extra):
        rows.append({"change": change, "intent": intent, "target": target, "exclude": bool(exclude),
                     "name": SPECIAL.get(target) or name or names.get(target), "summary": "", "note": "",
                     "level": "ok", "message": "", **extra})

    theirs = [parse_assignment(a) for a in live or []]

    def key(intent, group, exclude):
        return (intent, str(group).lower(), bool(exclude))

    open_ = {}                                    # key -> its live assignments not matched yet
    for t in theirs:
        open_.setdefault(key(t["intent"], t["group"] or t["kind"], t["exclude"]), []).append(t)
    for i, a in enumerate(assignments):
        check = checks[i] if i < len(checks) else None
        resolved = a.target if a.target in SPECIAL or GUID.match(a.target) else (check.group_id if check else None)
        extra = {"name": check.display_name, "summary": check.summary, "message": check.message,
                 "level": check.level} if check else {}
        if live is None:
            change, note = None, ""
        elif resolved is None:
            change, note = "add", ""             # an unresolved name: an error says so; nothing to compare with
        else:
            matches = open_.get(key(a.intent, resolved, a.exclude)) or []
            match = matches.pop(0) if matches else None
            change = "add" if match is None else "change" if match["filter"] else "keep"
            note = f"its assignment filter ({match['filter']}) is dropped: recipes don't hold filters" \
                if match and match["filter"] else ""
        row(change, a.intent, resolved or a.target, a.exclude, note=note, **extra)
    for left in open_.values():
        for t in left:
            row("remove", t["intent"], t["group"] or t["kind"], t["exclude"],
                note="not a target a recipe can hold" if not t["group"] else "")
    return rows


def _read_live(project: Project, graph, state: dict, plan: PublishPlan) -> Optional[dict]:
    """The app as Intune has it, with its assignments; None (and why, in the plan) if it can't be read."""
    from .intune.graph import GraphError, GraphUnavailable
    from .intune.macos import AppUnavailable, get_app

    try:
        app = get_app(graph, project.intune.app_id)
    except (GraphError, GraphUnavailable) as exc:
        plan.compare_note = f"the app could not be read from Intune: {exc}"
        return None
    except AppUnavailable as exc:               # no such app, or not a macOS PKG app: the publish would fail too
        plan.compare_note = str(exc)
        plan.errors.append(f"{exc}. To publish it as a new app, clear the Intune app id (Edit, then Intune).")
        return None
    plan.compared = True
    plan.live = {"version": app.get("primaryBundleVersion"), "file_name": app.get("fileName"),
                 "content_version": str(app["committedContentVersion"]) if app.get("committedContentVersion") else None,
                 "modified": app.get("lastModifiedDateTime")}
    recorded = state.get("content_version") if state.get("app_id") == project.intune.app_id else None
    if recorded and plan.live["content_version"] and str(recorded) != plan.live["content_version"]:
        plan.warnings.append(
            f"the package in Intune (content version {plan.live['content_version']}, {plan.live['version']}) is not "
            f"the one this project uploaded last (content version {recorded}, {state.get('version')}): it was "
            "replaced from somewhere else"
            + ("" if plan.uploads else ". Publish leaves it as it is"))
    return app


def publish_plan(project: Project, graph=None, sign: Optional[bool] = None,
                 force_upload: bool = False) -> PublishPlan:
    """What publish_project(project, graph, sign=..., force_upload=...) would do. Reads only."""
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    settings = project.intune
    state = load_state(project)
    plan = PublishPlan(action="metadata", reason="", app_id=settings.app_id, display_name=settings.display_name,
                       installer=project.source.name)
    _decide(project, state, sign, force_upload, plan)
    if settings.app_id and state.get("app_id") == settings.app_id:
        plan.version_in_intune = state.get("version")
    if plan.uploads and not plan.installer_missing:
        plan.version_new = expected_version(project)
    for message in import_warnings(project):
        plan.warnings.append(f"imported from Intune: {message}")

    checks: list = []
    app = None
    if graph is None:
        plan.compare_note = "not signed in"
    else:
        from .intune.groups import check_assignments, problems
        checks = check_assignments(graph, settings.assignments)
        errors, warnings = problems(checks)
        plan.errors += errors
        plan.warnings += warnings
        from .intune.scopetags import check_scope_tags, same_tags
        tags = check_scope_tags(graph, settings.scope_tags)
        plan.errors += tags.errors
        plan.warnings += tags.warnings
        plan.scope_tags = tags.labels(tags.ids)
        if settings.app_id:
            app = _read_live(project, graph, state, plan)
            if app is not None:
                plan.metadata = metadata_changes(settings, app)
                have = [str(t) for t in app.get("roleScopeTagIds") or []]
                if tags.ids and not tags.errors and not same_tags(tags.ids, have):
                    plan.metadata.append({"field": "roleScopeTagIds", "label": "Scope tags", "change": "changed",
                                          "before": tags.labels(have or ["0"]), "after": plan.scope_tags, "note": ""})
                if not plan.version_in_intune:
                    plan.version_in_intune = plan.live["version"]

    if not settings.app_id:
        plan.assignment_mode = "new" if settings.assignments else "none"
        plan.assignments = assignment_changes(settings.assignments, checks, [])
    else:
        live = app["assignments"] if app is not None else None
        plan.assignments = assignment_changes(settings.assignments, checks, live, _names(graph, live, checks))
        if live is None:
            plan.assignment_mode = "unknown"
            if not settings.assignments:
                plan.warnings.append("the recipe has no assignments: Publish removes any the app has in Intune")
        elif settings.assignments:
            plan.assignment_mode = "replace"
        elif live:
            plan.assignment_mode = "clear"
            plan.warnings.append(f"the recipe has no assignments: Publish removes all {len(live)} of the app in "
                                 "Intune, so it is no longer deployed to anyone")
        else:
            plan.assignment_mode = "none"
    return plan


def removals(project: Project, graph) -> List[str]:
    """What a publish would take away from the app in Intune because the recipe doesn't have it.

    An Intune script, and every assignment when the recipe has none: the two things a recipe removes by
    not naming them. For the command line, which publishes without showing the preview first. Reads
    only; nothing for a new app. An app that can't be read raises: the publish would fail on it too.
    """
    from .intune.macos import get_app

    settings = project.intune
    if not settings or not settings.app_id:
        return []
    app = get_app(graph, settings.app_id)
    gone = [f"the {m['label']}" for m in metadata_changes(settings, app) if m["change"] == "removed"]
    if app["assignments"] and not settings.assignments:
        count = len(app["assignments"])
        gone.append(f"all {count} assignment{'s' if count != 1 else ''}: the app is then deployed to nobody")
    return gone


def _names(graph, live: Optional[list], checks: list) -> Dict[str, str]:
    """Display names for the groups of the app's assignments in Intune (best effort)."""
    from .intune.content import group_names
    from .intune.graph import GraphError, GraphUnavailable

    known = {c.group_id: c.display_name for c in checks if c.group_id and c.display_name}
    ids = [t.get("groupId") for t in ((a.get("target") or {}) for a in live or []) if t.get("groupId")]
    missing = [i for i in ids if i not in known]
    if graph is not None and missing:
        try:
            known.update(group_names(graph, missing))
        except (GraphError, GraphUnavailable):
            pass                                  # the ids are shown instead
    return known


# -- as text (CLI: macpackager publish --dry-run) -------------------------------------------

_SIGNS = {"add": "+", "remove": "-", "keep": "=", "change": "~", None: " "}


def _target(row: dict) -> str:
    label = row["name"] or row["target"]
    return f"{label} (excluded)" if row["exclude"] else label


def render(plan: PublishPlan) -> List[str]:
    """The plan as lines of text."""
    what = {"create": "create a NEW app in Intune", "upload": f"upload a new package to '{plan.display_name}'",
            "metadata": f"update metadata and assignments of '{plan.display_name}' (no upload)"}[plan.action]
    lines = [f"publish would: {what}", f"because:       {plan.reason}"]
    if plan.app_id:
        lines.append(f"app:           {plan.app_id}")
    if plan.uploads:
        versions = " -> ".join(v for v in (plan.version_in_intune, plan.version_new or "(read from the installer)") if v)
        lines.append(f"package:       {plan.installer}, version {versions}")
    elif plan.version_in_intune:
        lines.append(f"package:       stays ({plan.version_in_intune})")
    if plan.action == "create" and plan.scope_tags:
        lines.append(f"scope tags:    {plan.scope_tags}")
    if plan.app_id and not plan.compared:
        lines.append(f"not compared with Intune: {plan.compare_note}")
    if plan.compared:
        lines.append("app details:   " + ("no changes" if not plan.metadata else ""))
        for m in plan.metadata:
            if m["before"] or m["after"]:
                lines.append(f"  {m['label']}: {m['before']!r} -> {m['after']!r}")
            else:
                lines.append(f"  {m['label']}: {m['note']}")
    heads = {"new": "assignments:", "replace": "assignments (replace the app's):",
             "unknown": "assignments (replace whatever the app has):", "none": "assignments:   none",
             "clear": "assignments:   none in the recipe, so all of the app's are removed:"}
    lines.append(heads[plan.assignment_mode])
    for a in plan.assignments:
        note = f"  ({a['note']})" if a["note"] else ""
        lines.append(f"  {_SIGNS[a['change']]} {a['intent']:<9} {_target(a)}{note}")
    lines += [f"warning: {w}" for w in plan.warnings]
    lines += [f"error: {e}" for e in plan.errors]
    return lines
