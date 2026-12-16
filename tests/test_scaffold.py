"""New projects from an installer: suggestions, YAML-safe templating, CLI init."""
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, config  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.scaffold import (create_project, inspect_installer, slugify, suggested_prefix,  # noqa: E402
                                  yaml_scalar)
from macpackager.util import PackagingError  # noqa: E402


def make_app(parent: Path, name="Demo", bundle_id="com.example.demo", version="1.2.3") -> Path:
    app = parent / f"{name}.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / name).write_text("#!/bin/sh\n")
    with (app / "Contents" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version,
                       "CFBundleExecutable": name, "CFBundlePackageType": "APPL"}, fh)
    return app


class ScaffoldTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_inspect_app_suggests_values(self):
        app = make_app(self.tmp, "Super App", "com.acme.superapp", "4.5")
        info = inspect_installer(app, "com.contoso.pkg", icon_out=self.tmp / "icon.png")
        self.assertEqual((info["kind"], info["source_type"], info["inner"]), ("app", "app", "Super App.app"))
        self.assertEqual(info["apps"], [{"bundle_id": "com.acme.superapp", "version": "4.5",
                                         "install_path": "/Applications/Super App.app"}])
        s = info["suggested"]
        self.assertEqual((s["name"], s["folder"], s["identifier"], s["publisher"], s["version"]),
                         ("Super App", "superapp", "com.contoso.pkg.superapp", "Acme", "4.5"))
        self.assertIsNone(info["icon"])  # no .icns in the fake app

    def test_yaml_scalar(self):
        for plain in ("Rectangle", "Google Chrome", "/Users/x/Downloads/App 2.dmg", "com.x.pkg.app"):
            self.assertEqual(yaml_scalar(plain), plain)
        for tricky in ("yes", "1.0", "Foo: Bar", "a #b", "\"quoted\"", "-dash", "", "Ünïcode & Co", "null"):
            self.assertTrue(yaml_scalar(tricky).startswith('"'), tricky)

    def test_create_project_with_tricky_values(self):
        d = self.tmp / "p"
        (self.tmp / "My App: Pro.dmg").write_bytes(b"x")
        project = create_project(d, name="My App: Pro", source=str(self.tmp / "My App: Pro.dmg"),
                                 identifier="com.x.pkg.myapppro", version="2.0", publisher="Yes",
                                 display_name="My App #1", description="Line: one")
        self.assertEqual((project.name, project.intune.publisher, project.intune.display_name,
                          project.intune.description), ("My App: Pro", "Yes", "My App #1", "Line: one"))
        self.assertTrue((d / "files").is_dir() and (d / "scripts").is_dir())
        text = (d / "recipe.yaml").read_text()
        self.assertIn("# Extra files to add to the package", text)
        self.assertIn("files:\n#  - src:", text)
        with self.assertRaises(PackagingError):
            create_project(d, name="x", source="a.pkg", identifier="com.x.y")          # exists
        with self.assertRaises(PackagingError):
            create_project(self.tmp / "q", name="x", source="a.pkg", identifier="no spaces allowed")

    def test_suggested_prefix_and_slug(self):
        self.assertEqual(suggested_prefix(["com.z4f4c.pkg.rectangle", "com.z4f4c.pkg.googlechrome", "com.a.b.c"]),
                         "com.z4f4c.pkg")
        self.assertIsNone(suggested_prefix(["x", ""]))
        self.assertEqual(slugify("Google Chrome 2!"), "googlechrome2")

    def test_cli_init_uses_configured_prefix(self):
        app = make_app(self.tmp, "Demo")
        cfg_path = self.tmp / "config.yaml"
        config.save_config(config.Config(identifier_prefix="com.contoso.pkg"), cfg_path)
        loaded = config.load_config(cfg_path)
        self.assertEqual(loaded.identifier_prefix, "com.contoso.pkg")
        with mock.patch.object(cli, "load_config", return_value=loaded), mock.patch("sys.stdout"):
            cli.cmd_init(SimpleNamespace(source=str(app), project_dir=str(self.tmp / "demo"), prefix=None))
            cli.cmd_init(SimpleNamespace(source=str(app), project_dir=str(self.tmp / "demo2"), prefix="org.x"))
        self.assertEqual(load_project(self.tmp / "demo").identifier, "com.contoso.pkg.demo")
        self.assertEqual(load_project(self.tmp / "demo2").identifier, "org.x.demo")


if __name__ == "__main__":
    unittest.main()
