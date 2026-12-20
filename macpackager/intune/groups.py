"""Checks on assignment targets before publishing: the groups are looked up in Entra ID.

Assignments are the last Graph call of a publish, and some mistakes are accepted by
Intune without any error at all. So they are looked for up front:

- a group name that matches no group, or several (publish would fail at /assign);
- a group id that doesn't exist (deleted group, typo);
- `available` for a group of devices: Intune offers available apps to users only, but
  accepts such an assignment without a word (seen in the test tenant);
- excluding a device group from an assignment to users, or the other way round:
  Intune doesn't relate users to their devices, so that exclusion does nothing.

Whether a group holds users or devices is not a property of the group. A dynamic group
says it in its membership rule; for an assigned group one page of members is looked at.
Problems that make the publish fail are errors; the rest are warnings, because the
answer for an assigned group is a snapshot of its members and can be incomplete.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from ..project import Assignment
from .content import GUID, SPECIAL_TARGETS
from .graph import GraphClient, GraphError

GROUP_FIELDS = "id,displayName,groupTypes,membershipRule"
MEMBER_SAMPLE = 999          # the largest page Graph returns; enough to tell users from devices
SPECIAL_KINDS = {"allDevices": "device", "allUsers": "user"}
assert set(SPECIAL_KINDS) == set(SPECIAL_TARGETS)


@dataclass
class GroupCheck:
    index: int                          # position in the list of assignments
    intent: str
    target: str                         # as written in the recipe: id, name, allDevices, allUsers
    exclude: bool = False
    level: str = "ok"                   # ok | warning | error | unchecked (the lookup itself failed)
    message: str = ""                   # the problem, if any
    group_id: Optional[str] = None
    display_name: Optional[str] = None
    kind: Optional[str] = None          # device | user | mixed | empty; None = unknown
    summary: str = ""                   # e.g. "dynamic device group", "12 users"

    @property
    def label(self) -> str:
        return self.display_name or self.target

    def to_dict(self) -> dict:
        return asdict(self)


def _find(graph: GraphClient, target: str) -> Tuple[Optional[dict], str]:
    """(group, "") for a group id or display name, or (None, why there isn't exactly one)."""
    if GUID.match(target):
        try:
            return graph.get(f"/groups/{target}?$select={GROUP_FIELDS}") or {}, ""
        except GraphError as exc:
            if exc.status != 404:
                raise
            return None, f"group {target} was not found in Entra ID (deleted, or a typo in the id)"
    safe = target.replace("'", "''")
    found = (graph.get(f"/groups?$filter=displayName eq '{quote(safe)}'&$select={GROUP_FIELDS}") or {}).get("value", [])
    if not found:
        return None, f"no group is named '{target}' in Entra ID"
    if len(found) > 1:
        return None, f"{len(found)} groups are named '{target}': use the object id of the one you mean"
    return found[0], ""


def _count(n: int, word: str, more: bool) -> str:
    return f"{n}{'+' if more else ''} {word}{'' if n == 1 and not more else 's'}"


def _members(graph: GraphClient, group_id: str) -> Tuple[Optional[str], str]:
    """(kind, summary) from one page of the group's members, nested groups included."""
    page = graph.get(f"/groups/{group_id}/transitiveMembers?$select=id&$top={MEMBER_SAMPLE}") or {}
    types = [str(m.get("@odata.type", "")).rsplit(".", 1)[-1] for m in page.get("value", [])]
    users, devices = types.count("user"), types.count("device")
    more = bool(page.get("@odata.nextLink"))
    parts = [_count(n, word, more) for n, word in ((users, "user"), (devices, "device")) if n]
    if users and devices:
        return "mixed", ", ".join(parts)
    if users or devices:
        return ("user" if users else "device"), parts[0]
    return (None, "") if more else ("empty", "no members")


def _describe(graph: GraphClient, group: dict, group_id: str) -> Tuple[Optional[str], str]:
    rule = group.get("membershipRule") or ""
    if "DynamicMembership" in (group.get("groupTypes") or []):
        for kind in ("device", "user"):
            if re.search(rf"\b{kind}\.", rule, re.I):
                return kind, f"dynamic {kind} group"
    try:
        return _members(graph, group_id)
    except GraphError:
        return None, ""          # the group exists; what it holds stays unknown


def _inspect(graph: GraphClient, target: str) -> dict:
    """What is known about one group target, as GroupCheck fields."""
    try:
        group, problem = _find(graph, target)
    except GraphError as exc:
        hint = " (the sign-in needs the Group.Read.All permission)" if exc.status == 403 else ""
        return {"level": "unchecked", "message": f"could not check group '{target}'{hint}: {exc}"}
    if group is None:
        return {"level": "error", "message": problem}
    group_id = group.get("id") or target
    kind, summary = _describe(graph, group, group_id)
    return {"group_id": group_id, "display_name": group.get("displayName"), "kind": kind, "summary": summary}


def check_assignments(graph: GraphClient, assignments: List[Assignment]) -> List[GroupCheck]:
    """One GroupCheck per assignment, in the same order. Never raises for a single group."""
    checks: List[GroupCheck] = []
    seen: Dict[str, dict] = {}
    for i, a in enumerate(assignments):
        check = GroupCheck(i, a.intent, a.target, a.exclude)
        if a.target in SPECIAL_KINDS:
            check.kind = SPECIAL_KINDS[a.target]
        else:
            if a.target not in seen:
                seen[a.target] = _inspect(graph, a.target)
            for key, value in seen[a.target].items():
                setattr(check, key, value)
        checks.append(check)

    for c in checks:
        if c.level != "ok" or c.exclude:
            continue
        if c.intent == "available" and c.kind == "device" and c.target not in SPECIAL_KINDS:
            c.level = "warning"
            c.message = (f"'{c.label}' holds devices only. Intune offers available apps to users, so nobody "
                         "would see this app in Company Portal: use a user group.")

    for c in checks:
        if c.level != "ok" or not c.exclude or c.kind not in ("device", "user"):
            continue
        other = "user" if c.kind == "device" else "device"
        included = {o.kind for o in checks if not o.exclude and o.intent == c.intent and o.level != "error"}
        if included == {other}:
            c.level = "warning"
            c.message = (f"excluding '{c.label}' has no effect: it holds {c.kind}s, but this app is {c.intent} "
                         f"for {other}s, and Intune doesn't relate users to their devices. Exclude a {other} "
                         "group instead.")
    return checks


def problems(checks: List[GroupCheck]) -> Tuple[List[str], List[str]]:
    """(errors, warnings) as messages, each once."""
    errors = list(dict.fromkeys(c.message for c in checks if c.level == "error"))
    warnings = list(dict.fromkeys(c.message for c in checks if c.level in ("warning", "unchecked")))
    return errors, warnings
