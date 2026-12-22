"""Scope tags of an app: which admins see it in Intune (role-based access control).

A recipe names them by id or by display name (`intune.scopeTags`). Setting them needs nothing
beyond the permission to change apps, but reading the tenant's list (names) needs
DeviceManagementRBAC.Read.All, which the app registration may not have. So that permission is
optional: ids are then sent unchecked, with a warning (Intune itself accepts an id that doesn't
exist; tried against the tenant, 2026-12-22), and only a name can't be used.

A recipe without scope tags leaves those of the app alone: they decide who may see the app,
and an admin may have set them in the portal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .graph import GraphClient, GraphError, GraphUnavailable

SCOPE_TAGS = "/deviceManagement/roleScopeTags"
DEFAULT_TAG = "0"            # the built-in tag "Default"; an app without any tag counts as having it
PERMISSION = "DeviceManagementRBAC.Read.All"


@dataclass
class ScopeTagCheck:
    ids: List[str] = field(default_factory=list)           # what is sent to Intune
    names: Dict[str, str] = field(default_factory=dict)    # id -> display name, where known
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def labels(self, ids: List[str]) -> str:
        return ", ".join(self.names.get(i) or ("Default" if i == DEFAULT_TAG else f"id {i}") for i in ids)


def list_scope_tags(graph: GraphClient) -> List[dict]:
    """The tenant's scope tags, by name. Raises GraphError (403) without the permission."""
    tags = [{"id": str(t["id"]), "displayName": t.get("displayName") or "", "description": t.get("description")}
            for t in graph.get_all(SCOPE_TAGS)]
    return sorted(tags, key=lambda t: t["displayName"].casefold())


def unavailable_reason(exc: Exception) -> str:
    if getattr(exc, "status", None) == 403:
        return f"the sign-in may not read scope tags (optional permission {PERMISSION}, see the README)"
    return str(exc)


def check_scope_tags(graph: GraphClient, wanted: List[str]) -> ScopeTagCheck:
    """Names to ids, and whether the ids exist. Asks Intune only when there is something to look up."""
    result = ScopeTagCheck()
    if not wanted:
        return result
    known: Optional[List[dict]] = None
    reason = ""
    try:
        known = list_scope_tags(graph)
        result.names = {t["id"]: t["displayName"] for t in known}
    except (GraphError, GraphUnavailable) as exc:
        reason = unavailable_reason(exc)
    for tag in wanted:
        if tag.isdigit():
            found = [tag] if known is None or tag == DEFAULT_TAG or tag in result.names else []
        elif known is None:
            result.errors.append(f"scope tag '{tag}' can't be looked up by name: {reason}. Use its id instead")
            continue
        else:
            found = [t["id"] for t in known if t["displayName"].casefold() == tag.casefold()]
        if not found:
            result.errors.append(f"there is no scope tag {'with the id' if tag.isdigit() else 'named'} '{tag}' in Intune")
        elif found[0] not in result.ids:
            result.ids.append(found[0])
    unchecked = [i for i in result.ids if known is None and i != DEFAULT_TAG]
    if unchecked:
        result.warnings.append(f"scope tag id {', '.join(unchecked)} could not be checked: {reason}. Intune accepts an "
                               "id that doesn't exist without an error, so make sure it is the right one")
    return result


def same_tags(a: List[str], b: List[str]) -> bool:
    return set(a or [DEFAULT_TAG]) == set(b or [DEFAULT_TAG])
