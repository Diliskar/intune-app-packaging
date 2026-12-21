"""A .zip as the installer (sources.open_source): what is inside it, what is refused, and the way
through a build, a download, the wizard and Update…."""
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.builder import build  # noqa: E402
from macpackager.download import fetch  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.scaffold import create_project, inspect_installer  # noqa: E402
from macpackager.sources import open_source  # noqa: E402
from macpackager.state import save_state  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

try:        # `unittest discover -s tests` and `unittest tests.test_zip` name the modules differently
    from test_download import SiteCase
    from test_tracker import FEED, make_app
    from test_update import APP, BUNDLE, make_pkg
    from test_web import H, WebBase, make_project, sse_events
except ImportError:
    from tests.test_download import SiteCase
    from tests.test_tracker import FEED, make_app
    from tests.test_update import APP, BUNDLE, make_pkg
    from tests.test_web import H, WebBase, make_project, sse_events


def zipped(item: Path, archive: Path, keep_parent=True) -> Path:
    """Zip a file or folder the way vendors (and the Finder) do."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc"] + (["--keepParent"] if keep_parent else [])
                   + [str(item), str(archive)], check=True, capture_output=True)
    return archive


class ZipCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._zip = tempfile.TemporaryDirectory()
        self.addCleanup(self._zip.cleanup)
        self.z = Path(self._zip.name).resolve()

    def app_zip(self, version="2.0.6", feed=None, name="SuperApp.zip") -> Path:
        app = make_app(self.z / f"apps-{version}", version, feed=feed)
        helper = app / "Contents" / "MacOS" / "helper"
        helper.write_text("#!/bin/sh\n")
        helper.chmod(0o755)
        (app / "Contents" / "Current").symlink_to("MacOS")           # bundles are full of these
        return zipped(app, self.z / "zips" / version / name)

    def opened(self, archive: Path):
        with tempfile.TemporaryDirectory() as work, open_source(archive, Path(work)) as src:
            return src.kind, src.path.name, [(b.bundle_id, b.version, b.install_path) for b in src.bundles], src.feed_url


class ZipSourceTest(ZipCase):
    def test_an_app_in_a_zip(self):
        self.assertEqual(self.opened(self.app_zip(feed=FEED)),
                         ("app", "Super App.app", [(BUNDLE, "2.0.6", "/Applications/Super App.app")], FEED))
        info = inspect_installer(self.app_zip("2.0.7"))
        self.assertEqual((info["source_type"], info["kind"], info["inner"], info["suggested"]["name"], info["suggested"]["version"]),
                         ("zip", "app", "Super App.app", "Super App", "2.0.7"))

    def test_what_else_a_zip_may_hold(self):
        pkg = make_pkg(self.z / "made", "3.1")
        (self.z / "wrapped" / "Super App 3.1").mkdir(parents=True)
        os.replace(pkg, self.z / "wrapped" / "Super App 3.1" / pkg.name)
        (self.z / "wrapped" / "Super App 3.1" / ".DS_Store").write_bytes(b"x")
        kind, inner, bundles, _ = self.opened(zipped(self.z / "wrapped" / "Super App 3.1", self.z / "zips" / "pkg.zip"))
        self.assertEqual((kind, inner, bundles[0][1]), ("pkg", pkg.name, "3.1"))      # inside the one folder the archive wraps
        # a pkg next to an app is what installs, as on a disk image
        both = self.z / "both"
        make_app(both, "1.0")
        make_pkg(both, "1.0")
        self.assertEqual(self.opened(zipped(both, self.z / "zips" / "both.zip", keep_parent=False))[0], "pkg")

    def test_refused(self):
        notes = self.z / "notes"
        notes.mkdir()
        (notes / "readme.txt").write_text("hello")
        two = self.z / "two"
        make_app(two, "1.0", name="One")
        make_app(two, "1.0", name="Two")
        inner = self.z / "inner"
        inner.mkdir()
        zipped(make_app(self.z / "a", "1.0"), inner / "App.zip")
        (self.z / "zips").mkdir(exist_ok=True)
        (self.z / "zips" / "broken.zip").write_bytes(b"PK\x03\x04" + b"\0" * 200)
        for name, path, said in (
                ("nothing", zipped(notes, self.z / "zips" / "notes.zip"), "no .app, .pkg or .dmg found in notes.zip"),
                ("two apps", zipped(two, self.z / "zips" / "two.zip", keep_parent=False), "ambiguous contents of two.zip, found: One.app, Two.app"),
                ("a zip in a zip", zipped(inner, self.z / "zips" / "outer.zip", keep_parent=False), "no .app, .pkg or .dmg found"),
                ("no zip", self.z / "zips" / "broken.zip", "broken.zip is not a zip archive")):
            with self.subTest(name), self.assertRaises(PackagingError) as ctx:
                self.opened(path)
            self.assertIn(said, str(ctx.exception))

    def test_an_archive_never_writes_outside_its_folder(self):
        outside = self.z / "work" / "escaped.txt"
        for entry in ("../escaped.txt", "a/../../escaped.txt", "/tmp/macpkg-escaped.txt"):
            evil = self.z / "evil.zip"
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("Good.app/Contents/Info.plist", "x")
                zf.writestr(entry, "escaped")
            work = self.z / "work" / "inside"
            work.mkdir(parents=True, exist_ok=True)
            with self.subTest(entry=entry), self.assertRaises(PackagingError) as ctx:
                with open_source(evil, work):
                    pass
            self.assertIn("leads outside the archive", str(ctx.exception))
            self.assertEqual([p.name for p in work.iterdir()], [])                    # refused before anything is unpacked
        self.assertFalse(outside.exists())
        self.assertFalse(Path("/tmp/macpkg-escaped.txt").exists())

    def test_build_keeps_what_a_bundle_needs(self):
        project = create_project(self.z / "proj", name="Super App", source=str(self.app_zip()), identifier="com.x.pkg.superapp")
        result = build(project, self.z / "dist")
        self.assertEqual((result.version, result.bundles[0].install_path, result.contents["inner"]),
                         ("2.0.6", "/Applications/Super App.app", "Super App.app"))
        subprocess.run(["/usr/sbin/pkgutil", "--expand-full", str(result.pkg_path), str(self.z / "x")], check=True, capture_output=True)
        app = self.z / "x" / "com.x.pkg.superapp.pkg" / "Payload" / "Applications" / "Super App.app" / "Contents"
        self.assertTrue((app / "Current").is_symlink())
        self.assertEqual(os.readlink(app / "Current"), "MacOS")
        self.assertTrue(os.access(app / "MacOS" / "helper", os.X_OK))


class ZipLinkTest(ZipCase, SiteCase):
    def test_a_zip_from_a_link(self):
        body = self.app_zip().read_bytes()
        self.site.routes["/dl/SuperApp-2.0.6.zip"] = {"body": body}
        self.site.routes["/download"] = {"body": body, "headers": {"Content-Type": "application/octet-stream"}}
        self.site.routes["/fake.zip"] = {"body": b"this is no archive"}
        got = fetch(f"{self.site.url}/dl/SuperApp-2.0.6.zip", self.scratch / "in")
        self.assertEqual((got.name, got.size), ("SuperApp-2.0.6.zip", len(body)))
        self.assertEqual(self.opened(got.path)[1], "Super App.app")
        self.assertEqual(fetch(f"{self.site.url}/download", self.scratch / "in2").name, "download.zip")    # named by what it is
        with self.assertRaises(PackagingError) as ctx:
            fetch(f"{self.site.url}/fake.zip", self.scratch / "bad")
        self.assertIn("fake.zip from 127.0.0.1 is not a zip archive", str(ctx.exception))
        self.assertEqual(list((self.scratch / "bad").iterdir()), [])


class ZipApiTest(ZipCase, WebBase):
    def inspect(self, body, expect="succeeded"):
        job = self.client.post("/api/macos/inspect", headers=H, json=body)
        self.assertEqual(job.status_code, 200, job.text)
        status = sse_events(self.client, f"/api/jobs/{job.json()['id']}/events")[-2][1]
        self.assertEqual(status["status"], expect, status)
        return status.get("result") or status

    def upload(self, archive: Path):
        r = self.client.post("/api/macos/incoming", headers=H, files={"file": (archive.name, archive.read_bytes())})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def test_wizard_and_update_with_a_zip(self):
        info = self.inspect({"incoming_id": self.upload(self.app_zip("2.0.5", feed=FEED))})
        self.assertEqual((info["source_type"], info["kind"], info["apps"][0]["version"], info["feed"], bool(info["icon_url"])),
                         ("zip", "app", "2.0.5", FEED, False))
        d = self.client.post("/api/macos/projects", headers=H, json={
            "folder": "superapp", "name": "Super App", "identifier": "com.acme.pkg.superapp",
            "incoming_id": info["incoming_id"]}).json()
        self.assertEqual((d["recipe"]["source"], d["source"]["kind"], d["installer"]["inner"], d["recipe"]["updates"]),
                         ("source/SuperApp.zip", "zip", "Super App.app", {"sparkle": FEED}))
        project = load_project(self.tmp / "projects" / "superapp")
        save_state(project, app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="1")
        # the next version, again as a zip
        info = self.inspect({"incoming_id": self.upload(self.app_zip("2.0.6", feed=FEED, name="SuperApp-2.0.6.zip"))})
        update = "/api/macos/projects/superapp/update"
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((check["new_version"], check["inner"], check["warnings"]), ("2.0.6", "Super App.app", []))
        d = self.client.post(update, headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual(d["recipe"]["source"], "source/SuperApp-2.0.6.zip")

    def test_a_zip_without_an_installer_is_said_at_the_inspection(self):
        notes = self.z / "notes"
        notes.mkdir()
        (notes / "readme.txt").write_text("hello")
        status = self.inspect({"incoming_id": self.upload(zipped(notes, self.z / "notes.zip"))}, expect="failed")
        self.assertIn("no .app, .pkg or .dmg found in notes.zip", status["error"])


if __name__ == "__main__":
    unittest.main()
