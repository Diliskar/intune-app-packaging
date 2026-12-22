"""Update…: a new installer for an existing project (update.py, the API and the CLI)."""
import io
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, workflow  # noqa: E402
from macpackager.plan import publish_plan  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.state import load_contents, load_state, save_contents, save_state  # noqa: E402
from macpackager.update import apply_update, check_update, compare_offered, compare_versions  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

try:        # `unittest discover -s tests` and `unittest tests.test_update` name the modules differently
    from test_web import H, WebBase, make_project, sse_events
except ImportError:
    from tests.test_web import H, WebBase, make_project, sse_events

APP = "3f0f2c6f-2d77-4d07-9f2a-09128b965c22"
BUNDLE = "com.acme.superapp"


def contents(version="2.0.6", bundle_id=BUNDLE, kind="app", name="Super App", **more):
    """more: build="…" for what an inspection of today keeps besides (the app's CFBundleVersion)."""
    return {"kind": kind, "inner": f"{name}.app" if kind == "app" else f"{name}.pkg", "pkg_identifier": None,
            "pkg_version": None, "items": [{"path": f"/Applications/{name}.app", "bundle_id": bundle_id, "version": version,
                                            **more}]}


def make_pkg(folder: Path, version: str, name="Super App", bundle_id=BUNDLE, file_name=None) -> Path:
    """A real component pkg that installs /Applications/<name>.app."""
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        app = Path(tmp) / "root" / "Applications" / f"{name}.app" / "Contents"
        (app / "MacOS").mkdir(parents=True)
        (app / "MacOS" / name).write_text("#!/bin/sh\n")
        with (app / "Info.plist").open("wb") as fh:
            plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version,
                           "CFBundleExecutable": name, "CFBundlePackageType": "APPL"}, fh)
        pkg = folder / (file_name or f"{name}-{version}.pkg")
        subprocess.run(["/usr/bin/pkgbuild", "--quiet", "--root", str(Path(tmp) / "root"), "--identifier",
                        "com.acme.pkg.superapp", "--version", version, "--install-location", "/", str(pkg)],
                       check=True, capture_output=True)
    return pkg


class CompareVersionsTest(unittest.TestCase):
    def test_by_numbers(self):
        for a, b, expected in (("2.0.6", "2.0.5", 1), ("2.0.5", "2.0.6", -1), ("2.0.5", "2.0.5", 0),
                               ("134.0", "134.0.2", -1), ("10.2", "9.9", 1), ("1.0", "1.0.0", None),
                               ("6.3.1 (12400)", "6.3.1 (12345)", 1), ("2.0b2", "2.0b1", 1),
                               ("1.0-beta", "1.0", None), ("release", "1.0", None), (None, "1.0", None), ("", "", None)):
            with self.subTest(a=a, b=b):
                self.assertEqual(compare_versions(a, b), expected)


    def test_a_version_offered_in_its_long_form(self):
        # Rhino 8 shows 8.38 and keeps 8.38.26343.13002 as its build number; the catalogue names the latter
        long = "8.38.26343.13002"
        for found, version, build, expected in (
                (long, "8.38", long, 0),                        # the same: by the numbers alone it was "newer" for ever
                ("8.38.26400.1", "8.38", long, 1),              # a later build of 8.38
                (long, "8.38", "8.38.26400.1", -1),
                ("8.39.26350.1", "8.38", long, 1),              # no long form of 8.38: as before
                (long, "8.38", None, 1),                        # no build number known: as before
                (long, "8.38", "112", 1),                       # a count of builds says nothing here
                ("2.0.1", "2.0", "2.0.0", 1), ("2.0.1", "2.0", "2.0.1", 0),
                ("8.38", "8.38", long, 0), ("8.37", "8.38", long, -1), ("nightly", "8.38", long, None)):
            with self.subTest(found=found, build=build):
                self.assertEqual(compare_offered(found, version, build), expected)
        asked = []
        self.assertEqual(compare_offered("2.0.6", "2.0.5", lambda: asked.append(1)), 1)      # only asked where it decides
        self.assertEqual((compare_offered(long, "8.38", lambda: asked.append(1) or long), asked), (0, [1]))


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.dir = make_project(self.tmp / "projects", "demo", app_id=APP)
        self.addCleanup(self._tmp.cleanup)

    def project(self, **state):
        project = load_project(self.dir)
        if state:
            save_state(project, **state)
        return project

    def test_against_what_is_in_intune(self):
        project = self.project(app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        check = check_update(project, contents(), "Super App 2.0.6.dmg")
        self.assertEqual((check.relation, check.current_from, check.current_version, check.current_bundle_id),
                         ("newer", "intune", "2.0.5", BUNDLE))
        self.assertEqual((check.new_version, check.new_bundle_id, check.kind, check.inner, check.installer, check.warnings),
                         ("2.0.6", BUNDLE, "app", "Super App.app", "Super App 2.0.6.dmg", []))
        self.assertEqual(check.current_source, "src.pkg")

        same = check_update(project, contents("2.0.5"), "a.dmg")
        self.assertEqual(same.relation, "same")
        self.assertIn("same version as the one in Intune (2.0.5): Publish uploads it again", same.warnings[0])
        older = check_update(project, contents("2.0.4"), "a.dmg")
        self.assertEqual((older.relation, older.warnings),
                         ("older", ["this installer (2.0.4) is older than the version in Intune (2.0.5)"]))
        other = check_update(project, contents("3.0", "com.acme.other"), "a.dmg")
        self.assertEqual(other.relation, "newer")
        self.assertIn(f"a different app: it is detected as com.acme.other, the one in Intune as {BUNDLE}", other.warnings[0])
        self.assertEqual(check_update(project, contents("3.0", BUNDLE.upper()), "a.dmg").warnings, [])

        bare = check_update(project, {"kind": "pkg", "inner": "conf.pkg", "pkg_identifier": "com.acme.conf",
                                      "pkg_version": "7", "items": []}, "conf.pkg")
        self.assertEqual((bare.new_version, bare.new_bundle_id, bare.relation), ("7", "com.acme.conf", "newer"))
        self.assertTrue(any("no app was found" in w and "com.acme.conf" in w for w in bare.warnings), bare.warnings)

        # the package in Intune went by the installer's package identifier, because its app was not
        # found then (Foxit PDF Reader): the same installer read right is no "different app"
        project = self.project(version="12.1", bundle_id="com.acme.pkg.superapp")
        found = check_update(project, {**contents("2026.2.2", kind="pkg"), "pkg_identifier": "com.acme.pkg.superapp",
                                       "pkg_version": "12.1"}, "a.pkg")
        self.assertEqual((found.new_version, found.new_bundle_id, len(found.warnings)), ("2026.2.2", BUNDLE, 1))
        self.assertIn("is detected by the installer's package identifier (com.acme.pkg.superapp), because no app was "
                      f"found in it; this one is detected by its app ({BUNDLE})", found.warnings[0])

    def test_two_builds_of_the_version_both_show(self):
        old, new = "8.38.26343.13002", "8.38.26400.1"
        project = self.project(app_id=APP, version="8.38", build=old, bundle_id=BUNDLE, content_version="6")
        check = check_update(project, contents("8.38", build=new), "rhino.dmg")
        self.assertEqual((check.relation, check.new_version, check.current_version, check.new_build, check.current_build),
                         ("newer", "8.38", "8.38", new, old))
        self.assertEqual(len(check.warnings), 1)
        self.assertIn(f"both show version 8.38; this installer is a newer build of it ({new}) than the one in Intune ({old})",
                      check.warnings[0])
        self.assertIn("Macs that have the older build already count as up to date", check.warnings[0])
        back = check_update(self.project(build=new), contents("8.38", build=old), "rhino.dmg")
        self.assertEqual((back.relation, back.warnings), ("older", [f"this installer ({old}) is older than the version in Intune ({new})"]))
        # the same build, a count of builds, or none on record: the version is all there is, as before
        for kept, build in ((old, old), ("112", "113"), (None, new), (old, None)):
            with self.subTest(kept=kept, build=build):
                same = check_update(self.project(build=kept), contents("8.38", **({"build": build} if build else {})), "rhino.dmg")
                self.assertEqual((same.relation, same.new_build, same.current_build), ("same", None, None))
                self.assertIn("same version as the one in Intune (8.38)", same.warnings[0])

    def test_against_the_project_when_nothing_is_published(self):
        project = self.project()
        check = check_update(project, contents(), "a.dmg")
        self.assertEqual((check.relation, check.current_from, check.current_version), ("unknown", None, None))
        save_contents(project, contents("2.0.5", kind="pkg"))
        check = check_update(project, contents(), "a.dmg")
        self.assertEqual((check.relation, check.current_from, check.current_version, check.current_bundle_id),
                         ("newer", "installer", "2.0.5", BUNDLE))
        self.assertTrue(any("held a pkg, this one holds an app" in w for w in check.warnings), check.warnings)
        # an upload on record for another app id says nothing about this one
        save_state(project, app_id="another", version="9.9")
        self.assertEqual(check_update(project, contents(), "a.dmg").current_from, "installer")

    def test_installer_by_reference(self):
        project = self.project(app_id=APP, version="2.0.5", fingerprint=workflow.package_fingerprint(load_project(self.dir), None),
                               content_version="6")
        self.assertFalse(workflow.needs_upload(project))
        new = self.tmp / "Downloads" / "Super App 2.0.6.pkg"
        new.parent.mkdir()
        new.write_bytes(b"new vendor pkg")
        before = (self.dir / "recipe.yaml").read_text()
        updated = apply_update(project, new, contents=contents())
        self.assertEqual(updated.source, new)
        after = (self.dir / "recipe.yaml").read_text()
        self.assertEqual([line for line in after.splitlines() if line not in before.splitlines()],
                         [f"source: {new}"])
        self.assertTrue((self.dir / "src.pkg").exists())              # the old one is left alone
        self.assertEqual(load_contents(updated)["items"][0]["version"], "2.0.6")
        self.assertTrue(workflow.needs_upload(updated))
        plan = publish_plan(updated)
        self.assertEqual((plan.action, plan.reason, plan.version_in_intune, plan.version_new),
                         ("upload", "the package inputs changed since the last upload", "2.0.5", "2.0.6"))
        self.assertEqual(load_state(updated)["version"], "2.0.5")     # what is in Intune is still on record
        with self.assertRaises(PackagingError):
            apply_update(updated, self.tmp / "nope.pkg")
        with self.assertRaises(PackagingError) as cm:           # nothing to update to
            apply_update(updated, new, copy=True)
        self.assertEqual(str(cm.exception), "this is the installer the project already uses")
        self.assertEqual(load_project(self.dir).source, new)

    def test_copy_move_replace_and_remove(self):
        project = self.project()
        downloads = self.tmp / "Downloads"
        downloads.mkdir()
        first = downloads / "Vendor.pkg"
        first.write_bytes(b"version one")
        project = apply_update(project, first, copy=True, remove_old=True)
        self.assertEqual((project.source, project.source.read_bytes()), (self.dir / "source" / "Vendor.pkg", b"version one"))
        self.assertIn("\nsource: source/Vendor.pkg\n", (self.dir / "recipe.yaml").read_text())
        self.assertTrue(first.exists())                               # copied
        self.assertFalse((self.dir / "src.pkg").exists())             # the previous installer was inside the project

        first.write_bytes(b"version two")                             # vendors keep the file name
        project = apply_update(project, first, move=True, remove_old=True)
        self.assertEqual(project.source.read_bytes(), b"version two")
        self.assertFalse(first.exists())                              # moved (an upload)
        self.assertEqual(sorted(p.name for p in (self.dir / "source").iterdir()), ["Vendor.pkg"])

        other = downloads / "Vendor 3.pkg"
        other.write_bytes(b"version three")
        project = apply_update(project, other, copy=True)
        self.assertEqual(sorted(p.name for p in (self.dir / "source").iterdir()), ["Vendor 3.pkg", "Vendor.pkg"])
        outside = downloads / "Elsewhere.pkg"
        outside.write_bytes(b"four")
        project = apply_update(project, outside, remove_old=True)     # by reference; the old copy goes
        self.assertEqual(sorted(p.name for p in (self.dir / "source").iterdir()), ["Vendor.pkg"])
        project = apply_update(project, other, remove_old=True)       # the old one is not in the project: it stays
        self.assertTrue(outside.exists())
        self.assertEqual(load_project(self.dir).source, other)

    def test_a_pinned_version_follows(self):
        text = (self.dir / "recipe.yaml").read_text().replace("identifier:", 'version: "2.0.5"   # pinned\nidentifier:')
        (self.dir / "recipe.yaml").write_text(text)
        project = self.project()
        check = check_update(project, contents(), "a.pkg")
        self.assertEqual(check.version_pinned, "2.0.5")
        self.assertIn("the recipe sets the version itself (2.0.5): it is changed to 2.0.6", check.warnings)
        new = self.tmp / "a.pkg"
        new.write_bytes(b"x")
        updated = apply_update(project, new, contents=contents())
        self.assertEqual(updated.version, "2.0.6")
        self.assertIn('version: "2.0.6"   # pinned', (self.dir / "recipe.yaml").read_text())

    def test_cli(self):
        new = make_pkg(self.tmp / "Downloads", "2.0.6")
        self.project(app_id=APP, version="2.0.6", bundle_id=BUNDLE, content_version="6")
        out = io.StringIO()
        with mock.patch.object(cli.logging, "basicConfig"), redirect_stdout(out):
            code = cli.main(["update", str(self.dir), str(new), "--copy"])
        self.assertEqual(code, 0, out.getvalue())
        text = out.getvalue()
        self.assertIn(f"in Intune:  2.0.6 ({BUNDLE})", text)
        self.assertIn(f"new:        2.0.6 ({BUNDLE}), same", text)
        self.assertIn("warning:    this installer has the same version as the one in Intune (2.0.6)", text)
        self.assertEqual(load_project(self.dir).source, self.dir / "source" / "Super App-2.0.6.pkg")
        self.assertIn("macpackager publish", text)


class UpdateApiTest(WebBase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.dir = make_project(self.projects, "demo", app_id=APP)
        save_state(load_project(self.dir), app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")

    def inspect(self, body):
        job = self.client.post("/api/macos/inspect", headers=H, json=body)
        self.assertEqual(job.status_code, 200, job.text)
        status = sse_events(self.client, f"/api/jobs/{job.json()['id']}/events")[-2][1]
        self.assertEqual(status["status"], "succeeded", status)
        return status["result"]

    def update(self, incoming_id, dry_run=False, **body):
        return self.client.post(f"/api/macos/projects/demo/update{'?dry_run=true' if dry_run else ''}", headers=H,
                                json={"incoming_id": incoming_id, **body})

    def test_an_uploaded_installer(self):
        pkg = make_pkg(self.tmp / "Downloads", "2.0.6")
        up = self.client.post("/api/macos/incoming", headers=H, files={"file": (pkg.name, pkg.read_bytes())}).json()
        self.assertEqual(self.update(up["id"], dry_run=True).status_code, 400)       # not inspected yet
        info = self.inspect({"incoming_id": up["id"]})
        self.assertEqual((info["uploaded"], info["apps"][0]["version"]), (True, "2.0.6"))

        check = self.update(info["incoming_id"], dry_run=True)
        self.assertEqual(check.status_code, 200, check.text)
        check = check.json()
        self.assertEqual((check["relation"], check["current_version"], check["new_version"], check["current_from"]),
                         ("newer", "2.0.5", "2.0.6", "intune"))
        self.assertEqual((check["uploaded"], check["copy_default"], check["replaces"], check["warnings"]),
                         (True, True, False, []))
        self.assertEqual(check["old_source"], {"name": "src.pkg", "exists": True, "rel": "src.pkg"})
        self.assertEqual(self.client.get("/api/macos/projects/demo").json()["recipe"]["source"], "src.pkg")   # only looked

        d = self.update(info["incoming_id"], remove_old=True)
        self.assertEqual(d.status_code, 200, d.text)
        d = d.json()
        self.assertEqual((d["recipe"]["source"], d["status"], d["source"]["exists"]),
                         (f"source/{pkg.name}", "changed", True))
        self.assertEqual(d["installer"]["items"], [{"path": "/Applications/Super App.app", "bundle_id": BUNDLE, "version": "2.0.6",
                                                    "build": None}])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.suffix == ".pkg"), [])       # old installer removed
        self.assertFalse((self.projects / ".incoming" / up["id"]).exists())
        plan = self.client.get("/api/macos/projects/demo/plan").json()
        self.assertEqual((plan["action"], plan["version_in_intune"], plan["version_new"]), ("upload", "2.0.5", "2.0.6"))
        self.assertEqual(self.update(up["id"]).status_code, 404)                     # used up

    def test_an_installer_on_this_mac(self):
        pkg = make_pkg(self.tmp / "Downloads", "2.0.4", bundle_id="com.acme.other")
        info = self.inspect({"path": str(pkg)})
        check = self.update(info["incoming_id"], dry_run=True).json()
        self.assertEqual((check["relation"], check["uploaded"], check["source"]), ("older", False, str(pkg.resolve())))
        self.assertEqual(len(check["warnings"]), 2)
        d = self.update(info["incoming_id"]).json()
        self.assertEqual((d["recipe"]["source"], d["source"]["path"]), (str(pkg.resolve()), str(pkg.resolve())))
        self.assertTrue((self.dir / "src.pkg").exists())

        # the same file again: said in the comparison, refused as an update
        info = self.inspect({"path": str(pkg)})
        check = self.update(info["incoming_id"], dry_run=True).json()
        self.assertEqual(check["warnings"][0], "this is the installer the project already uses")
        r = self.update(info["incoming_id"])
        self.assertEqual((r.status_code, r.json()["detail"]), (400, "this is the installer the project already uses"))

        newer = make_pkg(self.tmp / "Downloads", "2.1")
        info = self.inspect({"path": str(newer)})
        d = self.update(info["incoming_id"], copy_source=True).json()
        self.assertEqual(d["recipe"]["source"], f"source/{newer.name}")
        self.assertTrue(newer.exists())

    def test_refusals(self):
        self.assertEqual(self.update("../x").status_code, 400)
        self.assertEqual(self.update("0123456789abcdef").status_code, 404)
        pkg = make_pkg(self.tmp / "Downloads", "2.0.6")
        info = self.inspect({"path": str(pkg)})
        pkg.unlink()
        self.assertEqual(self.update(info["incoming_id"], dry_run=True).status_code, 400)
        r = self.client.post("/api/macos/projects/demo/update", json={"incoming_id": info["incoming_id"]})
        self.assertEqual(r.status_code, 403)                                         # a write without the header
        self.assertEqual(self.client.post("/api/macos/projects/nope/update", headers=H,
                                          json={"incoming_id": info["incoming_id"]}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
