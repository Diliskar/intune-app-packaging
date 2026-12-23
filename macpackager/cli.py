"""Command line interface.

  macpackager inspect <source>               show what's in a dmg/app/pkg
  macpackager init <source> <project-dir>    scaffold a project (recipe.yaml); <source> may be a download link
  macpackager build <project> [-o dist]      build the pkg
  macpackager publish <project> [-o dist]    build + upload + assign in Intune (--dry-run: only say what would change)
  macpackager upload <project> <pkg>         upload an already built pkg
  macpackager apps                           list macOS PKG apps in Intune
  macpackager import <app> <project-dir>     make a project from an app that is in Intune
  macpackager update <project> [installer]   give a project a new installer version: a file, a download link,
                                             or nothing (the version its update feed offers, else the
                                             recipe's own download link)
  macpackager check [project ...]            look for new versions (the recipe's updates: source); changes nothing
  macpackager groups <search>                find Entra ID groups for assignments
  macpackager config show|signing|prefix|intune|projects-dir   global settings
  macpackager ui [--port 8765]               local web UI
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from pathlib import Path

from . import __version__, workflow
from .builder import BuildResult
from .config import (CONFIG_PATH, SIGN_IN_METHODS, installer_identities, load_config, normalize_projects_dir,
                     resolve_intune, resolve_projects_dir, save_config, validate_intune)
from .events import CliReporter
from .progress import BarAwareHandler
from .project import load_project
from .sources import open_source
from .util import PackagingError, log



YES_HELP = ("don't ask before removing what the recipe doesn't have from the app in Intune "
            "(an Intune script, or all assignments when the recipe has none)")


def _graph():
    from .intune.auth import TokenProvider
    from .intune.graph import GraphClient
    return GraphClient(TokenProvider.from_config())


def cmd_inspect(args) -> None:
    with tempfile.TemporaryDirectory(prefix="macpkg-") as tmp, \
            open_source(Path(args.source), Path(tmp)) as src:
        d = src.to_dict()
        d.pop("expanded_components")
        d["primary_bundle"] = src.primary_bundle.__dict__ if src.primary_bundle else None
        print(json.dumps(d, indent=2))


def _is_link(value: str) -> bool:
    return str(value).lower().startswith(("http://", "https://"))


def cmd_init(args) -> None:
    from .scaffold import DEFAULT_PREFIX, create_project, inspect_installer
    project_dir = Path(args.project_dir).expanduser().resolve()
    if (project_dir / "recipe.yaml").exists():
        raise PackagingError(f"{project_dir / 'recipe.yaml'} already exists")
    prefix = args.prefix or load_config().identifier_prefix or DEFAULT_PREFIX
    if not _is_link(args.source):
        source = Path(args.source).expanduser().resolve()
        info = inspect_installer(source, prefix)
        s, feed = info["suggested"], info["contents"].get("feed")
        project = create_project(project_dir, name=s["name"], source=str(source), identifier=s["identifier"],
                                 version=s["version"], publisher=s["publisher"], feed_url=feed)
        from .state import save_contents
        save_contents(project, info["contents"])      # the version a later check compares with
        print(f"created {project.recipe}")
        _print_feed(feed)
        return
    # A link: the installer is downloaded into the project's source/ folder, the link goes into the recipe.
    import shutil
    from .download import fetch
    from .state import save_contents, save_download
    existed = project_dir.exists()
    got = fetch(args.source, project_dir / "source", CliReporter())
    try:
        info = inspect_installer(got.path, prefix)
        s = info["suggested"]
        project = create_project(project_dir, name=s["name"], source=f"source/{got.name}", identifier=s["identifier"],
                                 version=s["version"], publisher=s["publisher"], download_url=got.url,
                                 feed_url=info["contents"].get("feed"))
    except BaseException:
        if existed:
            got.path.unlink(missing_ok=True)
        else:
            shutil.rmtree(project_dir, ignore_errors=True)
        raise
    save_contents(project, info["contents"])
    save_download(project, got.record())
    print(f"created {project.recipe}")
    print(f"installer:  {project.source}")
    print(f"signed by:  {_signed_by(info['contents'].get('signer'))}")
    _print_feed(info["contents"].get("feed"))


def _print_feed(feed) -> None:
    if feed:
        from .download import host_of
        print(f"updates:    the app names an update feed at {host_of(feed)}; it is in the recipe (macpackager check)")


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
    result = workflow.build_project(project, CliReporter(), sign=args.sign,
                                    out_dir=Path(args.output) if args.output else None,
                                    keep_workdir=args.keep_workdir)
    _print_build(result)
    return result


def _confirm_removals(project, graph, yes: bool) -> None:
    """Ask before a publish takes something away from the app in Intune.

    The page shows the preview before every publish; here nothing is shown unless --dry-run was used,
    and a recipe that has no assignments (yet) un-deploys the app it names. Without a terminal to ask
    on, the publish is refused unless --yes says that the removals are meant.
    """
    from .plan import removals
    gone = removals(project, graph)
    if not gone:
        return
    print(f"this removes from '{project.intune.display_name}' in Intune, because the recipe doesn't have it:")
    for item in gone:
        print(f"  - {item}")
    sys.stdout.flush()                      # piped output: the list before the error on stderr
    if yes:
        return
    if not sys.stdin.isatty():
        raise PackagingError("nothing was published: pass --yes if these removals are meant")
    try:
        answer = input("Publish anyway? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise PackagingError("nothing was published")


def cmd_publish(args) -> None:
    project = load_project(Path(args.project))
    graph = _graph()
    if getattr(args, "dry_run", False):
        from .plan import publish_plan, render
        plan = publish_plan(project, graph, sign=args.sign, force_upload=args.force_upload)
        print("\n".join(render(plan)))
        print("nothing was changed (--dry-run)")
        if plan.errors:
            raise PackagingError("publish would fail")
        return
    _confirm_removals(project, graph, getattr(args, "yes", False))
    res = workflow.publish_project(
        project, graph, CliReporter(), sign=args.sign, force_upload=args.force_upload,
        out_dir=Path(args.output) if args.output else None, keep_workdir=args.keep_workdir,
        on_build=_print_build)
    if res.uploaded:
        print(f"published:  {res.app_id} (content version {res.content_version})")
    else:
        print(f"published:  {res.app_id} (metadata only; --force-upload to re-upload)")
    if res.created and not res.app_id_saved:
        print(f"tip: add 'appId: {res.app_id}' under intune: in the recipe to update this app next time")


def cmd_upload(args) -> None:
    project = load_project(Path(args.project))
    if not project.intune:
        raise PackagingError("recipe has no 'intune' section")
    pkg = Path(args.pkg).expanduser().resolve()
    graph = _graph()
    _confirm_removals(project, graph, getattr(args, "yes", False))
    # Re-read detection info from the built pkg itself.
    with tempfile.TemporaryDirectory(prefix="macpkg-") as tmp, open_source(pkg, Path(tmp)) as src:
        apps = [b for b in src.bundles if b.is_top_level_app]
        result = BuildResult(pkg, project.version or (apps[0].version if apps else src.pkg_version or "1.0"),
                             apps, src.pkg_identifier or project.identifier)
    from .intune.macos import publish
    app_id, cv_id = publish(graph, project.intune, result, CliReporter())
    print(f"published:  {app_id} (content version {cv_id})")


def cmd_apps(args) -> None:
    from .intune.macos import list_pkg_apps
    apps = list_pkg_apps(_graph())
    for a in sorted(apps, key=lambda a: a.get("displayName", "").lower()):
        print(f"{a['id']}  {a.get('displayName', ''):<30} {a.get('primaryBundleVersion', ''):<12} "
              f"{a.get('primaryBundleId', '')}")
    if not apps:
        print("no macOS PKG apps found")


def cmd_import(args) -> None:
    from . import importer
    from .intune.macos import find_app
    from .scaffold import DEFAULT_PREFIX
    project_dir = Path(args.project_dir).expanduser().resolve()
    if (project_dir / "recipe.yaml").exists():
        raise PackagingError(f"{project_dir / 'recipe.yaml'} already exists")
    graph = _graph()
    snap = importer.load_app(graph, find_app(graph, args.app))
    s = importer.suggest(snap, args.prefix or load_config().identifier_prefix or DEFAULT_PREFIX)
    project = importer.create_project(snap, project_dir, name=args.name or s["name"],
                                      identifier=args.identifier or s["identifier"])
    took = ["metadata", f"{len(snap.assignments)} assignment(s)"]
    took += [label for label, have in (("Intune pre-install script", snap.pre_install_script),
                                       ("Intune post-install script", snap.post_install_script),
                                       ("icon", snap.icon)) if have]
    print(f"created:    {project.recipe}")
    print(f"app:        {snap.display_name} {snap.version} ({snap.app_id})")
    print(f"taken over: {', '.join(took)}")
    for warning in snap.warnings:
        print(f"warning:    {warning}")
    print(f"installer:  not included (Intune doesn't hand the package out). 'publish' updates metadata and\n"
          f"            assignments. To upload a new version, put the installer at\n"
          f"            {project.source}\n"
          f"            or point 'source:' in the recipe at it, then 'publish'.")


def _signed_by(signer) -> str:
    from .update import signer_text
    return signer_text(signer)


def _download_update(project, url: str, force: bool):
    """Fetch the installer behind `url` into a folder of its own inside the project.
    Returns (Download, folder), or (None, None) when the link still serves the last download."""
    from .download import fetch, host_of, probe, unchanged
    from .state import load_download
    last = load_download(project)
    if last and last.get("url") == url and not force:
        try:
            same = unchanged(probe(url), last)
        except PackagingError as exc:
            log.info("could not ask %s what it serves (%s): downloading", host_of(url), exc)
            same = None
        if same:
            print(f"unchanged:  {host_of(url)} still serves the file downloaded on {str(last.get('at', ''))[:10]} "
                  f"({last.get('name')}). --force downloads it anyway.")
            return None, None
    folder = Path(tempfile.mkdtemp(prefix=".download-", dir=str(project.base_dir)))
    try:
        return fetch(url, folder, CliReporter()), folder
    except BaseException:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        raise


def cmd_update(args) -> None:
    import shutil
    project = load_project(Path(args.project))
    url = args.installer if args.installer and _is_link(args.installer) else None
    if not args.installer:
        offered = _offered_update(project, args.force)
        if offered is False:
            return
        url = offered or project.download_url
        if not url and project.updates:
            raise PackagingError("the update source gave no version to take (above), and the recipe has no download "
                                 "link (download: url:): name the new installer, a file or a link")
        if not url:
            raise PackagingError("the recipe names no update source (updates:) and no download link "
                                 "(download: url:): name the new installer, a file or a link")
    got = folder = None
    if url:
        got, folder = _download_update(project, url, args.force)
        if got is None:
            return
        installer = got.path
    else:
        installer = Path(args.installer).expanduser().resolve()
    try:
        _apply_update(args, project, installer, got)
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)


def _offered_update(project, force: bool):
    """The link of the newer version the project's update source offers; None if there is no source
    or it gave no usable answer (the recipe's download link is then tried); False if it was asked
    and there is nothing newer."""
    if not project.updates:
        return None
    from . import tracker
    tracker.check(project)
    st = tracker.status(project)
    if st["unknown"] == "not_inspected":
        # The installer is here and only was not looked at: that is cheaper than a download, and
        # gives the comparison something to compare with.
        from .scaffold import inspect_installer
        from .state import save_contents
        print(f"{'inspecting:':<12}{project.source.name} (its version is not on record)")
        try:
            save_contents(project, inspect_installer(project.source)["contents"])
            st = tracker.status(project)
        except (PackagingError, OSError) as exc:
            print(f"warning:    the project's installer could not be inspected: {str(exc).splitlines()[0]}")
    print(f"{'updates:':<12}{tracker.summary(st)}")
    for note in st["notes"]:
        print(f"note:       {note}")
    # no_installer: nothing to compare with, so nothing to be careful about; the new installer is
    # still shown against "unknown" before it is taken (_apply_update)
    if st["state"] == "available" or st["unknown"] == "no_installer" \
            or (force and st["state"] in ("current", "staged", "unknown")):
        return st["get_url"] or None
    if st["state"] in ("current", "staged"):
        print("nothing to do. --force takes the version the source offers anyway.")
        return False
    return None


def cmd_check(args) -> None:
    from . import tracker
    if args.project:
        dirs = [Path(p).expanduser() for p in args.project]
    else:
        root, _ = resolve_projects_dir(load_config(), Path(args.projects_dir) if args.projects_dir else None)
        dirs = sorted((d for d in root.iterdir() if (d / "recipe.yaml").is_file() and not d.name.startswith(".")),
                      key=lambda d: d.name.lower()) if root.is_dir() else []
        if not dirs:
            print(f"no projects in {root}")
            return
    width = max(len(d.name) for d in dirs)
    available = 0
    for d in dirs:
        label = f"{d.name:<{width}}  "
        try:
            project = load_project(d)
        except PackagingError as exc:
            print(f"{label}invalid recipe: {str(exc).splitlines()[0]}")
            continue
        if not project.updates:
            if args.project:
                print(f"{label}{tracker.summary(None)}")
            continue
        tracker.check(project)
        st = tracker.status(project)
        print(f"{label}{tracker.summary(st)}")
        pad = " " * len(label)
        if st["state"] == "available" or st["unknown"] == "no_installer":
            available += st["state"] == "available"
            found = st["found"]
            if st["get_url"]:
                print(f"{pad}{st['get_url']}")
                print(f"{pad}next: macpackager update {d}")
            if found.get("notes_url"):
                print(f"{pad}release notes: {found['notes_url']}")
        for note in st["notes"]:
            print(f"{pad}note: {note}")
    if not args.project:
        print(f"{available} update{'' if available == 1 else 's'} available. Nothing was changed.")


def _apply_update(args, project, installer: Path, got) -> None:
    from .scaffold import inspect_installer
    from .update import apply_update, check_update
    contents = inspect_installer(installer)["contents"]
    record = got.record() if got else None
    check = check_update(project, contents, installer.name, download=record)
    place = {"intune": "in Intune", "installer": "in the project"}.get(check.current_from, "so far")
    print(f"{place + ': ':<12}{check.current_version or 'unknown'}"
          f"{' build ' + check.current_build if check.current_build else ''}"
          f"{' (' + check.current_bundle_id + ')' if check.current_bundle_id else ''}")
    print(f"{'new:':<12}{check.new_version or 'unknown'}"
          f"{' build ' + check.new_build if check.new_build else ''}"
          f"{' (' + check.new_bundle_id + ')' if check.new_bundle_id else ''}, {check.relation}")
    print(f"{'signed by:':<12}{_signed_by(check.new_signer)}")
    for warning in check.warnings:
        print(f"warning:    {warning}")
    watch = bool(check.feed) and not project.updates       # a feed found now, and nothing is watched yet
    if got and record["sha256"] == _last_sha(project) and not args.force:
        print("nothing to do: the project already has this file. --force takes it anyway.")
        return
    # A download is moved into source/ (it was fetched for this project); a file is referenced or copied.
    project = apply_update(project, installer, copy=args.copy and not got, move=bool(got), contents=contents,
                           remove_old=args.remove_old, download=record, watch_feed=watch)
    print(f"installer:  {project.source}")
    if watch:
        _print_feed(check.feed)
    print(f"next:       macpackager publish {args.project}   (--dry-run shows what would change in Intune)")


def _last_sha(project):
    from .state import load_download
    return (load_download(project) or {}).get("sha256")


def cmd_groups(args) -> None:
    from .intune.content import search_groups
    groups = search_groups(_graph(), args.query)
    for g in groups:
        print(f"{g['id']}  {g['displayName']}")
    if not groups:
        print("no matching groups")


def cmd_ui(args) -> None:
    try:
        from .web.server import serve
    except ImportError as exc:
        raise PackagingError(f"web UI dependencies are missing ({exc.name}): run 'uv sync'")
    projects, source = resolve_projects_dir(load_config(), Path(args.projects_dir) if args.projects_dir else None)
    serve(projects, port=args.port, open_browser=not args.no_browser, projects_source=source)


def cmd_config_prefix(args) -> None:
    from .scaffold import PREFIX_RE
    cfg = load_config()
    if args.prefix and not PREFIX_RE.match(args.prefix):
        raise PackagingError(f"invalid prefix {args.prefix!r}: use something like com.contoso.pkg")
    cfg.identifier_prefix = args.prefix or None
    save_config(cfg)
    cmd_config_show(args)


PROJECTS_SOURCE_NOTES = {"env": " (from MACPKG_PROJECTS_DIR)", "config": "",
                         "default": " (not set: ./projects where 'macpackager ui' is started)"}


def cmd_config_projects_dir(args) -> None:
    cfg = load_config()
    cfg.projects_dir = normalize_projects_dir(args.path)
    save_config(cfg)
    cmd_config_show(args)


def cmd_config_show(args) -> None:
    cfg = load_config()
    print(f"config file:      {CONFIG_PATH}{'' if CONFIG_PATH.is_file() else ' (not created yet)'}")
    projects, source = resolve_projects_dir(cfg)
    print(f"projects folder:  {projects}{PROJECTS_SOURCE_NOTES[source]}"
          f"{'' if source == 'default' or projects.is_dir() else ' (not found)'}")
    print(f"identifier prefix:{' ' + cfg.identifier_prefix if cfg.identifier_prefix else ' (not set: com.example.pkg)'}")
    print(f"signing identity: {cfg.signing.identity or '(none)'}")
    print(f"sign by default:  {'yes' if cfg.signing.sign_by_default else 'no'}")
    try:
        conn = resolve_intune(cfg)
    except PackagingError as exc:
        print(f"intune:           {exc}")
    else:
        def src(key):
            return " (from environment)" if conn.env[key] else ""
        print(f"intune tenant:    {conn.tenant_id or '(not set)'}{src('tenant_id')}")
        print(f"intune client id: {conn.client_id or '(not set)'}{src('client_id')}")
        if conn.client_secret:
            print("intune sign-in:   app-only (MACPKG_CLIENT_SECRET is set)")
        else:
            print(f"intune sign-in:   {conn.sign_in}{src('sign_in')}")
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


def cmd_config_intune(args) -> None:
    cfg = load_config()
    if args.tenant is not None:
        cfg.intune.tenant_id = args.tenant.strip() or None
    if args.client_id is not None:
        cfg.intune.client_id = args.client_id.strip().lower() or None
    if args.sign_in is not None:
        cfg.intune.sign_in = args.sign_in
    validate_intune(cfg.intune)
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
    s.add_argument("source", help="a .dmg, .pkg, .app or .zip, or an https link to a .dmg, .pkg or .zip")
    s.add_argument("project_dir")
    s.add_argument("--prefix", help="package identifier prefix (default: `config prefix`, else com.example.pkg)")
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
            s.add_argument("--dry-run", action="store_true",
                           help="show what would change in Intune (package, app details, assignments) and stop")
            s.add_argument("-y", "--yes", action="store_true", help=YES_HELP)
        s.set_defaults(func=func)

    s = sub.add_parser("upload", help="upload an already built pkg using a project's Intune settings")
    s.add_argument("project")
    s.add_argument("pkg")
    s.add_argument("-y", "--yes", action="store_true", help=YES_HELP)
    s.set_defaults(func=cmd_upload)

    s = sub.add_parser("apps", help="list macOS PKG apps in Intune")
    s.set_defaults(func=cmd_apps)

    s = sub.add_parser("import", help="make a project from a macOS PKG app that is already in Intune")
    s.add_argument("app", help="app id (see `macpackager apps`) or its exact display name")
    s.add_argument("project_dir")
    s.add_argument("--name", help="project name, used for the pkg file name (default: the app's name)")
    s.add_argument("--identifier", help="package identifier (default: <prefix>.<name>)")
    s.add_argument("--prefix", help="package identifier prefix (default: `config prefix`, else com.example.pkg)")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("update", help="give a project a new installer (the next publish uploads it to the same app)")
    s.add_argument("project", help="project dir or recipe.yaml")
    s.add_argument("installer", nargs="?",
                   help="the new .dmg, .pkg or .app, or an https link to one; left out: the version the "
                        "recipe's update source offers, else the recipe's download link")
    s.add_argument("--copy", action="store_true", help="copy the installer into the project's source/ folder")
    s.add_argument("--force", action="store_true",
                   help="download and take the file even if the link still serves the one of the last download, "
                        "or the update source offers nothing newer")
    s.add_argument("--remove-old", action="store_true",
                   help="delete the previous installer, if it is inside the project folder")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("check", help="look for new versions of the projects' apps (changes nothing)")
    s.add_argument("project", nargs="*", help="project dirs; left out: every project in the projects folder")
    s.add_argument("--projects-dir", help="the projects folder to go through (default: as for `ui`)")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("groups", help="search Entra ID groups by display name")
    s.add_argument("query")
    s.set_defaults(func=cmd_groups)

    s = sub.add_parser("ui", help="start the local web UI")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--projects-dir", help="project folders for this run (default: $MACPKG_PROJECTS_DIR, "
                                          "else `config projects-dir`, else ./projects)")
    s.add_argument("--no-browser", action="store_true", help="don't open the browser")
    s.set_defaults(func=cmd_ui)

    s = sub.add_parser("config", help="global settings")
    csub = s.add_subparsers(dest="config_command", required=True)
    c = csub.add_parser("show", help="show settings and available signing identities")
    c.set_defaults(func=cmd_config_show)
    c = csub.add_parser("signing", help="set the signing identity / default")
    c.add_argument("--identity", help='e.g. "Developer ID Installer: Contoso Ltd (TEAMID)"; "" to clear')
    c.add_argument("--default", choices=["on", "off"], help="sign all packages by default")
    c.set_defaults(func=cmd_config_signing)
    c = csub.add_parser("prefix", help="set the package identifier prefix for new projects")
    c.add_argument("prefix", help='e.g. com.contoso.pkg; "" to clear')
    c.set_defaults(func=cmd_config_prefix)
    c = csub.add_parser("projects-dir", help="set the folder the web UI keeps its projects in")
    c.add_argument("path", help='an existing folder, e.g. "~/OneDrive - Contoso/Packaging"; "" for ./projects')
    c.set_defaults(func=cmd_config_projects_dir)
    c = csub.add_parser("intune", help="set the tenant, app registration and sign-in method")
    c.add_argument("--tenant", help='tenant id or domain, e.g. contoso.onmicrosoft.com; "" to clear')
    c.add_argument("--client-id", help='Application (client) ID of the app registration; "" to clear')
    c.add_argument("--sign-in", choices=SIGN_IN_METHODS,
                   help="browser (needs redirect URI http://localhost) or device_code")
    c.set_defaults(func=cmd_config_intune)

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
        log.error("cancelled")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
