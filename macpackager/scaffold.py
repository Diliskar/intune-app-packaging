"""Create new projects from an installer (CLI `init` and the web UI's new-package wizard).

  info = inspect_installer(source, prefix, icon_out=...)   # detect + suggest values
  create_project(project_dir, source=..., name=..., ...)   # write folder + recipe.yaml
"""
from __future__ import annotations

import json
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Iterable, Optional

from .project import Project
from .sources import SourceInfo, describe_contents, extract_app_icon, open_source
from .util import PackagingError, log

DEFAULT_PREFIX = "com.example.pkg"
PREFIX_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9_-]+)+$")

RECIPE_TEMPLATE = """\
# macpackager project - edit and run: macpackager build {dir}
name: {name}
source: {source}
{download}{updates}identifier: {identifier}     # package id of the generated pkg
# version: {version}          # defaults to the app version found in the source
# app_install_dir: /Applications

# Extra files to add to the package (like dragging files into Composer).
# dest is the absolute path on the target Mac. mode must be a quoted string.
files:
#  - src: files/com.example.plist
#    dest: /Library/Preferences/com.example.plist
#    mode: "0644"

# Scripts run by macOS Installer as part of the pkg.
scripts:
#  preinstall: scripts/preinstall.sh
#  postinstall: scripts/postinstall.sh

# Signing follows the global default (macpackager config show).
# Uncomment to override it for this package only:
# signing:
#   enabled: true            # true = always sign, false = never sign
#   identity: "Developer ID Installer: Example Corp (TEAMID)"   # optional, overrides the global identity

intune:
  displayName: {display_name}
  publisher: {publisher}
  description: {description}
  minimumOS: "13.0"
  ignoreVersionDetection: false
  # appId: <existing Intune app id>     # set to update this app instead of creating one
  # icon: files/icon.png                # defaults to the app icon
  # preInstallScript: scripts/intune-pre.sh    # run by the Intune agent
  # postInstallScript: scripts/intune-post.sh
  # scopeTags: ["Berlin"]               # names or ids; left out: the app's tags stay as they are
  assignments:
  #  - intent: required          # required | available | uninstall
  #    group: "Mac - Pilot"      # group name or object id, or allDevices / allUsers
"""

# Plain scalars start with a letter (or a path): "12:30", "0x1F" or "1_000" would be read as numbers.
_PLAIN = re.compile(r"^[A-Za-z/~][A-Za-z0-9 ._/()+,@~-]*$")
_YAML_SPECIAL = re.compile(r"^(true|false|yes|no|on|off|null|~|[-+]?[0-9][0-9._eE+-]*)$", re.I)


def yaml_scalar(value: str) -> str:
    """A YAML-safe rendering of a string: plain when unambiguous, else double-quoted."""
    value = str(value)
    if value and _PLAIN.match(value) and not _YAML_SPECIAL.match(value) and not value.endswith(" ") \
            and ": " not in value and " #" not in value:
        return value
    return json.dumps(value, ensure_ascii=False)  # JSON strings are valid YAML double-quoted scalars


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower()) or "app"


def _strip_version(name: str) -> str:
    return re.sub(r"[-_ ]?v?\d+(\.\d+)+.*$", "", name) or name


def suggest(src: SourceInfo, source: Path, prefix: Optional[str] = None) -> dict:
    """Suggested project values for an opened source (name, identifier, version, publisher...)."""
    primary = src.primary_bundle
    # The app's own name ("Google Chrome") beats the download's file name ("GoogleChrome.pkg").
    name = Path(primary.install_path).stem if primary else source.stem
    name = _strip_version(name)
    version = primary.version if primary else (src.pkg_version or "1.0")
    bundle_id = primary.bundle_id if primary else (src.pkg_identifier or "")
    publisher = bundle_id.split(".")[1].capitalize() if bundle_id.count(".") >= 2 else "Unknown"
    slug = slugify(name)
    return {"name": name, "folder": slug, "identifier": f"{prefix or DEFAULT_PREFIX}.{slug}",
            "version": version, "bundle_id": bundle_id, "publisher": publisher}


def inspect_installer(source: Path, prefix: Optional[str] = None, icon_out: Optional[Path] = None) -> dict:
    """Open a .dmg/.pkg/.app, describe it and suggest project values. May take a while (mounts/expands)."""
    source = Path(source).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="macpkg-inspect-") as tmp, open_source(source, Path(tmp)) as src:
        icon = None
        if icon_out is not None and src.kind == "app":
            try:
                icon = extract_app_icon(src.path, icon_out)
            except PackagingError as exc:
                log.info("no icon: %s", exc)
        top = [b for b in src.bundles if b.is_top_level_app]
        return {
            "source": str(source),
            "source_type": source.suffix.lower().lstrip("."),
            "kind": src.kind,                         # app | pkg (what's inside a dmg)
            "inner": src.path.name,
            "is_distribution": src.is_distribution,
            "pkg_identifier": src.pkg_identifier,
            "pkg_version": src.pkg_version,
            "apps": [{"bundle_id": b.bundle_id, "version": b.version, "install_path": b.install_path} for b in top],
            "icon": str(icon) if icon else None,
            "contents": describe_contents(src),
            "suggested": suggest(src, source, prefix),
        }


def suggested_prefix(identifiers: Iterable[str]) -> Optional[str]:
    """The most common '<prefix>' of existing '<prefix>.<app>' package identifiers."""
    prefixes = [i.rsplit(".", 1)[0] for i in identifiers if i and i.count(".") >= 2]
    return Counter(prefixes).most_common(1)[0][0] if prefixes else None


def render_template(project_dir: Path, *, name: str, source: str, identifier: str, version: str = "1.0",
                    publisher: str = "Unknown", display_name: Optional[str] = None,
                    description: Optional[str] = None, download_url: Optional[str] = None,
                    feed_url: Optional[str] = None) -> str:
    # The link the installer was downloaded from; without one the key is left out (no commented
    # example: a link can't be guessed, and Update… writes the key when one is used).
    download = (f"download:                  # where the installer comes from; Update… can fetch the next version there\n"
                f"  url: {yaml_scalar(download_url)}\n") if download_url else ""
    # The app's own update feed, when the installer names one (sources.read_feed_url).
    updates = (f"updates:                   # where new versions are looked for; a check never changes anything\n"
               f"  sparkle: {yaml_scalar(feed_url)}\n") if feed_url else ""
    return RECIPE_TEMPLATE.format(
        download=download, updates=updates,
        dir=project_dir, name=yaml_scalar(name), source=yaml_scalar(source), identifier=yaml_scalar(identifier),
        version=version, publisher=yaml_scalar(publisher or "Unknown"),
        display_name=yaml_scalar(display_name or name), description=yaml_scalar(description or name))


def create_project(project_dir: Path, *, name: str, source: str, identifier: str, version: str = "1.0",
                   publisher: str = "Unknown", display_name: Optional[str] = None,
                   description: Optional[str] = None, download_url: Optional[str] = None,
                   feed_url: Optional[str] = None) -> Project:
    """Create project_dir with files/, scripts/ and a commented recipe.yaml (validated)."""
    from .recipe_io import write_text_validated

    name = name.strip()
    if not name:
        raise PackagingError("name is required")
    if not IDENTIFIER_RE.match(identifier):
        raise PackagingError(f"invalid package identifier: {identifier!r} (e.g. com.example.pkg.app)")
    recipe = project_dir / "recipe.yaml"
    if recipe.exists():
        raise PackagingError(f"{recipe} already exists")
    (project_dir / "files").mkdir(parents=True, exist_ok=True)
    (project_dir / "scripts").mkdir(exist_ok=True)
    text = render_template(project_dir, name=name, source=source, identifier=identifier, version=version,
                           publisher=publisher, display_name=display_name, description=description,
                           download_url=download_url, feed_url=feed_url)
    return write_text_validated(recipe, text)
