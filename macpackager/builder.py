"""Build a flat distribution .pkg from a source plus extra files and scripts.

Layout of what we build:

    <Name>-<version>.pkg            (productbuild distribution archive)
      ├── vendor component(s)       only when the source was a .pkg
      └── <identifier>.pkg          our component: app payload (if source was an
                                    .app/.dmg), extra files, pre/postinstall

When the source is a .pkg and nothing was added, the vendor pkg is passed
through untouched so its signature is preserved.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from .config import installer_identities
from .events import ProgressLike, Reporter, as_reporter
from .project import Project
from .sources import BundleInfo, SourceInfo, describe_contents, extract_app_icon, open_source
from .steps import assemble, copy_file, deliver, ditto, pkgbuild, tree_size
from .util import PackagingError, log, run


@dataclass
class BuildResult:
    pkg_path: Path
    version: str
    bundles: List[BundleInfo]  # top-level apps, used for Intune detection
    pkg_identifier: str
    passthrough: bool = False
    icon_png: Optional[Path] = None
    components: List[str] = field(default_factory=list)
    signed_by: Optional[str] = None  # our signing identity; None if unsigned or passthrough
    contents: Optional[dict] = None  # sources.describe_contents() of the installer

    @property
    def primary_bundle(self) -> Optional[BundleInfo]:
        return self.bundles[0] if self.bundles else None


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "package"


def _copy(src: Path, dest: Path, reporter: Reporter, root: Optional[Path] = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if root is not None:
        # Intermediate dirs (/Applications, /Library/...) map onto existing system
        # folders. Force 755 so a restrictive umask can't break their permissions.
        d = dest.parent
        while True:
            d.chmod(0o755)
            if d == root:
                break
            d = d.parent
    ditto(src, dest, reporter)


def _make_non_relocatable(root: Path, plist_path: Path) -> bool:
    """Write a component plist that disables bundle relocation.

    Without this, Installer "follows" an existing copy of the app anywhere on
    disk (e.g. a dev build in ~/Downloads) and updates that instead.
    Returns False if the payload has no bundles.
    """
    run(["/usr/bin/pkgbuild", "--analyze", "--root", str(root), str(plist_path)])
    with plist_path.open("rb") as fh:
        components = plistlib.load(fh)
    if not components:
        return False

    def fix(entries):
        for entry in entries:
            entry["BundleIsRelocatable"] = False
            fix(entry.get("ChildBundles", []))

    fix(components)
    with plist_path.open("wb") as fh:
        plistlib.dump(components, fh)
    return True


def _strip_quarantine(root: Path) -> None:
    """Remove com.apple.quarantine from everything staged.

    Apps copied out of a downloaded DMG (and downloaded extra files) inherit the
    quarantine flag; shipping it would trigger a Gatekeeper prompt on every Mac.
    """
    # xattr exits non-zero for files without the attribute; that's expected.
    run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(root)], check=False)


def _stage_scripts(project: Project, scripts_dir: Path) -> bool:
    found = False
    for name, src in (("preinstall", project.preinstall), ("postinstall", project.postinstall)):
        if src:
            scripts_dir.mkdir(parents=True, exist_ok=True)
            dest = scripts_dir / name
            shutil.copy2(src, dest)
            dest.chmod(0o755)
            found = True
    return found


def _stage_files(project: Project, root: Path, reporter: Reporter) -> None:
    for item in project.files:
        dest = root / item.dest.lstrip("/")
        log.info("adding %s -> %s", item.src.name, item.dest)
        _copy(item.src, dest, reporter, root)
        if item.mode is not None:
            targets = [dest] if dest.is_file() else [Path(d) / f for d, _, fs in os.walk(dest) for f in fs]
            for t in targets:
                t.chmod(item.mode)


def _flatten_vendor_components(src: SourceInfo, out_dir: Path, reporter: Reporter) -> List[Path]:
    """Turn the vendor's pkg into flat component pkgs that productbuild can combine."""
    if not src.is_distribution:
        dest = out_dir / src.path.name
        copy_file(src.path, dest, reporter)
        return [dest]
    flattened = []
    for comp in src.expanded_components:
        dest = out_dir / comp.name
        assemble(["/usr/sbin/pkgutil", "--flatten", str(comp), str(dest)], tree_size(comp), reporter)
        flattened.append(dest)
    return flattened


def check_identity(identity: str) -> None:
    """Fail before building if the signing identity isn't in the keychain."""
    available = installer_identities()
    if re.fullmatch(r"[0-9A-Fa-f]{40}", identity) or any(identity in i for i in available):
        return
    raise PackagingError(
        f"signing identity not found in keychain: {identity!r}. "
        f"Available Developer ID Installer identities: {', '.join(available) or 'none'}")


def build(project: Project, out_dir: Path, keep_workdir: bool = False,
          sign_identity: Optional[str] = None, progress: ProgressLike = None) -> BuildResult:
    """Build the project. sign_identity: Developer ID Installer identity, or None for unsigned.

    The package is made in a temporary folder and only then put into out_dir, so a build that
    fails or is cancelled leaves an earlier package there as it was.
    """
    reporter = as_reporter(progress)
    if sign_identity:
        check_identity(sign_identity)
    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="macpkg-build-"))
    log.debug("workdir %s", work)
    try:
        with open_source(project.source, work, project.app_install_dir, reporter) as src:
            result = _build(project, src, work, sign_identity, reporter)
            result.contents = describe_contents(src)
        if result.icon_png:
            result.icon_png = _deliver(result.icon_png, out_dir, reporter)
        result.pkg_path = _deliver(result.pkg_path, out_dir, reporter)      # last: with it the build is done
        log.info("built %s", result.pkg_path)
        return result
    finally:
        if keep_workdir:
            log.info("kept workdir %s", work)
        else:
            shutil.rmtree(work, ignore_errors=True)


def _deliver(built: Path, out_dir: Path, reporter: Reporter) -> Path:
    dest = out_dir / built.name
    deliver(built, dest, reporter)
    return dest


def _build(project: Project, src: SourceInfo, work: Path, sign_identity: Optional[str],
           reporter: Reporter) -> BuildResult:
    """Make the package (and the icon) in work/out."""
    out_dir = work / "out"
    out_dir.mkdir()
    top_apps = [b for b in src.bundles if b.is_top_level_app]
    primary = top_apps[0] if top_apps else None
    version = project.version or (primary.version if primary else None) or src.pkg_version or "1.0"
    out_pkg = out_dir / f"{_safe(project.name)}-{_safe(version)}.pkg"

    icon = None
    if src.kind == "app":
        icon = extract_app_icon(src.path, out_dir / f"{_safe(project.name)}.png")

    # 1. Vendor pkg with no changes: ship as-is (keeps vendor signature).
    if src.kind == "pkg" and not project.has_customisations:
        log.info("no customisations: passing vendor pkg through unchanged")
        if sign_identity:
            log.info("not re-signing: the vendor signature is kept")
        copy_file(src.path, out_pkg, reporter)
        return BuildResult(out_pkg, version, top_apps, src.pkg_identifier or project.identifier,
                           passthrough=True, icon_png=icon)

    components_dir = work / "components"
    components_dir.mkdir()
    components: List[Path] = []

    # 2. Vendor components first, so our files/scripts land on top of them.
    if src.kind == "pkg":
        components += _flatten_vendor_components(src, components_dir, reporter)

    # 3. Our component: app payload + extra files + scripts.
    root = work / "root"
    root.mkdir()
    if src.kind == "app":
        _copy(src.path, root / project.app_install_dir.lstrip("/") / src.path.name, reporter, root)
    _stage_files(project, root, reporter)
    _strip_quarantine(root)
    has_scripts = _stage_scripts(project, work / "scripts")
    has_payload = any(root.iterdir())

    if has_payload or has_scripts:
        comp_pkg = components_dir / f"{project.identifier}.pkg"
        cmd = ["/usr/bin/pkgbuild", "--identifier", project.identifier, "--version", version]
        if has_payload:
            cmd += ["--root", str(root), "--install-location", "/", "--ownership", "recommended"]
            comp_plist = work / "component.plist"
            if _make_non_relocatable(root, comp_plist):
                cmd += ["--component-plist", str(comp_plist)]
        else:
            cmd += ["--nopayload"]
        if has_scripts:
            cmd += ["--scripts", str(work / "scripts")]
        pkgbuild(cmd + [str(comp_pkg)], root if has_payload else None, reporter)
        components.append(comp_pkg)

    # 4. Wrap everything in a distribution archive.
    dist = work / "distribution.xml"
    synth = ["/usr/bin/productbuild", "--synthesize"]
    for c in components:
        synth += ["--package", str(c)]
    run(synth + [str(dist)])

    cmd = ["/usr/bin/productbuild", "--distribution", str(dist), "--package-path", str(components_dir)]
    if sign_identity:
        cmd += ["--sign", sign_identity]
    assemble(cmd + [str(out_pkg)], tree_size(components_dir), reporter)
    out_pkg.chmod(out_pkg.stat().st_mode | stat.S_IRGRP | stat.S_IROTH)

    return BuildResult(out_pkg, version, top_apps, project.identifier,
                       icon_png=icon, components=[c.name for c in components], signed_by=sign_identity)
