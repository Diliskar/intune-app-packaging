"""Offline tests: encryption format, recipe parsing, and real pkg builds.

Run: python -m unittest discover -s tests -v
"""
import plistlib
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.builder import build  # noqa: E402
from macpackager.intune.encrypt import decrypt_file, encrypt_file  # noqa: E402
from macpackager.intune.macos import app_body  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.sources import open_source  # noqa: E402


def make_app(parent: Path, name="Demo", bundle_id="com.example.demo", version="1.2.3") -> Path:
    app = parent / f"{name}.app"
    macos = app / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    (macos / name).write_text("#!/bin/sh\necho hi\n")
    (macos / name).chmod(0o755)
    with (app / "Contents" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version,
                       "CFBundleExecutable": name, "CFBundlePackageType": "APPL"}, fh)
    return app


def expand(pkg: Path, dest: Path) -> Path:
    subprocess.run(["/usr/sbin/pkgutil", "--expand-full", str(pkg), str(dest)], check=True)
    return dest


class EncryptionTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "a.pkg"
            src.write_bytes(bytes(range(256)) * 40000 + b"tail")  # ~10MB, not block aligned
            res = encrypt_file(src, tmp / "a.bin")
            self.assertEqual(res.size, src.stat().st_size)
            self.assertEqual(res.size_encrypted, 48 + (res.size // 16 + 1) * 16)
            decrypt_file(tmp / "a.bin", tmp / "b.pkg", res.file_encryption_info)
            self.assertEqual((tmp / "b.pkg").read_bytes(), src.read_bytes())


class BuildTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.app = make_app(self.tmp / "src")
        proj = self.tmp / "proj"
        (proj / "files").mkdir(parents=True)
        (proj / "scripts").mkdir()
        (proj / "files" / "com.example.demo.plist").write_text("<plist/>")
        (proj / "scripts" / "postinstall.sh").write_text("#!/bin/sh\nexit 0\n")
        (proj / "recipe.yaml").write_text(f"""
name: Demo App
source: {self.app}
identifier: com.example.pkg.demo
files:
  - src: files/com.example.demo.plist
    dest: /Library/Preferences/com.example.demo.plist
    mode: "0644"
scripts:
  postinstall: scripts/postinstall.sh
intune:
  publisher: Example
  minimumOS: "14.0"
  assignments:
    - intent: required
      group: allDevices
""")
        self.proj = proj

    def tearDown(self):
        self._tmp.cleanup()

    def test_build_from_app(self):
        project = load_project(self.proj)
        res = build(project, self.tmp / "dist")
        self.assertTrue(res.pkg_path.is_file())
        self.assertEqual(res.version, "1.2.3")
        self.assertEqual(res.bundles[0].bundle_id, "com.example.demo")
        self.assertEqual(res.bundles[0].install_path, "/Applications/Demo.app")
        self.assertEqual(res.contents, {"kind": "app", "inner": "Demo.app", "pkg_identifier": None, "pkg_version": None, "signer": None, "feed": None, "items": [
            {"path": "/Applications/Demo.app", "bundle_id": "com.example.demo", "version": "1.2.3"}]})

        x = expand(res.pkg_path, self.tmp / "x")
        comp = x / "com.example.pkg.demo.pkg"
        payload = comp / "Payload"
        self.assertTrue((payload / "Applications/Demo.app/Contents/Info.plist").is_file())
        self.assertTrue((payload / "Library/Preferences/com.example.demo.plist").is_file())
        self.assertTrue((comp / "Scripts" / "postinstall").is_file())
        # Bundle must not be relocatable.
        info = ET.parse(comp / "PackageInfo").getroot()
        relocate = info.find("relocate")
        self.assertTrue(relocate is None or len(relocate) == 0)

        body = app_body(project.intune, res)
        self.assertEqual(body["primaryBundleId"], "com.example.demo")
        self.assertEqual(body["minimumSupportedOperatingSystem"]["v14_0"], True)

    def test_inspect_and_rewrap_pkg(self):
        first = build(load_project(self.proj), self.tmp / "dist1")
        with tempfile.TemporaryDirectory() as w, open_source(first.pkg_path, Path(w)) as src:
            self.assertTrue(src.is_distribution)
            self.assertEqual(src.primary_bundle.bundle_id, "com.example.demo")

        # pkg source without customisations -> passthrough
        bare = self.tmp / "bare"
        bare.mkdir()
        (bare / "recipe.yaml").write_text(
            f"name: Bare\nsource: {first.pkg_path}\nidentifier: com.example.pkg.bare\n")
        res = build(load_project(bare), self.tmp / "dist2")
        self.assertTrue(res.passthrough)
        self.assertEqual(res.pkg_path.read_bytes(), first.pkg_path.read_bytes())
        self.assertEqual((res.contents["kind"], res.contents["inner"], [i["path"] for i in res.contents["items"]]),
                         ("pkg", first.pkg_path.name, ["/Applications/Demo.app"]))

        # pkg source with an extra file -> vendor components + our component
        (bare / "extra.txt").write_text("x")
        (bare / "recipe.yaml").write_text(
            f"name: Wrapped\nsource: {first.pkg_path}\nidentifier: com.example.pkg.wrapped\n"
            "files:\n  - src: extra.txt\n    dest: /Library/Example/extra.txt\n")
        res = build(load_project(bare), self.tmp / "dist3")
        self.assertFalse(res.passthrough)
        self.assertEqual(res.components, ["com.example.pkg.demo.pkg", "com.example.pkg.wrapped.pkg"])
        self.assertEqual(res.bundles[0].bundle_id, "com.example.demo")

    def test_a_build_remembers_what_the_installer_contains(self):
        import os
        from macpackager import workflow
        from macpackager.state import load_contents, load_state, save_state
        project = load_project(self.proj)
        self.assertIsNone(load_contents(project))
        save_state(project, app_id="x")
        stamp = load_state(project)["updated"]
        workflow.build_project(project, progress=lambda m: None)
        got = load_contents(project)
        self.assertEqual((got["kind"], got["inner"], got["items"][0]["bundle_id"]), ("app", "Demo.app", "com.example.demo"))
        self.assertNotIn("sig", got)
        self.assertEqual(load_state(project)["updated"], stamp)        # "last upload" is not touched
        self.assertEqual(load_state(project)["app_id"], "x")
        # another installer at the same path (a new download): what was known no longer applies
        st = self.app.stat()
        os.utime(self.app, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        self.assertIsNone(load_contents(project))

    def test_nested_bundles_are_not_listed_separately(self):
        from macpackager.sources import BundleInfo, SourceInfo, describe_contents
        src = SourceInfo(kind="pkg", path=Path("/x/Vendor.pkg"), pkg_identifier="com.vendor.pkg", bundles=[
            BundleInfo("com.vendor.app", "2.0", "/Applications/Vendor.app"),
            BundleInfo("com.vendor.helper", "2.0", "/Applications/Vendor.app/Contents/Library/Helper.app"),
            BundleInfo("com.vendor.plugin", "1.0", "/Library/Internet Plug-Ins/Vendor.plugin/")])
        self.assertEqual([i["path"] for i in describe_contents(src)["items"]],
                         ["/Applications/Vendor.app", "/Library/Internet Plug-Ins/Vendor.plugin"])

    def test_quarantine_is_stripped(self):
        subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine", "0081;00000000;Test;", str(self.app)],
                       check=True)
        res = build(load_project(self.proj), self.tmp / "dist")
        x = expand(res.pkg_path, self.tmp / "x")
        app = x / "com.example.pkg.demo.pkg" / "Payload" / "Applications" / "Demo.app"
        attrs = subprocess.run(["/usr/bin/xattr", str(app)], capture_output=True, text=True).stdout
        self.assertNotIn("com.apple.quarantine", attrs)

    def test_dmg_source(self):
        dmg = self.tmp / "Demo.dmg"
        subprocess.run(["/usr/bin/hdiutil", "create", "-quiet", "-srcfolder", str(self.app.parent),
                        "-volname", "Demo", "-format", "UDZO", str(dmg)], check=True)
        with tempfile.TemporaryDirectory() as w, open_source(dmg, Path(w)) as src:
            self.assertEqual(src.kind, "app")
            self.assertEqual(src.primary_bundle.version, "1.2.3")


if __name__ == "__main__":
    unittest.main()
