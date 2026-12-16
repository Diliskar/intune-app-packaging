"""Command line interface.

  macpackager inspect <source>               show what's in a dmg/app/pkg
  macpackager init <source> <project-dir>    scaffold a project (recipe.yaml)
  macpackager build <project> [-o dist]      build the pkg
  macpackager publish <project> [-o dist]    build + upload + assign in Intune
  macpackager upload <project> <pkg>         upload an already built pkg
  macpackager apps                           list macOS PKG apps in Intune
  macpackager config show|signing            global settings (default signing)
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import tempfile
from pathlib import Path

from . import __version__
from .builder import BuildResult, build
from .config import CONFIG_PATH, installer_identities, load_config, resolve_signing_identity, save_config
from .progress import BarAwareHandler, echo
from .project import load_project
from .sources import open_source
from .util import PackagingError, log

RECIPE_TEMPLATE = """\
# macpackager project - edit and run: macpackager build {dir}
name: {name}
source: {source}
identifier: {identifier}     # package id of the generated pkg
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
  displayName: {name}
  publisher: {publisher}
  description: {name}
  minimumOS: "13.0"
  ignoreVersionDetection: false
  # appId: <existing Intune app id>     # set to update this app instead of creating one
  # icon: files/icon.png                # defaults to the app icon
  # preInstallScript: scripts/intune-pre.sh    # run by the Intune agent
  # postInstallScript: scripts/intune-post.sh
  assignments:
  #  - intent: required          # required | available | uninstall
  #    group: "Mac - Pilot"      # group name or object id, or allDevices / allUsers
"""


def _graph():
    from .intune.auth import TokenProvider
    from .intune.graph import GraphClient
    return GraphClient(TokenProvider.from_env())


def cmd_inspect(args) -> None:
    with tempfile.TemporaryDirectory(prefix="macpkg-") as tmp, \
            open_source(Path(args.source), Path(tmp)) as src:
        d = src.to_dict()
        d.pop("expanded_components")
        d["primary_bundle"] = src.primary_bundle.__dict__ if src.primary_bundle else None
        print(json.dumps(d, indent=2))


def cmd_init(args) -> None:
    source = Path(args.source).expanduser().resolve()
    project_dir = Path(args.project_dir).expanduser().resolve()
    recipe = project_dir / "recipe.yaml"
    if recipe.exists():
        raise PackagingError(f"{recipe} already exists")
    with tempfile.TemporaryDirectory(prefix="macpkg-") as tmp, open_source(source, Path(tmp)) as src:
        primary = src.primary_bundle
        name = source.stem if src.kind == "pkg" or not primary else Path(primary.install_path).stem
        name = re.sub(r"[-_ ]?v?\d+(\.\d+)+.*$", "", name) or name  # strip version from file names
        version = primary.version if primary else (src.pkg_version or "1.0")
        bundle_id = primary.bundle_id if primary else (src.pkg_identifier or "")
    publisher = bundle_id.split(".")[1].capitalize() if bundle_id.count(".") >= 2 else "Unknown"
    slug = re.sub(r"[^a-z0-9]+", "", name.lower())
    (project_dir / "files").mkdir(parents=True, exist_ok=True)
    (project_dir / "scripts").mkdir(exist_ok=True)
    recipe.write_text(RECIPE_TEMPLATE.format(
        dir=project_dir, name=name, source=source, identifier=f"{args.prefix}.{slug}",
        version=version, publisher=publisher))
    print(f"created {recipe}")


def _print_build(result: BuildResult) -> None:
    print(f"package:    {result.pkg_path}")
    print(f"version:    {result.version}")
    print(f"passthrough:{' yes (vendor pkg unchanged)' if result.passthrough else ' no'}")
    if result.passthrough:
        print("signed:     vendor signature kept")
    else:
        print(f"signed:     {result.signed_by or 'no (unsigned)'}")
    for b in result.bundles:
        print(f"detects:    {b.bundle_id} {b.version} ({b.install_path})")
    if result.components:
        print(f"components: {', '.join(result.components)}")


def cmd_build(args) -> BuildResult:
    project = load_project(Path(args.project))
    out = Path(args.output) if args.output else project.base_dir / "dist"
    identity = resolve_signing_identity(load_config(), project.signing_enabled,
                                        project.signing_identity, args.sign)
    result = build(project, out, keep_workdir=args.keep_workdir, sign_identity=identity)
    _print_build(result)
    return result


def cmd_publish(args) -> None:
    from .intune.upload import publish, update_metadata
    from .state import load_state, package_fingerprint, save_state

    project = load_project(Path(args.project))
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    identity = resolve_signing_identity(load_config(), project.signing_enabled,
                                        project.signing_identity, args.sign)
    fingerprint = package_fingerprint(project, identity)
    state = load_state(project)
    graph = _graph()
    graph.token_provider()  # sign in before the (possibly long) build
    progress = lambda m: echo(f"  {m}")  # noqa: E731

    unchanged = (project.intune.app_id and state.get("app_id") == project.intune.app_id
                 and state.get("fingerprint") == fingerprint)
    if unchanged and not args.force_upload:
        print(f"package unchanged since last upload (version {state.get('version')}): "
              "updating metadata and assignments only (--force-upload to re-upload)")
        update_metadata(graph, project.intune, progress)
        save_state(project, metadata_updated=True)
        print(f"published:  {project.intune.app_id}")
        return

    result = cmd_build(args)
    app_id, cv_id = publish(graph, project.intune, result, progress)
    save_state(project, app_id=app_id, fingerprint=fingerprint, version=result.version,
               content_version=cv_id, pkg=result.pkg_path.name)
    print(f"published:  {app_id} (content version {cv_id})")
    if not project.intune.app_id:
        print("tip: add 'appId: %s' under intune: in the recipe to update this app next time" % app_id)


def cmd_upload(args) -> None:
    project = load_project(Path(args.project))
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    pkg = Path(args.pkg).expanduser().resolve()
    # Re-read detection info from the built pkg itself.
    with tempfile.TemporaryDirectory(prefix="macpkg-") as tmp, open_source(pkg, Path(tmp)) as src:
        apps = [b for b in src.bundles if b.is_top_level_app]
        result = BuildResult(pkg, project.version or (apps[0].version if apps else src.pkg_version or "1.0"),
                             apps, src.pkg_identifier or project.identifier)
    from .intune.upload import publish
    app_id, cv_id = publish(_graph(), project.intune, result, progress=lambda m: echo(f"  {m}"))
    print(f"published:  {app_id} (content version {cv_id})")


def cmd_apps(args) -> None:
    from .intune.upload import list_pkg_apps
    apps = list_pkg_apps(_graph())
    for a in sorted(apps, key=lambda a: a.get("displayName", "").lower()):
        print(f"{a['id']}  {a.get('displayName', ''):<30} {a.get('primaryBundleVersion', ''):<12} "
              f"{a.get('primaryBundleId', '')}")
    if not apps:
        print("no macOS PKG apps found")


def cmd_config_show(args) -> None:
    cfg = load_config()
    print(f"config file:      {CONFIG_PATH}{'' if CONFIG_PATH.is_file() else ' (not created yet)'}")
    print(f"signing identity: {cfg.signing.identity or '(none)'}")
    print(f"sign by default:  {'yes' if cfg.signing.sign_by_default else 'no'}")
    ids = installer_identities()
    print("keychain identities (Developer ID Installer):")
    for i in ids:
        print(f"  {i}")
    if not ids:
        print("  (none found)")


def cmd_config_signing(args) -> None:
    cfg = load_config()
    if args.identity is not None:
        cfg.signing.identity = args.identity or None
    if args.default is not None:
        cfg.signing.sign_by_default = args.default == "on"
    if cfg.signing.sign_by_default and not cfg.signing.identity:
        raise PackagingError("set --identity before turning default signing on")
    if cfg.signing.identity and cfg.signing.identity not in installer_identities():
        log.warning("warning: %r is not a Developer ID Installer identity in your keychain", cfg.signing.identity)
    save_config(cfg)
    cmd_config_show(args)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="macpackager", description="Build macOS pkgs and publish them to Intune.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("inspect", help="show bundle ids/versions in a dmg, app or pkg")
    s.add_argument("source")
    s.set_defaults(func=cmd_inspect)

    s = sub.add_parser("init", help="create a project folder from an installer")
    s.add_argument("source")
    s.add_argument("project_dir")
    s.add_argument("--prefix", default="com.example.pkg", help="package identifier prefix (default %(default)s)")
    s.set_defaults(func=cmd_init)

    for name, func, help_ in (("build", cmd_build, "build the package"),
                              ("publish", cmd_publish, "build, upload to Intune and assign")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("project", help="project dir or recipe.yaml")
        s.add_argument("-o", "--output", help="output dir (default <project>/dist)")
        s.add_argument("--keep-workdir", action="store_true", help="keep the staging dir for debugging")
        g = s.add_mutually_exclusive_group()
        g.add_argument("--sign", dest="sign", action="store_true", default=None,
                       help="sign this package (overrides recipe and global default)")
        g.add_argument("--no-sign", dest="sign", action="store_false",
                       help="don't sign this package (overrides recipe and global default)")
        if name == "publish":
            s.add_argument("--force-upload", action="store_true",
                           help="rebuild and upload even if the package inputs are unchanged")
        s.set_defaults(func=func)

    s = sub.add_parser("upload", help="upload an already built pkg using a project's Intune settings")
    s.add_argument("project")
    s.add_argument("pkg")
    s.set_defaults(func=cmd_upload)

    s = sub.add_parser("apps", help="list macOS PKG apps in Intune")
    s.set_defaults(func=cmd_apps)

    s = sub.add_parser("config", help="global settings")
    csub = s.add_subparsers(dest="config_command", required=True)
    c = csub.add_parser("show", help="show settings and available signing identities")
    c.set_defaults(func=cmd_config_show)
    c = csub.add_parser("signing", help="set the signing identity / default")
    c.add_argument("--identity", help='e.g. "Developer ID Installer: Contoso Ltd (TEAMID)"; "" to clear')
    c.add_argument("--default", choices=["on", "off"], help="sign all packages by default")
    c.set_defaults(func=cmd_config_signing)

    args = p.parse_args(argv)
    handler = BarAwareHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[handler])
    try:
        args.func(args)
    except PackagingError as exc:
        log.error("error: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
