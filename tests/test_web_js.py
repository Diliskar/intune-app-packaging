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


# Just enough of the browser and Alpine for app.js's stores to run in jsc.
SHELL_STUBS = """
const listeners = {}, stores = {}, calls = [], confirms = [];
class EventTarget {
  constructor() { this.l = {}; }
  addEventListener(n, f) { (this.l[n] = this.l[n] || []).push(f); }
  dispatchEvent(e) { (this.l[e.type] || []).forEach((f) => f(e)); }
}
class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
class URLSearchParams {
  constructor() { this.p = []; }
  set(k, v) { this.p.push(`${k}=${encodeURIComponent(v)}`); }
  toString() { return this.p.join("&"); }
}
const document = { addEventListener(n, f) { listeners[n] = f; } };
const Alpine = { store(name, value) { if (value !== undefined) stores[name] = value; return stores[name]; } };
var setTimeout = () => 0;      // toasts dismiss themselves after seconds; jsc would wait for that
let confirmAnswer = true;
const confirm = (message) => { confirms.push(message); return confirmAnswer; };
let server = null;
const api = {
  async get(url) { calls.push(["GET", url]); return JSON.parse(JSON.stringify(server)); },
  async put(url, body) {
    calls.push(["PUT", url, body]);
    if ("projects_dir" in body) {
      server.projects_dir.stored = body.projects_dir || null;
      if (server.projects_dir.source !== "flag") server.projects_dir.path = body.projects_dir || server.projects_dir.default;
    }
    return JSON.parse(JSON.stringify(server));
  },
};
"""


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class SettingsStoreTest(unittest.TestCase):
    """The projects folder in the Settings dialog (the store in app.js, without a browser)."""

    def run_js(self, body: str) -> dict:
        settings = {"signing": {"identity": None, "sign_by_default": False}, "identities": [],
                    "identifier_prefix": None, "identifier_prefix_suggested": "com.example.pkg",
                    "projects_dir": {"path": "/Users/a/projects", "exists": True, "source": "default",
                                     "stored": None, "default": "/Users/a/projects"},
                    "intune": {"tenant_id": None, "client_id": None, "sign_in": "browser", "env": {},
                               "app_only": False, "error": None}}
        out = jsc(SHELL_STUBS + (STATIC / "app.js").read_text() + f"""
server = {json.dumps(settings)};
listeners["alpine:init"]();
stores.auth.refresh = async () => {{}};
const settings = stores.settings, changed = [];
bus.addEventListener("projects-dir-changed", (ev) => changed.push(ev.detail));
const puts = () => calls.filter((c) => c[0] === "PUT").map((c) => c[2]);
(async () => {{
{body}
}})().then((r) => print(JSON.stringify(r)), (e) => print(JSON.stringify({{ error: String(e) }})));
""")
        return json.loads(out)

    def test_switching_the_folder_tells_the_page(self):
        r = self.run_js("""
  await settings.open();
  const empty = settings.form.projects_dir;
  settings.form.projects_dir = " /Users/a/OneDrive - Contoso/Packaging ";
  await settings.save();
  const first = { sent: puts()[0].projects_dir, changed: [...changed], visible: settings.visible };
  await settings.open();                       // saving again without a change: no reload
  const shown = settings.form.projects_dir;
  await settings.save();
  return { empty, first, shown, changed, toasts: stores.toast.items.map((t) => t.kind) };
""")
        self.assertEqual(r["empty"], "")
        self.assertEqual(r["first"], {"sent": "/Users/a/OneDrive - Contoso/Packaging",
                                      "changed": ["/Users/a/OneDrive - Contoso/Packaging"], "visible": False})
        self.assertEqual(r["shown"], "/Users/a/OneDrive - Contoso/Packaging")
        self.assertEqual(len(r["changed"]), 1)
        self.assertEqual(r["toasts"], ["ok", "ok"])

    def test_unsaved_changes_are_asked_about_first(self):
        r = self.run_js("""
  settings.unsavedGuards.push(() => true);
  await settings.open();
  await settings.save();                       // folder untouched: no question
  const quiet = confirms.length;
  await settings.open();
  settings.form.projects_dir = "/Users/a/other";
  confirmAnswer = false;
  await settings.save();
  const refused = { puts: puts().length, visible: settings.visible, saving: settings.saving };
  confirmAnswer = true;
  await settings.save();
  return { quiet, refused, confirms: confirms.length, puts: puts().length, changed };
""")
        self.assertEqual(r["quiet"], 0)
        self.assertEqual(r["refused"], {"puts": 1, "visible": True, "saving": False})
        self.assertEqual((r["confirms"], r["puts"], r["changed"]), (2, 2, ["/Users/a/other"]))

    def test_folder_from_flag_is_left_alone(self):
        r = self.run_js("""
  server.projects_dir = { ...server.projects_dir, source: "flag", path: "/Volumes/x", stored: "/Users/a/stored" };
  await settings.open();
  const locked = settings.projectsLocked;
  await settings.save();
  return { locked, sent: "projects_dir" in puts()[0], changed };
""")
        self.assertEqual(r, {"locked": True, "sent": False, "changed": []})

    def test_folder_picker_only_returns_folders(self):
        r = self.run_js("""
  const picker = stores.picker;
  server = { path: "/Users/a", parent: null, entries: [] };
  const chosen = picker.open({ title: "t", accept: "folder", start: "/Users/a/gone" });
  const file = { type: "file", name: "a.txt", path: "/Users/a/a.txt" }, app = { type: "installer", name: "A.app", path: "/Users/a/A.app" };
  const selectable = [picker.selectable(file), picker.selectable(app)];
  picker.click(file);
  const open = picker.visible;
  await picker.load("/Users/a/sub");
  picker.choose(picker.path);
  return { selectable, open, chosen: await chosen, error: picker.error,
           browsed: calls.filter((c) => c[0] === "GET").map((c) => c[1]) };
""")
        self.assertEqual(r, {"selectable": [False, False], "open": True, "chosen": "/Users/a", "error": None,
                             "browsed": ["/api/fs/browse?path=%2FUsers%2Fa%2Fgone", "/api/fs/browse?path=%2FUsers%2Fa%2Fsub"]})


if __name__ == "__main__":
    unittest.main()
