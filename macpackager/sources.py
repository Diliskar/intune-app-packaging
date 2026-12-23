"""Inspect installer sources: .dmg, .app, .pkg, and a .zip that holds one of them.

A source is opened as a context manager because a DMG has to stay mounted
while the builder copies the app out of it (and an unpacked archive has to stay there).
"""
from __future__ import annotations

import contextlib
import plistlib
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional

from .events import Reporter
from .steps import tracked_run
from .util import PackagingError, check_cancelled, log, run


@dataclass
class BundleInfo:
    bundle_id: str
    version: str       # CFBundleShortVersionString, what people see and what Intune detects the app by
    install_path: str  # absolute path on the target Mac, e.g. /Applications/Foo.app
    # CFBundleVersion, where the bundle has one. For some apps the long form of `version`
    # (Rhino 8: 8.38 and 8.38.26343.13002), for others a count of builds (112).
    build: Optional[str] = None

    @property
    def is_top_level_app(self) -> bool:
        # An .app that is not nested inside another bundle.
        parts = self.install_path.rstrip("/").split("/")
        return parts[-1].endswith(".app") and not any(p.endswith(".app") for p in parts[:-1])


@dataclass
class SourceInfo:
    kind: str  # "app" or "pkg"
    path: Path  # the .app or .pkg (inside the mounted DMG if the source was one)
    bundles: List[BundleInfo] = field(default_factory=list)
    pkg_identifier: Optional[str] = None
    pkg_version: Optional[str] = None
    is_distribution: bool = False
    # For distribution pkgs: expanded component directories (in a temp dir).
    expanded_components: List[Path] = field(default_factory=list)
    # Who signed the app or pkg: {"team_id", "name"}; None when unsigned or unknown (read_signer).
    signer: Optional[dict] = None
    # The app's own update feed (Sparkle: SUFeedURL in its Info.plist); None when it names none.
    feed_url: Optional[str] = None

    @property
    def primary_bundle(self) -> Optional[BundleInfo]:
        apps = [b for b in self.bundles if b.is_top_level_app]
        return apps[0] if apps else None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["path"] = str(self.path)
        d["expanded_components"] = [str(p) for p in self.expanded_components]
        return d


def describe_contents(src: SourceInfo) -> dict:
    """What the installer puts on the Mac, as far as its metadata says (for the payload tree).

    kind "app": the app itself, installed into the recipe's app_install_dir (`inner` is its
    name; the folder is the recipe's business). kind "pkg": the bundles its components
    declare, at their install paths. A pkg can install more than that (plain files aren't
    declared anywhere short of reading its payload), so this is context, not an inventory.
    """
    paths = [b.install_path.rstrip("/") for b in src.bundles]
    outer = [b for b in src.bundles
             if not any(b.install_path.rstrip("/").startswith(p + "/") for p in paths)]
    return {"kind": src.kind, "inner": src.path.name, "pkg_identifier": src.pkg_identifier,
            "pkg_version": src.pkg_version, "signer": src.signer, "feed": src.feed_url,
            "items": [{"path": b.install_path.rstrip("/"), "bundle_id": b.bundle_id, "version": b.version,
                       "build": b.build} for b in outer]}


def contents_primary(contents: Optional[dict]) -> tuple:
    """(bundle id, version) a build of an installer with these contents would be detected by:
    its first app, else the pkg's own identifier and version. (None, None) if unknown."""
    if not contents:
        return None, None
    for item in contents.get("items") or []:
        if str(item.get("path", "")).endswith(".app"):
            return item.get("bundle_id") or None, str(item["version"]) if item.get("version") else None
    return contents.get("pkg_identifier") or None, str(contents["pkg_version"]) if contents.get("pkg_version") else None


def contents_build(contents: Optional[dict]) -> tuple:
    """(build number, looked) of the app contents_primary() goes by: its CFBundleVersion, None if
    it has none or there is no app. looked: False for contents kept before build numbers were
    (their items have no "build"): an inspection of the installer finds out."""
    for item in (contents or {}).get("items") or []:
        if str(item.get("path", "")).endswith(".app"):
            return (str(item["build"]) if item.get("build") else None), "build" in item
    return None, bool(contents)


# ------------------------------------------------------------------ signer

_TEAM = re.compile(r"\(([A-Z0-9]{10})\)\s*$")


def _signer(authority: Optional[str], team_id: Optional[str] = None) -> Optional[dict]:
    """'Developer ID Installer: Google LLC (EQHXZ8M8AV)' -> {"team_id": "EQHXZ8M8AV", "name": "Google LLC"}"""
    authority = (authority or "").strip()
    found = _TEAM.search(authority)
    team_id = team_id or (found.group(1) if found else None)
    if not team_id:
        return None
    name = _TEAM.sub("", authority).split(":", 1)[-1].strip()
    return {"team_id": team_id, "name": name or None}


def read_signer(path: Path) -> Optional[dict]:
    """Who signed an .app or a .pkg: {"team_id", "name"}. None when it is unsigned, signed ad hoc,
    or the answer can't be read. Only reads; says nothing about notarisation or trust.

    The team id is what stays the same from one version of a vendor's installer to the next, so
    a new installer can be compared with the one before it (update.check_update).
    """
    try:
        if path.suffix.lower() == ".app":
            out = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=2", str(path)],
                                 capture_output=True, timeout=60).stderr.decode(errors="replace")
            team = re.search(r"^TeamIdentifier=([A-Z0-9]{10})\s*$", out, re.M)
            authority = re.search(r"^Authority=(.+)$", out, re.M)
            return _signer(authority.group(1) if authority else None, team.group(1) if team else None)
        out = subprocess.run(["/usr/sbin/pkgutil", "--check-signature", str(path)],
                             capture_output=True, timeout=300).stdout.decode(errors="replace")
        first = re.search(r"^\s*1\.\s+(.+)$", out, re.M)       # the leaf of the certificate chain
        return _signer(first.group(1)) if first else None
    except (OSError, subprocess.SubprocessError):
        return None


# --------------------------------------------------------------------- .app

def read_app(app: Path, install_dir: str = "/Applications") -> BundleInfo:
    info_plist = app / "Contents" / "Info.plist"
    if not info_plist.is_file():
        raise PackagingError(f"{app} has no Contents/Info.plist")
    with info_plist.open("rb") as fh:
        info = plistlib.load(fh)
    bundle_id = info.get("CFBundleIdentifier")
    if not bundle_id:
        raise PackagingError(f"{app} has no CFBundleIdentifier")
    version = str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "0")
    build = str(info["CFBundleVersion"]) if info.get("CFBundleVersion") else None
    return BundleInfo(bundle_id, version, f"{install_dir.rstrip('/')}/{app.name}", build)


def read_feed_url(app: Path) -> Optional[str]:
    """The address of the app's update feed, if it names one: `SUFeedURL` in its Info.plist, where
    apps that update themselves with Sparkle keep it. None when there is none (or the app sets it
    while running, which can't be read from here). The address is the vendor's word, not checked."""
    try:
        with (app / "Contents" / "Info.plist").open("rb") as fh:
            value = plistlib.load(fh).get("SUFeedURL")
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    if not isinstance(value, str) or len(value) > 2000:
        return None
    from .download import check_url
    try:
        return check_url(value)             # https only, as for a download
    except PackagingError:
        return None


def extract_app_icon(app: Path, out_png: Path, size: int = 256) -> Optional[Path]:
    """Convert the app's .icns to a PNG for the Intune/Company Portal icon."""
    with (app / "Contents" / "Info.plist").open("rb") as fh:
        info = plistlib.load(fh)
    icon_name = info.get("CFBundleIconFile")
    if not icon_name:
        return None
    icns = app / "Contents" / "Resources" / icon_name
    if icns.suffix != ".icns":
        icns = icns.with_name(icns.name + ".icns")
    if not icns.is_file():
        return None
    run(["/usr/bin/sips", "-s", "format", "png", "-Z", str(size), str(icns), "--out", str(out_png)])
    return out_png


# --------------------------------------------------------------------- .pkg

def _parse_package_info(package_info: Path) -> tuple:
    """Return (identifier, version, [BundleInfo]) from a component PackageInfo."""
    root = ET.parse(package_info).getroot()
    identifier = root.get("identifier")
    version = root.get("version")
    install_location = root.get("install-location", "/")
    bundles: List[BundleInfo] = []

    # pkgbuild describes the payload's bundles in direct <bundle> children of <pkg-info>; what
    # it writes into <bundle-version>, <upgrade-bundle>, ... only refers to them by id. Nested
    # <bundle> elements are child bundles whose path is relative to their parent.
    def walk(elem, parent: str) -> None:
        for b in elem.findall("bundle"):
            bid = b.get("id") or b.get("CFBundleIdentifier")
            rel = (b.get("path") or "")
            rel = rel[2:] if rel.startswith("./") else rel.lstrip("/")
            if not bid or not rel:
                continue
            path = "/".join(p for p in (parent, rel) if p)
            if any(known.install_path == "/" + path for known in bundles):
                continue
            ver = b.get("CFBundleShortVersionString") or b.get("CFBundleVersion") or "0"
            bundles.append(BundleInfo(bid, ver, "/" + path, b.get("CFBundleVersion") or None))
            walk(b, path)

    base = install_location.strip("/")
    walk(root, base)
    # Installers made with other tools (Packages: Foxit PDF Reader) have no direct <bundle> at all:
    # they describe the bundles, with path and versions, inside <bundle-version>. An entry
    # without a path is a reference and is passed over by walk().
    for holder in root.findall("bundle-version"):
        walk(holder, base)
    return identifier, version, bundles


def inspect_pkg(pkg: Path, workdir: Path, reporter: Optional[Reporter] = None) -> SourceInfo:
    expanded = workdir / "expanded"
    if expanded.exists():
        shutil.rmtree(expanded)
    size = pkg.stat().st_size if pkg.is_file() else 0
    tracked_run(["/usr/sbin/pkgutil", "--expand", str(pkg), str(expanded)], reporter or Reporter(), "unpacking", size,
                lambda written: written / max(size, 1))

    info = SourceInfo(kind="pkg", path=pkg)
    distribution = expanded / "Distribution"
    if distribution.is_file():
        info.is_distribution = True
        components = sorted(p for p in expanded.iterdir() if p.is_dir() and p.suffix == ".pkg")
        info.expanded_components = components
        for comp in components:
            pi = comp / "PackageInfo"
            if pi.is_file():
                ident, ver, bundles = _parse_package_info(pi)
                info.bundles.extend(bundles)
                info.pkg_identifier = info.pkg_identifier or ident
                info.pkg_version = info.pkg_version or ver
        # Prefer the product id/version declared by the distribution, if any.
        product = ET.parse(distribution).getroot().find("product")
        if product is not None:
            info.pkg_identifier = product.get("id") or info.pkg_identifier
            info.pkg_version = product.get("version") or info.pkg_version
    else:
        ident, ver, bundles = _parse_package_info(expanded / "PackageInfo")
        info.pkg_identifier, info.pkg_version, info.bundles = ident, ver, bundles
    info.signer = read_signer(pkg)
    return info


# --------------------------------------------------------------------- .dmg

@contextlib.contextmanager
def mounted_dmg(dmg: Path) -> Iterator[Path]:
    mountpoint = Path(tempfile.mkdtemp(prefix="macpkg-dmg-"))
    # "Y" answers the license agreement prompt some vendor DMGs show.
    # Not stopped half-way by a cancel: the image could stay mounted.
    run(
        ["/usr/bin/hdiutil", "attach", str(dmg), "-nobrowse", "-readonly", "-noverify",
         "-noautoopen", "-mountpoint", str(mountpoint)],
        input=b"Y\n", interruptible=False,
    )
    try:
        check_cancelled()
        yield mountpoint
    finally:
        try:
            run(["/usr/bin/hdiutil", "detach", str(mountpoint), "-force"], interruptible=False)
        except PackagingError as exc:  # pragma: no cover
            log.warning("could not detach %s: %s", mountpoint, exc)
        shutil.rmtree(mountpoint, ignore_errors=True)


def _find_installer_in_volume(volume: Path) -> Path:
    candidates = [p for p in volume.iterdir()
                  if p.suffix in (".app", ".pkg", ".mpkg") and not p.is_symlink()]
    if not candidates:
        raise PackagingError(f"no .app or .pkg found at the top level of {volume}")
    pkgs = [p for p in candidates if p.suffix in (".pkg", ".mpkg")]
    apps = [p for p in candidates if p.suffix == ".app"]
    # A DMG that ships a pkg usually wants the pkg installed, not the app.
    if len(pkgs) == 1:
        return pkgs[0]
    if len(apps) == 1 and not pkgs:
        return apps[0]
    raise PackagingError(
        f"ambiguous DMG contents, found: {', '.join(p.name for p in candidates)}"
    )


# --------------------------------------------------------------------- .zip

ZIP_MAX_BYTES = 20 * 1024 ** 3          # unpacked; far above any installer, far below a full disk
ZIP_MAX_ENTRIES = 500_000


def _check_zip(archive: Path) -> int:
    """Refuse what is no zip archive, one that asks for a password, one whose entries would land
    outside the folder it is unpacked into, and one that claims an absurd size. Returns that size."""
    import zipfile
    try:
        with zipfile.ZipFile(archive) as zf:
            entries = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise PackagingError(f"{archive.name} is not a zip archive (or it is damaged)") from None
    for entry in entries:
        parts = entry.filename.replace("\\", "/").split("/")
        if entry.filename.startswith(("/", "\\")) or ".." in parts:
            raise PackagingError(f"{archive.name} is not unpacked: it holds a path that leads outside the archive "
                                 f"({entry.filename[:80]!r})")
        if entry.flag_bits & 0x1:
            raise PackagingError(f"{archive.name} is protected with a password: unpack it yourself and choose "
                                 "the app or pkg that is inside")
    size = sum(e.file_size for e in entries)
    if len(entries) > ZIP_MAX_ENTRIES or size > ZIP_MAX_BYTES:
        raise PackagingError(f"{archive.name} is not unpacked: it would take more than "
                             f"{ZIP_MAX_BYTES // 1024 ** 3} GB or {ZIP_MAX_ENTRIES} files")
    return size


def unpack_zip(archive: Path, dest: Path, reporter: Optional[Reporter] = None) -> Path:
    """Unpack a .zip into `dest` (made new). ditto, not Python's zipfile: an app needs its symlinks,
    its executable bits and its extended attributes back, or its code signature is broken."""
    size = _check_zip(archive)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    tracked_run(["/usr/bin/ditto", "-x", "-k", str(archive), str(dest)], reporter or Reporter(), "unpacking", size,
                lambda written: written / max(size, 1))
    return dest


def _find_installer_in_folder(folder: Path, archive_name: str, depth: int = 0) -> Path:
    """The one .app, .pkg or .dmg an unpacked archive holds: at its top level, or inside the single
    folder that some archives wrap everything in."""
    entries = [p for p in folder.iterdir() if p.name != "__MACOSX" and not p.name.startswith(".")]
    candidates = [p for p in entries if p.suffix.lower() in (".app", ".pkg", ".mpkg", ".dmg") and not p.is_symlink()]
    if not candidates:
        if depth < 2 and len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
            return _find_installer_in_folder(entries[0], archive_name, depth + 1)
        raise PackagingError(f"no .app, .pkg or .dmg found in {archive_name}")
    pkgs = [p for p in candidates if p.suffix.lower() in (".pkg", ".mpkg")]
    apps = [p for p in candidates if p.suffix.lower() == ".app"]
    if len(pkgs) == 1:                    # as for a disk image: a pkg that comes along is what installs
        return pkgs[0]
    if len(apps) == 1 and not pkgs:
        return apps[0]
    if len(candidates) == 1:              # a zipped disk image
        return candidates[0]
    raise PackagingError(f"ambiguous contents of {archive_name}, found: {', '.join(sorted(p.name for p in candidates))}")


# --------------------------------------------------------------------- entry

@contextlib.contextmanager
def open_source(source: Path, workdir: Path, app_install_dir: str = "/Applications",
                reporter: Optional[Reporter] = None) -> Iterator[SourceInfo]:
    """Open a .dmg/.app/.pkg, or a .zip that holds one, and yield its SourceInfo.

    For DMGs the image stays mounted until the context exits; a .zip is unpacked into `workdir`,
    which the caller keeps until then.
    """
    source = source.expanduser().resolve()
    if not source.exists():
        raise PackagingError(f"source not found: {source}")

    suffix = source.suffix.lower()
    if suffix == ".dmg":
        with mounted_dmg(source) as volume:
            inner = _find_installer_in_volume(volume)
            log.info("found %s in %s", inner.name, source.name)
            with open_source(inner, workdir, app_install_dir, reporter) as info:
                yield info
    elif suffix == ".app":
        yield SourceInfo(kind="app", path=source, bundles=[read_app(source, app_install_dir)],
                         signer=read_signer(source), feed_url=read_feed_url(source))
    elif suffix in (".pkg", ".mpkg"):
        yield inspect_pkg(source, workdir, reporter)
    elif suffix == ".zip":
        if workdir.resolve() in source.parents:
            raise PackagingError(f"{source.name}: an archive inside an archive is not unpacked")
        inner = _find_installer_in_folder(unpack_zip(source, workdir / "unzipped", reporter), source.name)
        log.info("found %s in %s", inner.name, source.name)
        with open_source(inner, workdir, app_install_dir, reporter) as info:
            yield info
    else:
        raise PackagingError(f"unsupported source type: {source.name} (expected .dmg, .app, .pkg or .zip)")
