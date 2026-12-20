"""recipe.yaml writing: comments kept, format rules enforced, validation before replace."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.project import load_project  # noqa: E402
from macpackager.recipe_io import (read_recipe, render_recipe, save_recipe, set_app_id,  # noqa: E402
                                   set_value)
from macpackager.util import PackagingError  # noqa: E402

RECIPE = """\
# macpackager project - edit and run: macpackager build demo
name: Demo
source: src/x.pkg
identifier: com.example.pkg.demo     # package id of the generated pkg
# version: 1.0          # defaults to the app version found in the source

# Extra files to add to the package (like dragging files into Composer).
files:
  - src: pref.plist
    dest: /Library/Preferences/pref.plist
    mode: "0644"

# Scripts run by macOS Installer as part of the pkg.
scripts: {}

intune:
  displayName: Demo
  publisher: Example
  description: first
  minimumOS: "13.0"
  ignoreVersionDetection: false
  # appId: <existing Intune app id>     # set to update this app instead of creating one
  # icon: files/icon.png                # defaults to the app icon
  assignments:
  #  - intent: required          # required | available | uninstall
  #    group: "Mac - Pilot"      # group name or object id, or allDevices / allUsers
"""


class RecipeIOTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)
        (self.d / "src").mkdir()
        (self.d / "src" / "x.pkg").write_bytes(b"pkg")
        (self.d / "pref.plist").write_text("<plist/>")
        (self.d / "other.plist").write_text("<plist/>")
        self.recipe = self.d / "recipe.yaml"
        self.recipe.write_text(RECIPE)

    def tearDown(self):
        self._tmp.cleanup()

    def test_unchanged_round_trip_is_byte_identical(self):
        save_recipe(self.d, read_recipe(self.d))
        self.assertEqual(self.recipe.read_text(), RECIPE)

    def test_set_app_id_keeps_comments_and_validates(self):
        project = set_app_id(self.recipe, "3f0f2c6f-2d77-4d07-9f2a-09128b965c22")
        self.assertEqual(project.intune.app_id, "3f0f2c6f-2d77-4d07-9f2a-09128b965c22")
        text = self.recipe.read_text()
        self.assertIn("# Extra files to add to the package", text)
        self.assertIn("identifier: com.example.pkg.demo     # package id", text)
        self.assertIn("  appId: 3f0f2c6f-2d77-4d07-9f2a-09128b965c22\n", text)
        self.assertLess(text.index("ignoreVersionDetection"), text.index("appId: 3f0f"))
        self.assertLess(text.index("appId: 3f0f"), text.index("assignments:"))
        self.assertEqual(load_project(self.d).intune.app_id, "3f0f2c6f-2d77-4d07-9f2a-09128b965c22")

    def test_format_rules(self):
        data = read_recipe(self.d)
        data["files"].append({"src": "other.plist", "dest": "/Library/Other.plist", "mode": "0600"})
        data["intune"]["minimumOS"] = "14.0"
        data["intune"]["assignments"] = [{"intent": "required", "group": "12345"}]
        save_recipe(self.d, data)
        text = self.recipe.read_text()
        self.assertIn('    mode: "0600"', text)
        self.assertIn('minimumOS: "14.0"', text)
        self.assertIn('group: "12345"', text)          # numeric-looking names stay strings
        self.assertEqual(load_project(self.d).files[1].mode, 0o600)

        data = read_recipe(self.d)
        data["files"] = []
        data["intune"]["assignments"] = []
        save_recipe(self.d, data)
        text = self.recipe.read_text()
        self.assertNotIn("[]", text)
        self.assertIn("files:\n", text)
        self.assertEqual(load_project(self.d).files, [])

    def test_strings_stay_strings_for_the_reader(self):
        # Written by ruamel (YAML 1.2), read by PyYAML (YAML 1.1): "yes" is text in one and
        # true in the other. Found by the import round trip; it applied to the editor as well.
        tricky = {"owner": "yes", "developer": "No", "notes": "12:30", "informationUrl": "on",
                  "privacyUrl": "010", "displayName": "1_000", "publisher": "~", "description": "null"}
        data = read_recipe(self.d)
        data["intune"].update(tricky)
        data["name"] = "off"
        save_recipe(self.d, data)
        project = load_project(self.d)
        s = project.intune
        self.assertEqual({"owner": s.owner, "developer": s.developer, "notes": s.notes, "informationUrl": s.information_url,
                          "privacyUrl": s.privacy_url, "displayName": s.display_name, "publisher": s.publisher,
                          "description": s.description}, tricky)
        self.assertEqual(project.name, "off")
        self.assertIn('owner: "yes"', self.recipe.read_text())
        self.assertIn("ignoreVersionDetection: false", self.recipe.read_text())      # real booleans stay plain
        self.assertEqual(read_recipe(self.d)["intune"]["owner"], "yes")

    def test_removed_keys_and_new_sections(self):
        data = read_recipe(self.d)
        data["intune"]["description"] = None
        data["signing"] = {"enabled": False}
        data["scripts"] = {"postinstall": "post.sh"}
        (self.d / "post.sh").write_text("#!/bin/sh\n")
        save_recipe(self.d, data)
        text = self.recipe.read_text()
        self.assertNotIn("description:", text)
        self.assertLess(text.index("scripts:"), text.index("signing:"))
        self.assertLess(text.index("signing:"), text.index("intune:"))
        project = load_project(self.d)
        self.assertIs(project.signing_enabled, False)
        self.assertEqual(project.postinstall, (self.d / "post.sh").resolve())

    def test_invalid_recipe_is_rejected_and_file_untouched(self):
        data = read_recipe(self.d)
        data["files"][0]["src"] = "missing.plist"
        with self.assertRaises(PackagingError):
            save_recipe(self.d, data)
        self.assertEqual(self.recipe.read_text(), RECIPE)
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.startswith(".recipe-")], [])

    def test_render_does_not_write(self):
        data = read_recipe(self.d)
        data["name"] = "Renamed"
        self.assertIn("name: Renamed", render_recipe(self.d, data))
        self.assertEqual(self.recipe.read_text(), RECIPE)

    def test_new_recipe(self):
        new = self.d / "new"
        new.mkdir()
        (new / "a.pkg").write_bytes(b"x")
        save_recipe(new, {"name": "New", "identifier": "com.x.new", "source": "a.pkg",
                          "intune": {"publisher": "X", "minimumOS": 13}})
        text = (new / "recipe.yaml").read_text()
        self.assertTrue(text.startswith("name: New\nsource: a.pkg\nidentifier: com.x.new\n"))
        self.assertIn('minimumOS: "13"', text)

    def test_set_value_remove(self):
        set_app_id(self.recipe, "3f0f2c6f-2d77-4d07-9f2a-09128b965c22")
        set_value(self.recipe, ["intune", "appId"], None)
        self.assertIsNone(load_project(self.d).intune.app_id)


if __name__ == "__main__":
    unittest.main()
