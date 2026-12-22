"""Write recipe.yaml files without destroying what humans put in them.

Recipes are edited both by hand and by tools (the web UI, appId write-back),
so writes go through ruamel.yaml in round-trip mode: comments, key order and
quoting are kept. Every write is validated with `load_project` before it
replaces the file, so a tool can never leave an invalid recipe behind.

Format rules kept on write (see HANDOVER.md):
  - files[].mode is always a quoted string ("0644"); unquoted YAML octal is ambiguous
  - minimumOS / version / group / scope tag values are quoted strings (13.0 would become a float)
  - empty `files` / `assignments` are written as `files:` (null), never `[]`
  - a string that YAML 1.1 reads as something else (yes, no, on, 12:30, 010) is quoted:
    ruamel writes YAML 1.2, where those are plain strings, but recipes are read with PyYAML
"""
from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import Any, List, Optional

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .project import Project, load_project
from .util import PackagingError

# Canonical key order, used to place keys that don't exist in the file yet.
KEY_ORDER = {
    (): ["name", "source", "download", "updates", "identifier", "version", "app_install_dir", "files", "scripts",
         "signing", "intune"],
    ("download",): ["url"],
    ("updates",): ["sparkle", "cask"],
    ("intune",): ["displayName", "publisher", "description", "minimumOS", "ignoreVersionDetection", "appId",
                  "icon", "preInstallScript", "postInstallScript", "developer", "owner", "notes",
                  "informationUrl", "privacyUrl", "scopeTags", "assignments"],
    ("files", "*"): ["src", "dest", "mode"],
    ("intune", "assignments", "*"): ["intent", "group", "exclude"],
    ("scripts",): ["preinstall", "postinstall"],
    ("signing",): ["enabled", "identity"],
}
QUOTED = {("version",), ("files", "*", "mode"), ("intune", "minimumOS"), ("intune", "assignments", "*", "group"),
          ("intune", "scopeTags", "*")}
NULL_WHEN_EMPTY = {("files",), ("intune", "assignments")}


def _yaml() -> YAML:
    y = YAML()  # round-trip
    y.preserve_quotes = True
    y.width = 4096  # never wrap long lines (paths, descriptions)
    y.indent(mapping=2, sequence=4, offset=2)
    return y


_YAML11 = yaml.resolver.Resolver()


def _reads_as_string(value: str) -> bool:
    """Would load_project (PyYAML, YAML 1.1) read the plain scalar `value` as a string?"""
    return _YAML11.resolve(yaml.ScalarNode, value, (True, False)) == "tag:yaml.org,2002:str"


def _generic(path: tuple) -> tuple:
    """('files', 0, 'mode') -> ('files', '*', 'mode')"""
    return tuple("*" if isinstance(p, int) else p for p in path)


def _convert(value: Any, path: tuple) -> Any:
    """Plain Python value -> ruamel node, applying the format rules."""
    g = _generic(path)
    if isinstance(value, dict):
        cm = CommentedMap()
        for k, v in value.items():
            if v is not None:
                cm[k] = _convert(v, path + (k,))
        return cm
    if isinstance(value, (list, tuple)):
        if not value and g in NULL_WHEN_EMPTY:
            return None
        seq = CommentedSeq()
        for i, v in enumerate(value):
            seq.append(_convert(v, path + (i,)))
        return seq
    if g in QUOTED and value is not None and not isinstance(value, bool):
        return DoubleQuotedScalarString(str(value))
    if isinstance(value, str) and "\n" not in value and not _reads_as_string(value):
        return DoubleQuotedScalarString(value)
    return value


def _insert_key(cm: CommentedMap, key: str, value: Any, path: tuple) -> None:
    order = KEY_ORDER.get(_generic(path))
    if order and key in order:
        before = order[:order.index(key)]
        positions = [i for i, k in enumerate(cm.keys()) if k in before]
        if positions:
            cm.insert(positions[-1] + 1, key, value)
            return
        if any(k in order for k in cm.keys()):
            cm.insert(0, key, value)
            return
    cm[key] = value


def _merge_map(cm: CommentedMap, data: dict, path: tuple) -> None:
    # Missing or None → remove the key; but a key that is already null in the file
    # (e.g. a bare `assignments:` with commented examples below it) stays as it is.
    for key in [k for k in cm.keys() if k not in data or (data[k] is None and cm[k] is not None)]:
        del cm[key]
    for key, value in data.items():
        if value is None:
            continue
        sub = path + (key,)
        if key in cm:
            cm[key] = _merge_value(cm[key], value, sub)
        else:
            _insert_key(cm, key, _convert(value, sub), path)


def _merge_seq(seq: CommentedSeq, data: list, path: tuple) -> CommentedSeq:
    # Merge index-wise so comments on unchanged entries survive.
    for i, value in enumerate(data):
        if i < len(seq):
            seq[i] = _merge_value(seq[i], value, path + (i,))
        else:
            seq.append(_convert(value, path + (i,)))
    del seq[len(data):]
    return seq


def _merge_value(old: Any, new: Any, path: tuple) -> Any:
    if isinstance(old, CommentedMap) and isinstance(new, dict):
        _merge_map(old, new, path)
        return old
    if isinstance(old, CommentedSeq) and isinstance(new, (list, tuple)) and new:
        return _merge_seq(old, list(new), path)
    if not isinstance(new, (dict, list, tuple)) and old == new and isinstance(old, bool) == isinstance(new, bool):
        return old  # unchanged scalar: keep its original quoting style
    if isinstance(old, (int, float)) and not isinstance(old, bool) and isinstance(new, str) and str(old) == new:
        return old  # e.g. `version: 1.2` read as a number and sent back as "1.2": unchanged
    return _convert(new, path)


def _load_rt(recipe: Path) -> CommentedMap:
    if not recipe.exists():
        return CommentedMap()
    try:
        data = _yaml().load(recipe.read_text())
    except YAMLError as exc:
        raise PackagingError(f"{recipe.name} is not valid YAML: {exc}")
    if data is None:
        return CommentedMap()
    if not isinstance(data, CommentedMap):
        raise PackagingError(f"{recipe} is not a YAML mapping")
    return data


def _dump(doc: CommentedMap) -> str:
    buf = io.StringIO()
    _yaml().dump(doc, buf)
    return buf.getvalue()


def recipe_file(path: Path) -> Path:
    path = Path(path).expanduser().resolve()
    return path / "recipe.yaml" if path.is_dir() else path


def read_recipe(path: Path) -> dict:
    """The recipe as plain data (JSON-serialisable), exactly as written in the file."""
    doc = _load_rt(recipe_file(path))
    return _plain(doc)


def _plain(node: Any) -> Any:
    if isinstance(node, dict):
        return {str(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    if isinstance(node, str):
        return str(node)
    return node


def render_recipe(path: Path, data: dict) -> str:
    """The YAML text `save_recipe(path, data)` would write (for diff previews)."""
    doc = _load_rt(recipe_file(path))
    _merge_map(doc, data, ())
    return _dump(doc)


def validate_text(recipe: Path, text: str) -> Project:
    """Parse and validate `text` as if it were `recipe` (relative paths resolve the same). No write."""
    recipe = recipe_file(recipe)
    recipe.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".recipe-", suffix=".yaml", dir=str(recipe.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        project = load_project(Path(tmp))
    finally:
        os.unlink(tmp)
    project.recipe = recipe
    return project


def write_text_validated(recipe: Path, text: str) -> Project:
    """Validate `text` as a recipe in recipe's folder, then atomically replace the file."""
    recipe.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".recipe-", suffix=".yaml", dir=str(recipe.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        project = load_project(Path(tmp))  # relative paths resolve against the same folder
        if recipe.exists():
            os.chmod(tmp, recipe.stat().st_mode & 0o777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, recipe)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    project.recipe = recipe
    return project


def save_recipe(path: Path, data: dict) -> Project:
    """Replace the recipe's content with `data` (plain dict, full recipe), keeping comments.

    Keys missing from `data` (or set to None) are removed. Creates the file if needed.
    Raises PackagingError, leaving the file untouched, if the result is not a valid recipe.
    """
    recipe = recipe_file(path)
    return write_text_validated(recipe, render_recipe(recipe, data))


def set_value(path: Path, keys: List[str], value: Optional[Any]) -> Project:
    """Set (or with None, remove) a single nested key, e.g. ["intune", "appId"]."""
    recipe = recipe_file(path)
    doc = _load_rt(recipe)
    node = doc
    for i, key in enumerate(keys[:-1]):
        if not isinstance(node.get(key), CommentedMap):
            _insert_key(node, key, CommentedMap(), tuple(keys[:i]))
        node = node[key]
    last, parent = keys[-1], tuple(keys[:-1])
    if value is None:
        node.pop(last, None)
    elif last in node:
        node[last] = _merge_value(node[last], value, parent + (last,))
    else:
        _insert_key(node, last, _convert(value, parent + (last,)), parent)
    return write_text_validated(recipe, _dump(doc))


def set_update_source(path: Path, kind: Optional[str], ref: Optional[str] = None) -> Project:
    """Name where new versions are looked for (`updates: <kind>: <ref>`), or with None nowhere.
    One source at a time: another one that was named before goes."""
    return set_value(path, ["updates"], {kind: ref} if kind and ref else None)


def set_app_id(path: Path, app_id: str) -> Project:
    """Store the Intune app id after the first publish, so the next publish updates that app."""
    return set_value(path, ["intune", "appId"], app_id)


def clear_app_id(path: Path) -> Project:
    """Forget the Intune app (it was deleted), so the next publish creates a new one."""
    return set_value(path, ["intune", "appId"], None)
