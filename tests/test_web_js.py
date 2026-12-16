"""Frontend checks without a browser, using macOS's JavaScriptCore (`jsc`).

- macos-recipe.js: opening + saving an unchanged recipe must not change recipe.yaml
  (the draft -> recipe conversion runs in jsc, the YAML rendering in recipe_io).
- index.html: every Alpine expression (x-*, @event, :attr) must be valid JavaScript.
- all static .js files must parse.
"""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.recipe_io import read_recipe, render_recipe  # noqa: E402

JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
STATIC = Path(__file__).resolve().parents[1] / "macpackager" / "web" / "static"
RECIPE_JS = STATIC / "platform" / "macos-recipe.js"

RECIPES = {
    "commented": """\
# header comment
name: Rectangle
source: /Users/x/Downloads/Rectangle2.0.6.dmg
identifier: com.example.pkg.rectangle     # package id
# version: 2.0.6

files:
  - src: files/com.knollsoft.Rectangle.plist
    dest: /Library/Preferences/com.knollsoft.Rectangle.plist
    mode: "0644"

scripts: {}

intune:
  displayName: Rectangle
  publisher: Knollsoft
  description: Window manager
  minimumOS: "13.0"
  ignoreVersionDetection: false
  appId: 3f0f2c6f-2d77-4d07-9f2a-09128b965c22     # set to update this app
  icon: files/logo.jpg
  preInstallScript: scripts/intune-pre.sh
  postInstallScript: scripts/intune-post.sh
  assignments:
    - intent: required          # required | available | uninstall
      group: "4e8fe112-6d0c-43b4-86fe-fdb8030a37f4"
""",
    "nulls": """\
name: Google Chrome
source: /Users/x/Downloads/GoogleChrome.pkg
identifier: com.example.pkg.googlechrome

files:

scripts:


intune:
  displayName: Google Chrome
  publisher: Google LLC
  description: Browser
  minimumOS: "13.0"
  ignoreVersionDetection: false
  # appId: <id>
  assignments:
  #  - intent: required
""",
    "minimal": """\
name: Demo
source: a.pkg
identifier: com.x.demo
intune:
  publisher: X
""",
    "extras": """\
name: Demo
source: a.pkg
identifier: com.x.demo
version: 1.2
app_install_dir: /Applications/Utilities
signing:
  enabled: false
  identity: "Developer ID Installer: X (T)"
custom_key: kept
intune:
  displayName: Demo
  publisher: X
  description: d
  notes: some notes
  assignments:
    - intent: available
      group: allUsers
      exclude: false
    - intent: required
      target: Mac Pilot
""",
}


def jsc(script: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(script)
        path = fh.name
    try:
        proc = subprocess.run([str(JSC), path], capture_output=True, text=True, timeout=30)
    finally:
        Path(path).unlink()
    if proc.returncode != 0 or "Exception" in proc.stderr:
        raise AssertionError(proc.stdout + proc.stderr)
    return proc.stdout


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class RecipeRoundTripTest(unittest.TestCase):
    def run_js(self, recipe: dict, mutate: str = "") -> dict:
        out = jsc(RECIPE_JS.read_text() + f"""
const original = {json.dumps(recipe)};
const draft = macosDraftFromRecipe(original);
{mutate}
print(JSON.stringify(macosRecipeFromDraft(draft, original)));
""")
        return json.loads(out)

    def project(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "recipe.yaml").write_text(text)
        return d

    def test_unchanged_recipes_render_identically(self):
        for name, text in RECIPES.items():
            with self.subTest(recipe=name):
                d = self.project(text)
                out = self.run_js(read_recipe(d))
                self.assertEqual(render_recipe(d, out), text)

    def test_edits(self):
        d = self.project(RECIPES["commented"])
        out = self.run_js(read_recipe(d), """
draft.intune.description = "  New description ";
draft.files.push({src: "files/b.plist", dest: "/Library/b.plist", mode: ""});
draft.intune.assignments.push({intent: "available", group: "allDevices", exclude: false, _hadExclude: false});
draft.intune.icon = "";
draft.signing.enabled = "true";
draft.scripts.postinstall = "scripts/postinstall.sh";
""")
        text = render_recipe(d, out)
        self.assertIn("description: New description\n", text)
        self.assertIn("  - src: files/b.plist\n    dest: /Library/b.plist\n", text)
        self.assertNotIn("icon:", text)
        self.assertIn("signing:\n  enabled: true\n", text)
        self.assertIn("scripts:\n  postinstall: scripts/postinstall.sh\n", text)
        self.assertIn("    - intent: available\n      group: \"allDevices\"\n", text)
        self.assertIn("# header comment", text)
        self.assertIn("appId: 3f0f2c6f-2d77-4d07-9f2a-09128b965c22     # set to update this app", text)

    def test_clearing_optional_values(self):
        d = self.project(RECIPES["extras"])
        out = self.run_js(read_recipe(d), """
draft.version = ""; draft.app_install_dir = ""; draft.signing.enabled = ""; draft.signing.identity = "";
draft.intune.notes = ""; draft.intune.assignments = [];
""")
        text = render_recipe(d, out)
        for gone in ("version:", "app_install_dir:", "signing:", "notes:", "intent:"):
            self.assertNotIn(gone, text)
        self.assertIn("custom_key: kept", text)
        self.assertIn("  assignments:\n", text)


class _Attrs(HTMLParser):
    SKIP = {"x-cloak", "x-ref", "x-transition", "x-transition.opacity"}

    def __init__(self):
        super().__init__()
        self.exprs = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if value is None or key in self.SKIP or not key.startswith(("x-", "@", ":")):
                continue
            if key == "x-for":
                value = re.match(r"\s*\(?[^)]*?\)?\s+in\s+(.*)$", value, re.S).group(1)
            self.exprs.append((self.getpos()[0], key, value))


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class SyntaxTest(unittest.TestCase):
    def test_static_js_parses(self):
        files = sorted(p for p in STATIC.rglob("*.js") if "vendor" not in p.parts)
        self.assertTrue(files)
        jsc("".join(f"checkSyntax({json.dumps(str(p))});\n" for p in files))

    def test_no_alpine_raw_in_platform_modules(self):
        # Alpine.raw() bypasses change tracking: computed state like `dirty` (which enables
        # "Review & save") then never updates. That bug shipped once in M3.
        for path in (STATIC / "platform").glob("*.js"):
            self.assertNotIn("Alpine.raw(", path.read_text(), path.name)

    def test_boolean_attribute_bindings_are_booleans(self):
        # Alpine only removes a boolean attribute (disabled, open, ...) for false/null/undefined:
        # `x || list.length` yields 0 and `a || b` yields "" -> the attribute stays set.
        # That kept "Review & save" disabled once. Require explicit booleans.
        parser = _Attrs()
        parser.feed((STATIC / "index.html").read_text())
        boolean_attrs = {":disabled", ":checked", ":open", ":required", ":readonly", ":selected", ":hidden"}
        for line, key, expr in parser.exprs:
            if key not in boolean_attrs:
                continue
            with self.subTest(line=line, expr=expr):
                self.assertNotRegex(expr, r"\.length\s*(\|\||&&|\)|$)", "compare .length explicitly (> 0)")
                wrapped = expr.startswith("!!(") and expr.endswith(")")
                if not wrapped and ("||" in expr or "&&" in expr):
                    # every operand must be visibly boolean: !x, !!x, comparisons, or known boolean names
                    for operand in re.split(r"\|\||&&", expr):
                        operand = operand.strip()
                        self.assertRegex(operand, r"^(!|\(|.*(===|!==|>|<|>=|<=)|busy$|saving$|\$store\.\w+\.\w+$)",
                                         f"operand {operand!r} may not be a boolean; wrap it in !!(...)")

    def test_alpine_expressions_parse(self):
        parser = _Attrs()
        parser.feed((STATIC / "index.html").read_text())
        self.assertGreater(len(parser.exprs), 100)
        # Alpine evaluates an attribute as an expression, falling back to statements.
        checks = "".join(
            f"try {{ new Function('return (' + {json.dumps(e)} + ')'); }} catch (a) {{ try {{ new Function({json.dumps(e)}); }}"
            f" catch (b) {{ bad.push({json.dumps(f'line {line} {key}: ')} + b.message); }} }}\n"
            for line, key, e in parser.exprs)
        out = jsc("const bad = [];\n" + checks + "print(JSON.stringify(bad));")
        self.assertEqual(json.loads(out), [])


if __name__ == "__main__":
    unittest.main()
