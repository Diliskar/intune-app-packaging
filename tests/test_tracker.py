"""Watching for new versions (tracker.py): reading an update feed, what its answer means for a
project, and the way through recipe, state, Update…, the command line and the API. The feeds are
served by a small web server on this Mac."""
import io
import json
import plistlib
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, sources, tracker  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.recipe_io import read_recipe, set_update_source  # noqa: E402
from macpackager.scaffold import create_project, inspect_installer  # noqa: E402
from macpackager.state import (load_download, load_state, load_update_check, save_contents, save_state,  # noqa: E402
                               save_update_check)
from macpackager.update import apply_update, check_update  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

try:        # `unittest discover -s tests` and `unittest tests.test_tracker` name the modules differently
    from test_download import SiteCase
    from test_update import APP, BUNDLE, contents, make_pkg
    from test_web import H, WebBase, make_project, sse_events
except ImportError:
    from tests.test_download import SiteCase
    from tests.test_update import APP, BUNDLE, contents, make_pkg
    from tests.test_web import H, WebBase, make_project, sse_events

FEED = "https://example.com/updates/appcast.xml"
NS = 'xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle"'


def item(version, build=None, url=None, extra="", enclosure=""):
    """One <item> as vendors write them: the versions as elements."""
    url = url if url is not None else f"https://dl.example.com/SuperApp-{version}.dmg"
    return f"""<item><title>{version}</title><pubDate>Tue, 15 Dec 2026 23:50:47 -0500</pubDate>
  <sparkle:version>{build or version}</sparkle:version><sparkle:shortVersionString>{version}</sparkle:shortVersionString>
  {extra}<enclosure url="{url}" length="5425290" type="application/octet-stream" sparkle:edSignature="c2ln" {enclosure}/>
</item>"""


def appcast(*items):
    return f'<?xml version="1.0"?><rss {NS} version="2.0"><channel><title>Super App</title>{"".join(items)}</channel></rss>'.encode()


class AppcastTest(unittest.TestCase):
    def test_what_a_feed_offers(self):
        feed = appcast(
            item("2.0.5", "112"),
            item("2.0.6", "113", extra="""<sparkle:minimumSystemVersion>14.0</sparkle:minimumSystemVersion>
                 <sparkle:releaseNotesLink>notes/2.0.6.html</sparkle:releaseNotesLink>
                 <sparkle:deltas><enclosure url="https://dl.example.com/113-112.delta" sparkle:deltaFrom="112" length="9"/></sparkle:deltas>
                 <description><![CDATA[<ul><li>New</li></ul>]]></description>"""),
            item("2.1.0", "120", extra="<sparkle:channel>beta</sparkle:channel>"),          # not the default channel
            item("9.0", "900", enclosure='sparkle:os="windows"'),                           # another system
            "<item><title>3.0</title><sparkle:version>300</sparkle:version></item>",        # no installer
            '<item><title>old</title><enclosure url="https://dl.example.com/x.dmg" length="1"/></item>',   # no version
            f'<item><enclosure url="SuperApp-2.0.4.zip" length="0" sparkle:version="111" sparkle:shortVersionString="2.0.4" {NS}/></item>',
        )
        found = tracker.parse_appcast(feed, FEED)
        self.assertEqual([f.version for f in found], ["2.0.5", "2.0.6", "2.0.4"])
        best = tracker.newest(found)
        self.assertEqual(best.to_dict(), {
            "version": "2.0.6", "build": "113", "url": "https://dl.example.com/SuperApp-2.0.6.dmg", "size": 5425290,
            "minimum_os": "14.0", "notes_url": "https://example.com/updates/notes/2.0.6.html",
            "published": "2026-12-16T04:50:47+00:00", "signature": "c2ln", "sha256": None, "problem": None, "notes": []})
        # versions as attributes of the enclosure, a link relative to the feed, no size
        old = found[2]
        self.assertEqual((old.build, old.url, old.size, old.published),
                         ("111", "https://example.com/updates/SuperApp-2.0.4.zip", None, None))

    def test_newest_goes_by_the_numbers_not_the_order(self):
        versions = lambda *pairs: tracker.newest([tracker.Found(version=v, build=b) for v, b in pairs])    # noqa: E731
        self.assertEqual(versions(("2.0.9", "1"), ("2.0.10", "2"), ("2.0.2", "3")).version, "2.0.10")
        self.assertEqual(versions(("3.1", "40"), ("3.1", "42"), ("3.1", "41")).build, "42")     # a rebuilt version
        self.assertEqual(versions(("1.0", None), ("release", None)).version, "1.0")
        self.assertIsNone(tracker.newest([]))

    def test_a_link_that_is_not_https_is_not_offered(self):
        found = tracker.parse_appcast(appcast(item("2.0.7", url="http://dl.example.com/SuperApp-2.0.7.dmg"),
                                              item("2.0.6", extra="<sparkle:releaseNotesLink>javascript:alert(1)</sparkle:releaseNotesLink>")),
                                      FEED)
        self.assertEqual((found[0].version, found[0].url), ("2.0.7", None))        # still the newest: said, not hidden
        self.assertIn("not an https link (dl.example.com)", found[0].problem)
        self.assertEqual((found[1].url, found[1].notes_url), ("https://dl.example.com/SuperApp-2.0.6.dmg", None))

    def test_what_is_no_feed(self):
        for data, said in ((b"<html><body>Not found</body></html>", "another kind of XML"),
                           (b"<!doctype html><html><p>404", "not XML"),
                           (b"", "not XML"),
                           (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel>&a;</channel></rss>', "XML entities")):
            with self.subTest(data=data[:20]), self.assertRaises(PackagingError) as ctx:
                tracker.parse_appcast(data, FEED)
            self.assertIn(said, str(ctx.exception))
            self.assertIn("example.com", str(ctx.exception))
        self.assertEqual(tracker.parse_appcast(appcast(), FEED), [])                # a feed, with nothing in it


class FeedSiteTest(SiteCase):
    def test_fetch(self):
        self.site.routes["/appcast.xml"] = {"body": appcast(item("2.0.6"))}
        self.site.routes["/moved"] = {"location": "/appcast.xml"}
        self.site.routes["/away"] = {"location": "http://example.com/appcast.xml"}
        self.site.routes["/huge"] = {"body": b"x" * (tracker.FEED_MAX + 1)}
        self.assertEqual(tracker.fetch_feed(f"{self.site.url}/moved"), appcast(item("2.0.6")))
        for path, said in (("/gone", "answered 404 for the update feed"), ("/away", "redirects to a link that is not accepted"),
                           ("/huge", "larger than 8 MB")):
            with self.subTest(path=path), self.assertRaises(PackagingError) as ctx:
                tracker.fetch_feed(f"{self.site.url}{path}")
            self.assertIn(said, str(ctx.exception))
        self.assertNotIn(("GET", "/appcast.xml"), [r for r in self.site.requests if r[1] == "http://example.com"])
        with self.assertRaises(PackagingError):
            tracker.fetch_feed("http://example.com/appcast.xml")                     # never asked: not https


def make_app(folder: Path, version="2.0.5", feed=None, name="Super App") -> Path:
    app = folder / f"{name}.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / name).write_text("#!/bin/sh\n")
    info = {"CFBundleIdentifier": BUNDLE, "CFBundleShortVersionString": version, "CFBundleExecutable": name,
            "CFBundlePackageType": "APPL"}
    if feed is not None:
        info["SUFeedURL"] = feed
    with (app / "Contents" / "Info.plist").open("wb") as fh:
        plistlib.dump(info, fh)
    return app


class RecipeTest(SiteCase):
    def test_the_app_names_its_feed(self):
        for feed, expected in ((FEED, FEED), ("  " + FEED + "\n", FEED), ("http://example.com/appcast.xml", None),
                               ("", None), (12, None), (None, None), ("x" * 3000, None)):
            with self.subTest(feed=feed):
                app = make_app(self.scratch / f"a{abs(hash(str(feed)))}", feed=feed)
                self.assertEqual(sources.read_feed_url(app), expected)
        info = inspect_installer(make_app(self.scratch / "b", feed=FEED))
        self.assertEqual(info["contents"]["feed"], FEED)
        self.assertIsNone(sources.read_feed_url(self.scratch / "nothing.app"))
        pkg = inspect_installer(make_pkg(self.scratch / "p", "2.0.6"))               # a pkg doesn't show its app's plist
        self.assertIsNone(pkg["contents"]["feed"])

    def test_updates_block(self):
        d = make_project(self.scratch / "projects", "demo")
        recipe = d / "recipe.yaml"
        text = recipe.read_text()
        self.assertIsNone(load_project(d).updates)
        for block, said in (("updates:\n  sparkle: http://example.com/a.xml\n", "updates.sparkle: only https"),
                            ("updates: https://example.com/a.xml\n", "updates must be a mapping"),
                            ("updates:\n  rss: https://example.com/a.xml\n", "unknown source 'rss'"),
                            ("updates:\n  sparkle: 12\n", "updates.sparkle must be a link")):
            with self.subTest(block=block), self.assertRaises(PackagingError) as ctx:
                recipe.write_text(text + block)
                load_project(d)
            self.assertIn(said, str(ctx.exception))
        recipe.write_text(text + "updates:\n")                                        # named, nothing in it
        self.assertIsNone(load_project(d).updates)
        recipe.write_text(text + f"updates:\n  sparkle: {FEED}   # the vendor's\n")
        source = load_project(d).updates
        self.assertEqual((source.kind, source.ref), ("sparkle", FEED))

    def test_naming_and_dropping_the_source(self):
        d = make_project(self.scratch / "projects", "demo")
        set_update_source(d, None)                                                    # written once: as this tool writes it
        before = (d / "recipe.yaml").read_text()
        project = set_update_source(d, "sparkle", FEED)
        self.assertEqual(project.updates.ref, FEED)
        text = (d / "recipe.yaml").read_text()
        self.assertIn(f"source: src.pkg\nupdates:\n  sparkle: {FEED}\nidentifier:", text)      # next to the installer
        other = "https://example.org/feed.xml"
        self.assertEqual(set_update_source(d, "sparkle", other).updates.ref, other)
        self.assertEqual(read_recipe(d)["updates"], {"sparkle": other})
        self.assertIsNone(set_update_source(d, None).updates)
        self.assertEqual((d / "recipe.yaml").read_text(), before)
        with self.assertRaises(PackagingError):
            set_update_source(d, "sparkle", "http://example.com/feed.xml")
        self.assertEqual((d / "recipe.yaml").read_text(), before)                     # a refused value changes nothing

    def test_a_new_project_watches_the_feed_it_was_found_with(self):
        project = create_project(self.scratch / "new", name="Super App", source="/tmp/a.dmg", identifier="com.x.pkg.superapp",
                                 feed_url=FEED)
        self.assertEqual(project.updates.ref, FEED)
        self.assertIn("updates:", project.recipe.read_text())
        plain = create_project(self.scratch / "plain", name="Super App", source="/tmp/a.dmg", identifier="com.x.pkg.superapp")
        self.assertIsNone(plain.updates)
        self.assertNotIn("updates", plain.recipe.read_text())


class CheckTest(SiteCase):
    def setUp(self):
        super().setUp()
        self.feed = f"{self.site.url}/appcast.xml"
        self.dir = make_project(self.scratch / "projects", "demo", app_id=APP, extra=f"updates:\n  sparkle: {self.feed}\n")
        save_state(load_project(self.dir), app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        self.offer("2.0.5", "2.0.6")

    def offer(self, *versions, **kw):
        self.site.routes["/appcast.xml"] = {"body": appcast(*(item(v, **kw) for v in versions))}

    def project(self):
        return load_project(self.dir)

    def test_a_newer_version(self):
        project = self.project()
        self.assertEqual(tracker.status(project)["state"], "unchecked")
        uploaded = load_state(project)["updated"]
        record = tracker.check(project)
        self.assertEqual((record["found"]["version"], record["error"], record["ref"]), ("2.0.6", None, self.feed))
        self.assertEqual(load_update_check(project), record)
        self.assertEqual(load_state(project)["updated"], uploaded)                    # "last upload" is not this
        st = tracker.status(project)
        self.assertEqual((st["state"], st["found"]["version"], st["current_version"], st["current_from"]),
                         ("available", "2.0.6", "2.0.5", "intune"))
        self.assertEqual(st["source"], {"kind": "sparkle", "ref": self.feed, "host": "127.0.0.1", "label": "update feed",
                                        "name": "127.0.0.1", "where": "at 127.0.0.1"})
        self.assertEqual((st["get_url"], st["get_from"]), ("https://dl.example.com/SuperApp-2.0.6.dmg", "sparkle"))
        self.assertEqual(tracker.summary(st), "2.0.6 available (2.0.5 in Intune), found at 127.0.0.1")
        self.assertEqual(st["notes"], [])
        self.assertEqual(project.recipe.read_text(), self.project().recipe.read_text())

    def test_the_answer_is_read_against_what_the_project_has_now(self):
        project = self.project()
        tracker.check(project)
        # Update… made 2.0.6 the project's installer: nothing to fetch, it only wants publishing
        save_contents(project, contents("2.0.6"))
        self.assertEqual(tracker.status(project)["state"], "staged")
        self.assertIn("2.0.6 is in the project and not published yet", tracker.summary(tracker.status(project)))
        # ... and published: the same record now reads "up to date"
        save_state(project, version="2.0.6")
        st = tracker.status(project)
        self.assertEqual((st["state"], tracker.summary(st)), ("current", "up to date: 2.0.6 in Intune, 127.0.0.1 offers 2.0.6"))
        save_state(project, version="2.1")                                            # ahead of the feed
        self.assertEqual(tracker.status(project)["state"], "current")
        save_state(project, version="nightly")
        self.assertEqual(tracker.status(project)["state"], "unknown")

    def test_before_the_first_publish_the_installer_is_what_counts(self):
        d = make_project(self.scratch / "projects", "fresh", extra=f"updates:\n  sparkle: {self.feed}\n")
        project = load_project(d)
        tracker.check(project)
        self.assertEqual(tracker.status(project)["state"], "unknown")                 # nothing known about the installer
        save_contents(project, contents("2.0.5"))
        st = tracker.status(project)
        self.assertEqual((st["state"], st["current_from"]), ("available", "installer"))
        save_contents(project, contents("2.0.6"))
        self.assertEqual(tracker.status(project)["state"], "current")

    def test_a_feed_that_can_not_be_read(self):
        project = self.project()
        self.site.routes["/appcast.xml"] = {"body": b"gone", "status": 404}
        record = tracker.check(project)
        self.assertEqual((record["found"], record["error"]), (None, "127.0.0.1 answered 404 for the update feed"))
        st = tracker.status(project)
        self.assertEqual(st["state"], "error")
        self.assertIn("could not be asked", tracker.summary(st))
        # an answer from before stays, and is said to be from before
        self.offer("2.0.6")
        first = tracker.check(project)
        self.site.routes["/appcast.xml"] = {"body": b"<html>maintenance</html>"}
        record = tracker.check(project)
        self.assertEqual((record["found"]["version"], record["found_at"]), ("2.0.6", first["at"]))
        st = tracker.status(project)
        self.assertEqual((st["state"], bool(st["error"])), ("available", True))
        self.assertIn("the last check failed", tracker.summary(st))
        self.offer()                                                                   # a feed with nothing in it
        self.assertIn("lists no version", tracker.check(project)["error"])

    def test_another_source_is_another_question(self):
        project = self.project()
        tracker.check(project)
        self.assertFalse(tracker.due(project))
        set_update_source(self.dir, "sparkle", f"{self.site.url}/other.xml")
        project = self.project()
        self.assertEqual(tracker.status(project)["state"], "unchecked")               # the old feed's answer is not this one's
        self.assertTrue(tracker.due(project))
        set_update_source(self.dir, None)
        project = self.project()
        self.assertIsNone(tracker.status(project))
        self.assertFalse(tracker.due(project))
        with self.assertRaises(PackagingError):
            tracker.check(project)

    def test_due(self):
        project = self.project()
        self.assertTrue(tracker.due(project))
        record = tracker.check(project)
        self.assertFalse(tracker.due(project))
        self.assertTrue(tracker.due(project, every=0))
        old = datetime.now(timezone.utc) - timedelta(seconds=tracker.CHECK_EVERY + 60)
        save_update_check(project, {**record, "at": old.isoformat(timespec="seconds")})
        self.assertTrue(tracker.due(project))
        save_update_check(project, {**record, "at": "yesterday"})
        self.assertTrue(tracker.due(project))

    def test_notes(self):
        project = self.project()
        self.offer("2.0.6", extra="<sparkle:minimumSystemVersion>14.0</sparkle:minimumSystemVersion>")
        tracker.check(project)
        self.assertEqual(tracker.status(project)["notes"],
                         ["version 2.0.6 needs macOS 14.0 or later; the recipe's minimum is 13.0 (Intune, Minimum OS)"])
        self.offer("2.0.6", url="https://dl.example.com/SuperApp-2.0.6.zip")         # a zip is an installer like any other
        tracker.check(project)
        self.assertEqual(tracker.status(project)["notes"], [])
        self.offer("2.0.6", url="https://dl.example.com/SuperApp-2.0.6.tar.gz?x=1")
        tracker.check(project)
        self.assertIn("as an archive that can't be opened here", tracker.status(project)["notes"][0])
        self.offer("2.0.6", url="http://dl.example.com/SuperApp-2.0.6.dmg")
        tracker.check(project)
        st = tracker.status(project)
        self.assertEqual((st["state"], st["found"]["url"]), ("available", None))
        self.assertIn("not an https link", st["notes"][0])
        save_state(project, version="2.0.6")                                          # nothing to fetch: nothing to note
        self.assertEqual(tracker.status(project)["notes"], [])


class UpdateWithFeedTest(SiteCase):
    def setUp(self):
        super().setUp()
        self.dir = make_project(self.scratch / "projects", "demo", app_id=APP)
        save_state(load_project(self.dir), app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")

    def test_update_can_start_watching(self):
        project = load_project(self.dir)
        new = {**contents("2.0.6"), "feed": FEED}
        check = check_update(project, new, "new.pkg")
        self.assertEqual((check.feed, check.feed_watched, check.warnings), (FEED, None, []))
        installer = make_pkg(self.scratch / "dl", "2.0.6")
        kept = apply_update(project, installer, copy=True, contents=new)
        self.assertIsNone(kept.updates)                                               # only when asked to
        installer = make_pkg(self.scratch / "dl", "2.0.7")
        watched = apply_update(kept, installer, copy=True, contents={**contents("2.0.7"), "feed": FEED}, watch_feed=True)
        self.assertEqual((watched.updates.kind, watched.updates.ref), ("sparkle", FEED))
        # the next version names another feed: said, and switched only when asked to
        moved = {**contents("2.0.8"), "feed": "https://example.org/new.xml"}
        check = check_update(watched, moved, "newer.pkg")
        self.assertEqual((check.feed_watched, check.feed), (FEED, "https://example.org/new.xml"))
        self.assertIn("another update feed (example.org) than the one the recipe watches (example.com)", check.warnings[-1])
        self.assertEqual(check_update(watched, {**contents("2.0.8"), "feed": None}, "newer.pkg").warnings, [])

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_cli_check_and_update(self):
        feed = f"{self.site.url}/appcast.xml"
        self.serve_pkg("/dl/SuperApp-2.0.6.pkg", "2.0.6")
        self.site.routes["/appcast.xml"] = {"body": appcast(item("2.0.6", url=f"{self.site.url}/dl/SuperApp-2.0.6.pkg",
                                            extra="<sparkle:releaseNotesLink>https://example.com/notes</sparkle:releaseNotesLink>"))}
        make_project(self.scratch / "projects", "plain")
        (self.scratch / "projects" / "broken").mkdir()
        (self.scratch / "projects" / "broken" / "recipe.yaml").write_text("name: [")
        before = (self.dir / "recipe.yaml").read_text()
        code, out = self.run_cli("check", str(self.dir))
        self.assertEqual((code, out.strip()), (0, "demo  not watched (the recipe names no update source)"))
        set_update_source(self.dir, "sparkle", feed)
        watched = (self.dir / "recipe.yaml").read_text()
        code, out = self.run_cli("check", "--projects-dir", str(self.scratch / "projects"))
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("broken  invalid recipe:"), lines)
        self.assertEqual(lines[1], "demo    2.0.6 available (2.0.5 in Intune), found at 127.0.0.1")
        self.assertEqual([line.strip() for line in lines[2:5]], [
            f"{self.site.url}/dl/SuperApp-2.0.6.pkg", f"next: macpackager update {self.dir}",
            "release notes: https://example.com/notes"])
        self.assertEqual(lines[-1], "1 update available. Nothing was changed.")        # the unwatched project is not listed
        self.assertEqual((self.dir / "recipe.yaml").read_text(), watched)
        self.assertNotEqual(watched, before)
        # `update` without an installer takes what the feed offers
        code, out = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 0, out)
        self.assertIn("updates:    2.0.6 available (2.0.5 in Intune), found at 127.0.0.1", out)
        self.assertIn("new:        2.0.6 (com.acme.superapp), newer", out)
        project = load_project(self.dir)
        self.assertEqual(project.source.name, "SuperApp-2.0.6.pkg")
        self.assertEqual(tracker.status(project)["state"], "staged")
        # ... and says so when there is nothing newer
        save_state(project, version="2.0.6")
        requests = len(self.site.requests)
        code, out = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 0)
        self.assertIn("up to date: 2.0.6 in Intune", out)
        self.assertIn("nothing to do", out)
        self.assertEqual([r for r in self.site.requests[requests:] if "/dl/" in r[1]], [])    # nothing was fetched

    def test_cli_init_and_update_find_the_feed(self):
        app = make_app(self.scratch / "apps", "2.0.5", feed=FEED)
        target = self.scratch / "made"
        code, out = self.run_cli("init", str(app), str(target))
        self.assertEqual(code, 0, out)
        self.assertIn("the app names an update feed at example.com", out)
        project = load_project(target)
        self.assertEqual(project.updates.ref, FEED)
        self.assertEqual(tracker.status(project)["current_version"], "2.0.5")          # the installer was looked into
        # a project that watches nothing starts to, with the first installer that names a feed
        newer = make_app(self.scratch / "apps2", "2.0.6", feed=FEED)
        code, out = self.run_cli("update", str(self.dir), str(newer))
        self.assertEqual(code, 0, out)
        self.assertIn("the app names an update feed at example.com", out)
        self.assertEqual(load_project(self.dir).updates.ref, FEED)


def cask(token="superapp", version="2.0.6", **over):
    """One entry of the catalogue, as formulae.brew.sh serves it (the keys this tool reads)."""
    return {"token": token, "name": ["Super App"], "desc": "Does super things", "homepage": "https://superapp.example.com/",
            "url": f"https://dl.example.com/SuperApp-{version}.dmg", "version": version, "sha256": "ab" * 32,
            "deprecated": False, "disabled": False, "depends_on": {"macos": {">=": ["14"]}}, "variations": {},
            "artifacts": [{"uninstall": [{"quit": BUNDLE}]}, {"app": ["Super App.app"], "target": "/Applications/Super App.app"},
                          {"zap": [{"trash": [f"~/Library/Preferences/{BUNDLE}.plist"]}]}], **over}


class CaskCase(SiteCase):
    """The catalogue, served from this Mac."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tracker, "CASK_API", f"{self.site.url}/api")
        patch.start()
        self.addCleanup(patch.stop)

    def serve(self, *casks, **route):
        for c in casks:
            self.site.routes[f"/api/cask/{c['token']}.json"] = {"body": json.dumps(c).encode()}
        self.site.routes["/api/cask.json"] = {"body": json.dumps(list(casks)).encode(), "headers": {"ETag": '"v1"'}, **route}

    def asked(self, path):
        return len([r for r in self.site.requests if r[1] == path])


class CaskTest(CaskCase):
    def test_what_an_entry_offers(self):
        found = tracker.parse_cask(cask(), "superapp")
        self.assertEqual((found.version, found.build, found.url, found.sha256, found.minimum_os, found.problem, found.notes),
                         ("2.0.6", None, "https://dl.example.com/SuperApp-2.0.6.dmg", "ab" * 32, "14", None, []))
        self.assertEqual(found.notes_url, f"{self.site.url}/cask/superapp")            # the entry's page, for people
        with mock.patch.object(tracker, "CASK_API", "https://formulae.brew.sh/api"):
            self.assertEqual(tracker.parse_cask(cask(), "superapp").notes_url, "https://formulae.brew.sh/cask/superapp")
        built = tracker.parse_cask(cask(version="6.0,9001", sha256="no_check", depends_on={}), "superapp")
        self.assertEqual((built.version, built.build, built.sha256, built.minimum_os), ("6.0", "9001", None, None))
        plain = tracker.parse_cask(cask(url="http://dl.example.com/a.dmg"), "superapp")
        self.assertEqual(plain.url, None)
        self.assertIn("not an https link (dl.example.com)", plain.problem)
        for version in ("latest", "", None):
            with self.subTest(version=version), self.assertRaises(PackagingError) as ctx:
                tracker.parse_cask(cask(version=version), "superapp")
            self.assertIn("names no version", str(ctx.exception))

    def test_what_an_entry_says_besides(self):
        intel = {"sequoia": {"url": "https://dl.example.com/x64/SuperApp-2.0.6.dmg", "sha256": "cd" * 32},
                 "arm64_sonoma": {"url": "https://dl.example.com/arm64/old/SuperApp-2.0.6.dmg"}}
        notes = tracker.parse_cask(cask(variations=intel), "superapp").notes
        self.assertEqual(len(notes), 1)
        self.assertIn("for Macs with Apple silicon; for Intel Macs it lists another one", notes[0])
        only_arm = {"arm64_sonoma": {"url": "https://dl.example.com/arm64/old/SuperApp-2.0.6.dmg"}}
        self.assertEqual(tracker.parse_cask(cask(variations=only_arm), "superapp").notes, [])
        gone = tracker.parse_cask(cask(deprecated=True, deprecation_reason="discontinued"), "superapp").notes
        self.assertIn("marks its entry 'superapp' as deprecated (discontinued)", gone[0])

    def test_asking_for_an_entry(self):
        self.serve(cask())
        self.site.routes["/api/cask/broken.json"] = {"body": b"<html>oops</html>"}
        self.site.routes["/api/cask/down.json"] = {"body": b"", "status": 503}
        self.assertEqual(tracker.fetch_cask("superapp").version, "2.0.6")
        for token, said in (("missing", "has no entry 'missing' (any more)"), ("broken", "did not answer with a catalogue entry"),
                            ("down", "answered 503 for the catalogue's entry 'down'")):
            with self.subTest(token=token), self.assertRaises(PackagingError) as ctx:
                tracker.fetch_cask(token)
            self.assertIn(said, str(ctx.exception))

    def test_cask_in_the_recipe(self):
        d = make_project(self.scratch / "projects", "demo")
        recipe = d / "recipe.yaml"
        text = recipe.read_text()
        recipe.write_text(text + "updates:\n  cask: google-chrome\n")
        source = load_project(d).updates
        self.assertEqual((source.kind, source.ref), ("cask", "google-chrome"))
        for block, said in (("updates:\n  cask: Google Chrome\n", "updates.cask must be the name of an entry"),
                            ("updates:\n  cask: https://formulae.brew.sh/cask/x\n", "updates.cask must be the name of an entry"),
                            ("updates:\n  cask: ../../etc\n", "updates.cask must be the name of an entry"),
                            (f"updates:\n  cask: superapp\n  sparkle: {FEED}\n", "name one source, not 2")):
            with self.subTest(block=block), self.assertRaises(PackagingError) as ctx:
                recipe.write_text(text + block)
                load_project(d)
            self.assertIn(said, str(ctx.exception))
        recipe.write_text(text + f"updates:\n  sparkle: {FEED}\n")
        self.assertEqual(set_update_source(d, "cask", "superapp").updates.kind, "cask")      # one source: the feed goes
        self.assertEqual(read_recipe(d)["updates"], {"cask": "superapp"})

    def test_check_and_what_get_takes(self):
        self.serve(cask())
        d = make_project(self.scratch / "projects", "demo", app_id=APP, extra="updates:\n  cask: superapp\n")
        project = load_project(d)
        save_state(project, app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        record = tracker.check(project)
        self.assertEqual((record["kind"], record["ref"], record["found"]["version"], record["error"]), ("cask", "superapp", "2.0.6", None))
        st = tracker.status(project)
        self.assertEqual((st["state"], st["get_url"], st["get_from"]), ("available", "https://dl.example.com/SuperApp-2.0.6.dmg", "cask"))
        self.assertEqual((st["source"]["name"], st["source"]["where"], st["source"]["label"]),
                         ("superapp", "in the Homebrew cask catalogue (superapp)", "Homebrew cask catalogue"))
        self.assertEqual(tracker.summary(st), "2.0.6 available (2.0.5 in Intune), found in the Homebrew cask catalogue (superapp)")
        self.assertIn("needs macOS 14 or later; the recipe's minimum is 13.0", st["notes"][0])
        # the recipe names its own download link (a vendor's "latest" link): that is what is fetched
        own = "https://dl.example.com/enterprise/SuperApp.pkg"
        (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("identifier:", f"download:\n  url: {own}\nidentifier:", 1))
        st = tracker.status(load_project(d))
        self.assertEqual((st["get_url"], st["get_from"]), (own, "recipe"))
        self.assertIn("fetched from the recipe's own download link (dl.example.com)", st["notes"][0])
        # an entry that went away
        del self.site.routes["/api/cask/superapp.json"]
        record = tracker.check(load_project(d))
        self.assertIn("has no entry 'superapp' (any more)", record["error"])
        self.assertEqual(record["found"]["version"], "2.0.6")                         # what was found before is kept

    def test_the_catalogue_is_fetched_seldom_and_kept(self):
        font = cask("font-super", artifacts=[{"font": ["Super.ttf"]}])
        self.serve(cask(), cask("otherapp", name=["Other"], artifacts=[{"app": ["Other.app"]}]), font)
        folder = self.scratch / "cache"
        first = tracker.load_catalogue(folder)
        self.assertEqual(([c["token"] for c in first["casks"]], first["etag"], first["stale"]), (["superapp", "otherapp"], '"v1"', None))
        self.assertEqual(first["casks"][0]["ids"], [BUNDLE])
        self.assertNotIn("sha256", first["casks"][0])                                 # only what a search needs
        tracker.load_catalogue(folder)
        self.assertEqual(self.asked("/api/cask.json"), 1)                             # the copy is young enough
        # older than a day: asked whether it changed, not fetched again
        self.site.routes["/api/cask.json"] = {"body": b"", "status": 304}
        again = tracker.load_catalogue(folder, max_age=0)
        self.assertEqual((len(again["casks"]), self.asked("/api/cask.json"), again["stale"]), (2, 2, None))
        # unreachable: the copy is used, and said to be one
        self.site.routes["/api/cask.json"] = {"body": b"", "status": 502}
        stale = tracker.load_catalogue(folder, max_age=0)
        self.assertEqual(len(stale["casks"]), 2)
        self.assertIn("answered 502 for the Homebrew cask catalogue", stale["stale"])
        with self.assertRaises(PackagingError):
            tracker.load_catalogue(self.scratch / "empty")                            # nothing to fall back on
        self.site.routes["/api/cask.json"] = {"body": b"{}"}
        with self.assertRaises(PackagingError) as ctx:
            tracker.load_catalogue(self.scratch / "empty")
        self.assertIn("did not answer with the Homebrew cask catalogue", str(ctx.exception))

    def test_search(self):
        entries = [cask(), cask("superapp@beta", name=["Super App Beta"], artifacts=[{"app": ["Super App Beta.app"]},
                                                                                       {"zap": [{"trash": [f"~/Library/Caches/{BUNDLE}"]}]}]),
                   cask("killer", name=["Killer"], artifacts=[{"app": ["Killer.app"]}, {"uninstall": [{"quit": [BUNDLE, "com.other"]}]}]),
                   cask("super-app-tools", name=["Super App Tools"], artifacts=[{"app": ["Tools.app"]}]),
                   cask("superapplication", name=["Superapplication"], artifacts=[{"app": ["X.app"]},
                                                                                   {"zap": [{"trash": [f"~/Library/{BUNDLE}lication.plist"]}]}]),
                   cask("old-superapp", name=["Super App"], artifacts=[{"app": ["Super App.app"]}], deprecated=True)]
        casks = [tracker._slim(c) for c in entries]
        found = tracker.search_casks(casks, apps=["Super App.app"], ids=[BUNDLE], names=["Super App"])
        self.assertEqual([(r["token"], r["score"]) for r in found],
                         [("superapp", 210), ("old-superapp", 110), ("killer", 100), ("superapp@beta", 40)])
        self.assertEqual(found[0]["why"], ["installs Super App.app", f"names {BUNDLE}", "same name"])
        self.assertEqual((found[1]["gone"], found[0]["version"], found[0]["homepage"]), (True, "2.0.6", "https://superapp.example.com/"))
        # what is typed narrows the list, and finds entries nothing else points at
        self.assertEqual([r["token"] for r in tracker.search_casks(casks, text="tools", apps=["Super App.app"], ids=[BUNDLE])],
                         ["super-app-tools"])
        self.assertEqual([r["token"] for r in tracker.search_casks(casks, text="Super App")][:2], ["superapp", "old-superapp"])
        self.assertEqual(tracker.search_casks(casks, text="nothing like it", apps=["Super App.app"]), [])
        self.assertEqual(tracker.search_casks(casks), [])
        self.assertEqual(len(tracker.search_casks(casks, text="super", limit=2)), 2)
        d = make_project(self.scratch / "projects", "demo")
        project = load_project(d)
        save_contents(project, contents("2.0.5"))
        self.assertEqual(tracker.search_terms(project), {"apps": ["Super App.app"], "ids": [BUNDLE], "names": ["Demo", "Demo App"]})

    def test_a_found_link_is_not_the_recipes_link(self):
        body = self.serve_pkg("/dl/SuperApp-2.0.6.pkg", "2.0.6")
        link = f"{self.site.url}/dl/SuperApp-2.0.6.pkg"
        self.serve(cask(url=link))
        d = make_project(self.scratch / "projects", "demo", app_id=APP, extra="updates:\n  cask: superapp\n")
        project = load_project(d)
        save_state(project, app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        tracker.check(project)
        self.assertEqual(tracker.status(project)["get_url"], link)
        from macpackager.download import fetch
        got = fetch(link, self.scratch / "in")
        check = check_update(project, contents("2.0.6"), got.name, download=got.record())
        self.assertIn("is not the one the catalogue lists (its checksum differs)", check.warnings[0])
        record = load_update_check(project)
        record["found"]["sha256"] = got.sha256
        save_update_check(project, record)
        self.assertEqual(check_update(project, contents("2.0.6"), got.name, download=got.record()).warnings, [])
        updated = apply_update(project, got.path, move=True, contents=contents("2.0.6"), download=got.record())
        self.assertIsNone(updated.download_url)                                       # good for this version only
        self.assertEqual(load_download(updated)["sha256"], got.sha256)                # but on record
        # a link the user gave is the recipe's, as before
        self.serve_pkg("/latest", "2.0.7")
        got = fetch(f"{self.site.url}/latest", self.scratch / "in2")
        updated = apply_update(updated, got.path, move=True, contents=contents("2.0.7"), download=got.record())
        self.assertEqual(updated.download_url, f"{self.site.url}/latest")
        self.assertTrue(body)


class TrackerApiTest(SiteCase, WebBase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.feed = f"{self.site.url}/appcast.xml"
        self.dir = make_project(self.projects, "demo", app_id=APP, extra=f"updates:\n  sparkle: {self.feed}\n")
        save_state(load_project(self.dir), app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        make_project(self.projects, "plain")
        self.site.routes["/appcast.xml"] = {"body": appcast(item("2.0.6"))}

    def feed_requests(self):
        return len([r for r in self.site.requests if r[1] == "/appcast.xml"])

    def by_name(self):
        return {p["name"]: p for p in self.client.get("/api/macos/projects").json()}

    def test_checks_of_what_is_due(self):
        listed = self.by_name()
        self.assertEqual((listed["demo"]["update"]["state"], listed["plain"]["update"]), ("unchecked", None))
        self.assertEqual(self.client.post("/api/macos/updates/check").status_code, 403)           # a write: needs the header
        r = self.client.post("/api/macos/updates/check", headers=H)
        self.assertEqual((r.status_code, r.json()), (200, {"checked": ["demo"], "available": ["demo"]}))
        self.assertEqual(self.by_name()["demo"]["update"],
                         {"state": "available", "version": "2.0.6", "current_version": "2.0.5",
                          "checked": load_update_check(load_project(self.dir))["at"]})
        # asked a moment ago: not again, unless forced
        self.assertEqual(self.client.post("/api/macos/updates/check", headers=H).json(), {"checked": [], "available": []})
        self.assertEqual(self.feed_requests(), 1)
        self.assertEqual(self.client.post("/api/macos/updates/check?force=true", headers=H).json()["checked"], ["demo"])
        self.assertEqual(self.feed_requests(), 2)
        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual((d["updates"]["state"], d["updates"]["found"]["url"], d["updates"]["source"]["host"]),
                         ("available", "https://dl.example.com/SuperApp-2.0.6.dmg", "127.0.0.1"))
        self.assertIsNone(self.client.get("/api/macos/projects/plain").json()["updates"])
        self.assertNotIn("update_check", json.dumps(d["recipe"]))                                # the recipe was not touched

    def test_check_now(self):
        r = self.client.post("/api/macos/projects/demo/check", headers=H)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["updates"]["state"], r.json()["update"]["version"]), ("available", "2.0.6"))
        self.site.routes["/appcast.xml"] = {"body": b"", "status": 500}
        r = self.client.post("/api/macos/projects/demo/check", headers=H).json()
        self.assertEqual((r["updates"]["state"], r["updates"]["error"]),
                         ("available", "127.0.0.1 answered 500 for the update feed"))             # the answer from before stays
        r = self.client.post("/api/macos/projects/plain/check", headers=H)
        self.assertEqual(r.status_code, 400)
        self.assertIn("names no update source", r.text)

    def test_watch_and_stop(self):
        d = self.client.put("/api/macos/projects/plain/updates", headers=H, json={"sparkle": self.feed}).json()
        self.assertEqual((d["recipe"]["updates"], d["updates"]["source"]["ref"]), ({"sparkle": self.feed}, self.feed))
        self.assertEqual(d["updates"]["found"]["version"], "2.0.6")                               # asked right away
        self.assertEqual(self.by_name()["plain"]["update"]["state"], "unknown")                   # nothing known to compare with
        r = self.client.put("/api/macos/projects/plain/updates", headers=H, json={"sparkle": "http://example.com/a.xml"})
        self.assertEqual(r.status_code, 400)
        d = self.client.put("/api/macos/projects/plain/updates", headers=H, json={"sparkle": None}).json()
        self.assertEqual((d["recipe"].get("updates"), d["updates"]), (None, None))
        self.assertIsNone(self.by_name()["plain"]["update"])

    def inspect(self, body):
        job = self.client.post("/api/macos/inspect", headers=H, json=body)
        self.assertEqual(job.status_code, 200, job.text)
        status = sse_events(self.client, f"/api/jobs/{job.json()['id']}/events")[-2][1]
        self.assertEqual(status["status"], "succeeded", status)
        return status["result"]

    def test_wizard_and_update_take_the_feed_along(self):
        app = make_app(self.tmp / "apps", "2.0.6", feed=self.feed)
        info = self.inspect({"path": str(app)})
        self.assertEqual(info["feed"], self.feed)
        new = {"name": "Super App", "identifier": "com.acme.pkg.superapp", "source_path": str(app)}
        d = self.client.post("/api/macos/projects", headers=H,
                             json={**new, "folder": "watched", "incoming_id": info["incoming_id"]}).json()
        self.assertEqual((d["recipe"]["updates"], d["installer"]["feed"], d["installer"]["feed_looked"]),
                         ({"sparkle": self.feed}, self.feed, True))
        self.assertEqual(d["updates"]["state"], "unchecked")
        info = self.inspect({"path": str(app)})
        d = self.client.post("/api/macos/projects", headers=H, json={
            **new, "folder": "unwatched", "incoming_id": info["incoming_id"], "watch_feed": False}).json()
        self.assertEqual((d["recipe"].get("updates"), d["updates"], d["installer"]["feed"]), (None, None, self.feed))
        # Update…: the comparison says which feed the new version names; it is taken when asked for
        set_update_source(self.dir, None)
        info = self.inspect({"path": str(app)})
        update = "/api/macos/projects/demo/update"
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((check["feed"], check["feed_watched"], check["relation"]), (self.feed, None, "newer"))
        d = self.client.post(update, headers=H, json={"incoming_id": info["incoming_id"], "watch_feed": True}).json()
        self.assertEqual(d["recipe"]["updates"], {"sparkle": self.feed})

    def test_the_catalogue_search_and_its_pick(self):
        casks = [cask(), cask("otherapp", name=["Other"], artifacts=[{"app": ["Other.app"]}])]
        for c in casks:
            self.site.routes[f"/api/cask/{c['token']}.json"] = {"body": json.dumps(c).encode()}
        self.site.routes["/api/cask.json"] = {"body": json.dumps(casks).encode(), "headers": {"ETag": '"v1"'}}
        save_contents(load_project(self.projects / "plain"), contents("2.0.5"))
        with mock.patch.object(tracker, "CASK_API", f"{self.site.url}/api"):
            r = self.client.get("/api/macos/projects/plain/casks").json()
            self.assertEqual(([c["token"] for c in r["results"]], r["terms"]["ids"], r["catalogue"]["count"], r["catalogue"]["stale"]),
                             (["superapp"], [BUNDLE], 2, None))
            self.assertEqual([c["token"] for c in self.client.get("/api/macos/projects/plain/casks?q=other").json()["results"]], ["otherapp"])
            self.assertTrue((self.tmp / "cache" / "casks.json").is_file())                        # next to the config, not in a project
            self.assertEqual(len([x for x in self.site.requests if x[1] == "/api/cask.json"]), 1)
            d = self.client.put("/api/macos/projects/plain/updates", headers=H, json={"cask": "superapp"}).json()
            self.assertEqual((d["recipe"]["updates"], d["updates"]["source"]["name"], d["updates"]["found"]["version"]),
                             ({"cask": "superapp"}, "superapp", "2.0.6"))
            self.assertEqual(self.by_name()["plain"]["update"]["state"], "available")
            for bad in ({"cask": "Not A Token"}, {"cask": "superapp", "sparkle": self.feed}):
                self.assertEqual(self.client.put("/api/macos/projects/plain/updates", headers=H, json=bad).status_code, 400, bad)

    def test_a_link_of_one_version_is_not_kept_as_the_recipes(self):
        self.serve_pkg("/dl/SuperApp-2.0.6.pkg", "2.0.6")
        link = f"{self.site.url}/dl/SuperApp-2.0.6.pkg"
        self.site.routes["/appcast.xml"] = {"body": appcast(item("2.0.6", url=link))}
        self.client.post("/api/macos/projects/demo/check", headers=H)
        self.assertEqual(self.client.get("/api/macos/projects/demo").json()["updates"]["get_url"], link)
        info = self.inspect({"url": link})
        update = "/api/macos/projects/demo/update"
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((check["relation"], check["keeps_link"]), ("newer", False))
        d = self.client.post(update, headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((d["recipe"].get("download"), d["download"]["url"], d["download"]["last"]["url"], d["updates"]["state"]),
                         (None, None, link, "staged"))

    def test_contents_from_before_say_nothing_about_a_feed(self):
        project = load_project(self.dir)
        save_contents(project, contents("2.0.5"))                                                 # as kept before feeds were read
        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual((d["installer"]["feed"], d["installer"]["feed_looked"]), (None, False))


if __name__ == "__main__":
    unittest.main()
