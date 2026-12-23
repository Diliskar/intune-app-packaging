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

    def test_update_feed(self):
        feed = "https://example.com/appcast.xml"
        d = self.project(RECIPES["commented"])
        named = render_recipe(d, self.run_js(read_recipe(d), f'draft.updates_sparkle = "  {feed} ";'))
        self.assertIn(f"\nupdates:\n  sparkle: {feed}\nidentifier:", named)
        (d / "recipe.yaml").write_text(named)
        self.assertEqual(render_recipe(d, self.run_js(read_recipe(d))), named)                       # opened and saved: unchanged
        cleared = render_recipe(d, self.run_js(read_recipe(d), 'draft.updates_sparkle = "";'))
        self.assertEqual(cleared, RECIPES["commented"])
        bare = RECIPES["commented"].replace("identifier:", "updates:\nidentifier:", 1)             # named, nothing in it
        (d / "recipe.yaml").write_text(bare)
        self.assertEqual(render_recipe(d, self.run_js(read_recipe(d))), bare)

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

    def test_index_html_tags_are_balanced(self):
        # A template or div closed in the wrong place still "works" in a browser, in surprising ways.
        void = {"meta", "link", "input", "br", "img", "option", "hr"}
        problems, stack = [], []

        class Balance(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag not in void:
                    stack.append((tag, self.getpos()[0]))

            def handle_endtag(self, tag):
                if tag in void:
                    return
                if not stack or stack[-1][0] != tag:
                    problems.append(f"line {self.getpos()[0]}: </{tag}> closes {stack[-1] if stack else 'nothing'}")
                else:
                    stack.pop()

        Balance().feed((STATIC / "index.html").read_text())
        self.assertEqual((problems, stack), ([], []))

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
const intervals = [];
var setInterval = (f) => intervals.push(f);
var clearInterval = (id) => { intervals[id - 1] = null; };
let confirmAnswer = true;
const confirm = (message) => { confirms.push(message); return confirmAnswer; };
let server = null;
const api = {
  hooks: {},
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


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class MacosViewTest(unittest.TestCase):
    """The macOS view's logic (platform/macos.js) with the real stores, without a browser."""

    DETAIL = {"name": "demo", "app_id": None, "recipe": {"name": "Demo", "source": "a.pkg", "identifier": "com.x.demo",
              "intune": {"displayName": "Demo", "assignments": [
                  {"intent": "available", "group": "10000000-0000-0000-0000-000000000000"},
                  {"intent": "required", "group": "allDevices"}]}}}

    def run_js(self, body: str) -> dict:
        out = jsc(SHELL_STUBS + "var clearTimeout = () => {};\n"
                  + "".join((STATIC / f).read_text() for f in ("app.js", "platform/macos-recipe.js", "platform/macos.js"))
                  + f"""
server = {json.dumps(self.DETAIL)};
listeners["alpine:init"]();
const posts = [], followed = [];
let checkResult = [];
api.post = async (url, body) => {{
  posts.push([url, body]);
  if (url === "/api/groups/check") {{
    if (checkResult instanceof Error) throw checkResult;
    return typeof checkResult === "function" ? checkResult(body) : checkResult;
  }}
  return {{ id: "job1", kind: "publish", project: "demo", status: "queued" }};
}};
stores.console.follow = (job) => followed.push(job.id);
stores.auth.signedIn = true;
// GET .../plan: what the Publish preview shows
const plan = (over) => ({{ action: "metadata", reason: "the package is unchanged since the last upload", app_id: "a1",
  display_name: "Demo", installer: "a.pkg", installer_missing: false, version_in_intune: "1.0", version_new: null,
  compared: true, compare_note: "", live: null, metadata: [], assignment_mode: "replace", assignments: [],
  errors: [], warnings: [], signed_in: true, uploads: false, portal_url: "https://intune/a1", ...over }});
let planAnswer = plan({{}});
const planCalls = [], otherGet = api.get;
api.get = async (url) => {{
  if (!url.includes("/plan?")) return otherGet(url);
  planCalls.push(url);
  if (planAnswer instanceof Error) throw planAnswer;
  return JSON.parse(JSON.stringify(planAnswer));
}};
const view = macosView();
view.selected = "demo";
view.detail = JSON.parse(JSON.stringify(server));
// After a new project, a save or an update the server is asked to look for new versions again:
// recorded here, so the requests of the test itself stay the ones it made (TrackerViewTest runs the real one).
const rechecks = [], realRecheck = view.recheckUpdates;
view.recheckUpdates = () => {{ rechecks.push(view.selected); }};
const result = (over) => ({{ level: "ok", message: "", group_id: null, display_name: null, kind: null, summary: "", ...over }});
const checks = () => posts.filter((p) => p[0] === "/api/groups/check");
const published = () => posts.filter((p) => p[0].endsWith("/publish")).length;
const toasts = () => stores.toast.items.map((t) => [t.kind, t.message]);
const settle = async () => {{ for (let i = 0; i < 50; i++) await null; }};
(async () => {{
{body}
}})().then((r) => print(JSON.stringify(r)), (e) => print(JSON.stringify({{ threw: String(e) + (e.stack || "") }})));
""")
        r = json.loads(out)
        self.assertNotIn("threw", r if isinstance(r, dict) else {}, r)
        return r

    def test_publish_opens_a_preview_and_starts_from_there(self):
        r = self.run_js("""
  planAnswer = plan({ action: "upload", uploads: true, reason: "Force upload is on", version_new: "1.1",
                      warnings: ["'Mac - Devices' holds devices only."],
                      assignments: [{ change: "add", intent: "available", target: "10000000-0000-0000-0000-000000000000", name: "Mac - Devices", exclude: false },
                                    { change: "remove", intent: "required", target: "allUsers", name: "All users", exclude: false }] });
  view.forceUpload = true;
  view.sign = "off";
  await view.publish();
  const shown = { headline: view.planHeadline, button: view.planButton, head: view.planAssignHead, warnings: view.planView.warnings,
                  changes: view.planView.assignments.map((a) => [view.planChange(a.change).label, view.planTarget(a)]),
                  busy: view.preflighting, started: published() };
  view.planView = null;                         // Cancel
  const cancelled = published();
  await view.publish();
  view.forceUpload = false;                     // what was previewed is what is published
  await view.confirmPublish();
  return { shown, cancelled, planCalls, published: posts.filter((p) => p[0].endsWith("/publish")), followed, open: view.planView };
""")
        self.assertEqual(r["shown"], {
            "headline": "A new package is built and uploaded to “Demo” in Intune.", "button": "Upload and publish",
            "head": "Publish replaces the app's assignments with the recipe's list:",
            "warnings": ["'Mac - Devices' holds devices only."],
            "changes": [["new", "Mac - Devices"], ["removed", "All users"]], "busy": False, "started": 0})
        self.assertEqual(r["cancelled"], 0)
        self.assertEqual(r["planCalls"], ["/api/macos/projects/demo/plan?force_upload=true&sign=false"] * 2)
        self.assertEqual(r["published"], [["/api/macos/projects/demo/publish", {"sign": False, "force_upload": True}]])
        self.assertEqual((r["followed"], r["open"]), (["job1"], None))

    def test_publish_is_refused_while_the_preview_has_errors(self):
        r = self.run_js("""
  planAnswer = plan({ errors: ["no group is named 'Nobody' in Entra ID"] });
  await view.publish();
  await view.confirmPublish();
  const refused = { published: published(), open: !!view.planView, calls: [...planCalls] };
  planAnswer = new Error("recipe has no 'intune' section");
  view.planView = null;
  await view.publish();
  return { refused, open: view.planView, toasts: toasts(), busy: view.preflighting };
""")
        self.assertEqual(r["refused"], {"published": 0, "open": True, "calls": ["/api/macos/projects/demo/plan?force_upload=false"]})
        self.assertEqual((r["open"], r["busy"]), (None, False))
        self.assertEqual(r["toasts"], [["err", "Publish can't be prepared: recipe has no 'intune' section"]])

    def test_preview_without_a_sign_in(self):
        r = self.run_js("""
  let signIns = 0, expired = 0;
  stores.auth.signIn = () => { signIns++; };
  stores.auth.expired = () => { expired++; };
  view.loadLive = () => {};
  planAnswer = plan({ signed_in: false, compared: false, compare_note: "not signed in", assignment_mode: "unknown",
                      assignments: [{ change: null, intent: "required", target: "allDevices", name: "All devices", exclude: false }] });
  stores.auth.signedIn = false;
  await view.publish();
  const first = { head: view.planAssignHead, change: view.planChange(null), expired, loud: view.planAssignWarns };
  view.planView.assignments = [];               // nothing in the recipe, and Intune not read: said loudly
  const blind = [view.planAssignHead, view.planAssignWarns];
  view.planSignIn();                            // "Sign in to compare": the preview comes back by itself
  const waiting = { open: view.planView, signIns, calls: planCalls.length };
  planAnswer = plan({ assignment_mode: "clear", assignments: [{ change: "remove", intent: "required", target: "allUsers", name: "All users", exclude: false }] });
  stores.auth.signedIn = true;
  view.onAuthChanged(true);
  await settle();
  const back = { open: !!view.planView, calls: planCalls.length, head: view.planAssignHead, button: view.planButton, loud: view.planAssignWarns };
  view.planView = null;
  view.onAuthChanged(true);                     // any later sign-in: nothing opens
  await settle();
  // the page still shows an account, but the server could not read Intune: the session has ended
  planAnswer = plan({ signed_in: false, compared: false });
  await view.publish();
  await view.confirmPublish();                  // still possible: the job asks for the sign-in itself
  return { first, blind, waiting, back, later: planCalls.length, expired, published: published() };
""")
        self.assertEqual(r["first"], {"head": "Publish replaces whatever assignments the app has in Intune with these:",
                                      "change": None, "expired": 0, "loud": False})
        self.assertEqual(r["blind"], ["The recipe has no assignments, so Publish removes whatever assignments the app has in Intune.", True])
        self.assertEqual(r["waiting"], {"open": None, "signIns": 1, "calls": 1})
        self.assertEqual(r["back"], {"open": True, "calls": 2, "button": "Publish", "loud": True,
                                     "head": "The recipe has no assignments, so Publish removes all that the app has in Intune:"})
        self.assertEqual((r["later"], r["expired"], r["published"]), (3, 1, 1))

    def test_results_belong_to_the_list_they_were_made_for(self):
        r = self.run_js("""
  view.editing = true;
  view.draft = macosDraftFromRecipe(view.detail.recipe);
  view.draft.intune.assignments.unshift({ intent: "required", group: "", exclude: false });   // a row not filled in yet
  checkResult = (body) => body.assignments.map((a) => result({ summary: a.group === "allDevices" ? "" : "3 devices",
                                                               target: a.group, group_id: a.group }));
  await view.runGroupCheck();
  const rows = [0, 1, 2].map((i) => view.checkSummary(i));
  const sent = checks()[0][1].assignments.length;
  // a response that arrives after the list changed is dropped
  let release;
  checkResult = () => new Promise((resolve) => { release = () => resolve([result({ summary: "stale" }), result({})]); });
  const pending = view.runGroupCheck();
  view.draft.intune.assignments[1].intent = "required";
  release();
  const late = await pending;
  // a typed name shows which group it resolved to
  view.draft.intune.assignments[1].group = "Mac - Devices";
  checkResult = [result({ target: "Mac - Devices", group_id: "10000000-0000-0000-0000-000000000000", summary: "3 devices" }), result({})];
  await view.runGroupCheck();
  const typed = view.checkSummary(1);
  // only All devices / All users left: nothing to look up
  view.draft.intune.assignments.splice(1, 1);
  const before = checks().length;
  const none = await view.runGroupCheck();
  return { rows, sent, late, typed, calls: checks().length - before, none, left: [0, 1].map((i) => view.checkFor(i)) };
""")
        self.assertEqual(r["rows"], ["", "3 devices", ""])
        self.assertEqual((r["sent"], r["late"], r["calls"], r["none"]), (2, None, 0, None))
        self.assertEqual(r["typed"], "3 devices · 10000000-0000-0000-0000-000000000000")
        self.assertEqual(r["left"], [None, None])

    def test_summary_names_the_group_behind_a_typed_name(self):
        r = self.run_js("""
  view.detail.recipe.intune.assignments = [{ intent: "required", group: "Mac - Devices" }];
  checkResult = [result({ target: "Mac - Devices", group_id: "10000000-0000-0000-0000-000000000000", summary: "3 devices" })];
  await view.runGroupCheck();
  return view.checkSummary(0);
""")
        self.assertEqual(r, "3 devices · 10000000-0000-0000-0000-000000000000")


# A browser's network for the real api.js: fetch answers from `routes`, or fails while `net.down`;
# EventSource objects are kept in `sources` so a test can interrupt them.
@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class CatalogueViewTest(unittest.TestCase):
    """The search in the sidebar and the catalogue ("All apps")."""

    DETAIL = MacosViewTest.DETAIL
    run_js = MacosViewTest.run_js

    SETUP = """
  view.loadLive = () => {};
  view.projects = [{ name: "zz-chrome", display_name: "Google Chrome", publisher: "Google LLC", identifier: "com.contoso.pkg.chrome" },
                   { name: "demo", display_name: "Demo", publisher: "Example", identifier: "com.x.demo" },
                   { name: "broken", display_name: "broken", status: "error" }];
  const names = (list) => list.map((p) => p.name);
"""

    def test_search(self):
        r = self.run_js(self.SETUP + """
  const find = (text) => { view.search = text; return names(view.sidebarProjects); };
  const out = { empty: find("  "), name: find("CHROME"), words: find("llc goo"), id: find("com.x."), folder: find("brok"), none: find("chrome demo") };
  view.search = "chrome";
  out.separate = names(view.catalogueProjects);
  view.catalogueSearch = "example";
  out.catalogue = names(view.catalogueProjects);
  out.untouched = names(view.projects);
  return out;
""")
        self.assertEqual(r, {"empty": ["zz-chrome", "demo", "broken"], "name": ["zz-chrome"], "words": ["zz-chrome"],
                             "id": ["demo"], "folder": ["broken"], "none": [],
                             "separate": ["broken", "demo", "zz-chrome"], "catalogue": ["demo"],
                             "untouched": ["zz-chrome", "demo", "broken"]})

    def test_open_and_close(self):
        r = self.run_js(self.SETUP + """
  const shown = () => [view.catalogueShown, view.flow];
  const out = [shown()];
  view.toggleCatalogue(); out.push(shown());
  view.newPackage(); out.push(shown());            // the wizard is in front...
  view.cancelWizard(); out.push(shown());          // ...and leads back
  view.newPackage(); view.toggleCatalogue();       // "All apps" during the wizard: ends it
  out.push([...shown(), view.wizard]);
  await view.open("demo"); out.push([...shown(), view.selected]);     // also for the project that was open before
  view.toggleCatalogue(); view.toggleCatalogue(); out.push(shown());
  return out;
""")
        self.assertEqual(r, [[False, False], [True, True], [False, True], [True, True], [True, True, None],
                             [False, False, "demo"], [False, False]])

    def test_unsaved_changes_are_asked_about(self):
        r = self.run_js(self.SETUP + """
  confirmAnswer = false;
  Object.defineProperty(view, "dirty", { value: true });
  view.editing = true;
  view.toggleCatalogue();
  const refused = [view.catalogue, view.editing];
  confirmAnswer = true;
  view.toggleCatalogue();
  return { refused, agreed: [view.catalogue, view.editing] };
""")
        self.assertEqual(r, {"refused": [False, True], "agreed": [True, False]})

    def test_a_new_project_is_not_hidden_by_the_search(self):
        r = self.run_js(self.SETUP + """
  api.get = async () => view.projects;
  view.search = "chrome"; view.catalogue = true;
  await view.showCreated({ name: "zz-chrome" });
  const kept = [view.search, view.catalogue];
  await view.showCreated({ name: "demo" });
  return { kept, cleared: view.search };
""")
        self.assertEqual(r, {"kept": ["chrome", False], "cleared": ""})


class ImportViewTest(unittest.TestCase):
    """Import from Intune in the macOS view: app list, preview, project."""

    DETAIL = MacosViewTest.DETAIL
    run_js = MacosViewTest.run_js

    SETUP = """
  const APPS = [{ id: "a1", displayName: "Rectangle", publisher: "Knollsoft", primaryBundleId: "com.knollsoft.Rectangle", project: "demo" },
                { id: "a2", displayName: "Google Chrome", publisher: "Google LLC", primaryBundleId: "com.google.Chrome", project: null }];
  const PREVIEW = { id: "a2", displayName: "Google Chrome", prefix: "com.contoso.pkg", icon: null, scripts: { pre: true, post: false },
                    assignments: [{ intent: "required", group: "g1", exclude: true, name: "Mac - Kiosk" }, { intent: "available", group: "allUsers", exclude: false, name: null }],
                    warnings: [], suggested: { name: "Google Chrome", folder: "googlechrome", identifier: "com.contoso.pkg.googlechrome" } };
  const gets = [];
  let appsAnswer = () => APPS;
  api.get = async (url) => {
    gets.push(url);
    if (url === "/api/macos/apps") return JSON.parse(JSON.stringify(await appsAnswer()));
    if (url.startsWith("/api/macos/apps/")) return JSON.parse(JSON.stringify(PREVIEW));
    if (url === "/api/macos/projects") return [{ name: "demo" }, { name: "chrome" }];
    return JSON.parse(JSON.stringify(server));
  };
  view.projects = [{ name: "demo" }];
"""

    def test_list_filter_and_preview(self):
        r = self.run_js(self.SETUP + """
  await view.importFromIntune();
  const listed = view.importApps.map((a) => a.id);
  view.importer.filter = " google ";
  const filtered = view.importApps.map((a) => a.id);
  view.importer.filter = "KNOLLSOFT.rect";
  const byBundle = view.importApps.map((a) => a.id);
  await view.importPick(APPS[1]);
  const im = view.importer;
  const first = { step: im.step, form: { ...im.form }, extras: view.importExtras, targets: im.app.assignments.map((a) => view.importTarget(a)),
                  valid: view.importValid, taken: view.importFolderTaken, flow: view.flow };
  im.form.name = "Chrome Beta";
  view.importNameChanged();
  const renamed = { ...im.form };
  im.form.folder = "demo"; im.folderTouched = true;
  const taken = [view.importFolderTaken, view.importValid];
  im.form.name = "Chrome";
  view.importNameChanged();
  const kept = { ...im.form };
  im.form.folder = "chrome"; im.form.identifier = "nodots";
  const badId = view.importValid;
  view.importBack();
  return { listed, filtered, byBundle, first, renamed, taken, kept, badId, back: [view.importer.step, view.importer.form], gets };
""")
        self.assertEqual((r["listed"], r["filtered"], r["byBundle"]), (["a1", "a2"], ["a2"], ["a1"]))
        self.assertEqual(r["first"], {
            "step": "app", "form": {"name": "Google Chrome", "folder": "googlechrome", "identifier": "com.contoso.pkg.googlechrome"},
            "extras": "Intune pre-install script, no icon", "targets": ["not Mac - Kiosk", "All users"],
            "valid": True, "taken": False, "flow": True})
        self.assertEqual(r["renamed"], {"name": "Chrome Beta", "folder": "chromebeta", "identifier": "com.contoso.pkg.chromebeta"})
        self.assertEqual(r["taken"], [True, False])
        self.assertEqual(r["kept"], {"name": "Chrome", "folder": "demo", "identifier": "com.contoso.pkg.chrome"})
        self.assertFalse(r["badId"])
        self.assertEqual(r["back"], ["apps", None])
        self.assertEqual(r["gets"], ["/api/macos/apps", "/api/scope-tags", "/api/macos/apps/a2", "/api/macos/apps"])

    def test_import_shows_the_project(self):
        r = self.run_js(self.SETUP + """
  api.post = async (url, body) => { posts.push([url, body]); return { name: "chrome", app_id: "a2", import_warnings: ["a filter"], recipe: {} }; };
  view.loadLive = () => {};
  await view.importFromIntune();
  await view.importPick(APPS[1]);
  view.importer.form.folder = " chrome ";
  await view.importCreate();
  return { posts, importer: view.importer, selected: view.selected, detail: view.detail.name, flow: view.flow,
           projects: view.projects.map((p) => p.name), toasts: toasts() };
""")
        self.assertEqual(r["posts"], [["/api/macos/import", {"app_id": "a2", "folder": "chrome", "name": "Google Chrome",
                                                             "identifier": "com.contoso.pkg.googlechrome"}]])
        self.assertEqual((r["importer"], r["selected"], r["detail"], r["flow"], r["projects"]),
                         (None, "chrome", "chrome", False, ["demo", "chrome"]))
        self.assertEqual(r["toasts"], [["warn", "Imported chrome. 1 thing could not be taken over: see the note in the project."]])

    def test_a_refused_import_stays_on_the_form(self):
        r = self.run_js(self.SETUP + """
  api.post = async () => { throw new Error("a project folder named 'chrome' already exists"); };
  await view.importFromIntune();
  await view.importPick(APPS[1]);
  await view.importCreate();
  return { step: view.importer.step, creating: view.importer.creating, toasts: toasts(), selected: view.selected };
""")
        self.assertEqual(r, {"step": "app", "creating": False, "selected": "demo",
                             "toasts": [["err", "a project folder named 'chrome' already exists"]]})

    def test_an_app_that_is_a_project_already_opens_it(self):
        r = self.run_js(self.SETUP + """
  view.loadLive = () => {};
  view.selected = "other";
  await view.importFromIntune();
  await view.importPick(APPS[0]);
  return { importer: view.importer, selected: view.selected, gets };
""")
        self.assertEqual((r["importer"], r["selected"]), (None, "demo"))
        self.assertEqual(r["gets"], ["/api/macos/apps", "/api/macos/projects/demo"])

    def test_signed_out_and_answers_that_come_too_late(self):
        r = self.run_js(self.SETUP + """
  stores.auth.signedIn = false;
  await view.importFromIntune();
  const signedOut = { gets: gets.length, loading: view.importer.loading, loaded: view.importer.loaded };
  stores.auth.signedIn = true;
  let answer;
  appsAnswer = () => new Promise((resolve) => { answer = resolve; });
  const loading = view.importLoadApps();
  const during = view.importer.loading;
  view.cancelImport();
  answer(APPS);
  await loading;
  const cancelled = view.importer;
  appsAnswer = () => { const e = new Error("Graph is throttling"); throw e; };
  await view.importFromIntune();
  const failed = { error: view.importer.error, loading: view.importer.loading, loaded: view.importer.loaded };
  view.wizard = { step: "source" };
  appsAnswer = () => APPS;
  await view.importFromIntune();
  return { signedOut, during, cancelled, failed, wizard: view.wizard, apps: view.importer.apps.length };
""")
        self.assertEqual(r["signedOut"], {"gets": 0, "loading": False, "loaded": False})
        self.assertEqual((r["during"], r["cancelled"]), (True, None))
        self.assertEqual(r["failed"], {"error": "Graph is throttling", "loading": False, "loaded": False})
        self.assertEqual((r["wizard"], r["apps"]), (None, 2))


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class UpdateViewTest(unittest.TestCase):
    """Update…: a new installer for the open project (and the installer steps it shares with the wizard)."""

    DETAIL = {**MacosViewTest.DETAIL, "app_id": "a1", "state": {"version": "1.0"},
              "source": {"name": "Demo-1.0.pkg", "exists": True}, "files": [{"dest": "/Library/x"}],
              "scripts": {"preinstall": None, "postinstall": {"rel": "scripts/postinstall.sh"}, "intune_pre": None, "intune_post": None}}
    run_js = MacosViewTest.run_js

    SETUP = """
  const follows = [], closed = [];
  api.followJob = (id, handlers) => { follows.push({ id, handlers }); return { close() { closed.push(id); } }; };
  let picked = "/Users/a/Downloads/Demo-1.1.pkg";
  stores.picker.open = async () => picked;
  const INFO = { incoming_id: "0123456789abcdef", uploaded: false, source: "/Users/a/Downloads/Demo-1.1.pkg", apps: [{ bundle_id: "com.x.demo", version: "1.1" }],
                 suggested: { name: "Demo", folder: "demo", identifier: "com.x.pkg.demo", publisher: "X" } };
  const check = (over) => ({ installer: "Demo-1.1.pkg", kind: "pkg", inner: "Demo-1.1.pkg", new_version: "1.1", new_bundle_id: "com.x.demo",
    current_version: "1.0", current_bundle_id: "com.x.demo", current_from: "intune", current_source: "Demo-1.0.pkg", relation: "newer",
    version_pinned: null, warnings: [], uploaded: false, source: "/Users/a/Downloads/Demo-1.1.pkg", icon_url: null, copy_default: true,
    replaces: false, old_source: { name: "Demo-1.0.pkg", exists: true, rel: "source/Demo-1.0.pkg" }, ...over });
  let checkAnswer = check({}), applyAnswer = null, inspectAnswer = null;
  api.post = async (url, body) => {
    posts.push([url, body]);
    if (url === "/api/macos/inspect") { if (inspectAnswer instanceof Error) throw inspectAnswer; return { id: "insp" + posts.length, kind: "inspect" }; }
    if (url.endsWith("/update?dry_run=true")) { if (checkAnswer instanceof Error) throw checkAnswer; return JSON.parse(JSON.stringify(checkAnswer)); }
    if (url.endsWith("/update")) {
      if (applyAnswer instanceof Error) throw applyAnswer;
      return { ...JSON.parse(JSON.stringify(server)), source: { name: "Demo-1.1.pkg", exists: true }, status: "changed" };
    }
    return { id: "job1", kind: "publish", project: "demo", status: "queued" };
  };
  view.loadLive = () => {};
  view.loadProjects = async () => {};
  const detected = async (result) => { follows[follows.length - 1].handlers.status({ status: "succeeded", result: result || INFO }); await settle(); };
"""

    def test_choose_compare_and_use(self):
        r = self.run_js(self.SETUP + """
  planAnswer = plan({ action: "upload", uploads: true, version_new: "1.1" });
  view.startUpdate();
  const started = { step: view.updater.step, flow: view.flow, project: view.updater.project };
  await view.flowChoose("updater");
  const inspecting = { step: view.updater.step, path: view.updater.path, followed: [...followed] };
  await detected();
  const u = view.updater;
  const compare = { step: u.step, relation: view.updateRelation, label: view.updateCurrentLabel, kept: view.updateKept,
                    copy: u.copy_source, canRemove: view.updateCanRemoveOld };
  u.remove_old = true;
  await view.updateApply();
  return { started, inspecting, compare, posts: posts.map((p) => [p[0], p[1]]), updater: view.updater, flow: view.flow, rechecks,
           source: view.detail.source.name, toasts: toasts(), preview: view.planView && view.planHeadline, published: published() };
""")
        self.assertEqual(r["started"], {"step": "source", "flow": True, "project": "demo"})
        self.assertEqual(r["inspecting"], {"step": "inspect", "path": "/Users/a/Downloads/Demo-1.1.pkg", "followed": ["insp1"]})
        self.assertEqual(r["compare"], {
            "step": "compare", "relation": {"label": "newer", "cls": "ok"}, "label": "In Intune now",
            "kept": "1 added file, 1 script, 2 assignments, the Intune details", "copy": True, "canRemove": True})
        self.assertEqual(r["posts"], [
            ["/api/macos/inspect", {"path": "/Users/a/Downloads/Demo-1.1.pkg"}],
            ["/api/macos/projects/demo/update?dry_run=true", {"incoming_id": "0123456789abcdef"}],
            ["/api/macos/projects/demo/update", {"incoming_id": "0123456789abcdef", "copy_source": True, "remove_old": True,
                                                 "watch_feed": False}]])
        self.assertEqual((r["updater"], r["flow"], r["source"]), (None, False, "Demo-1.1.pkg"))
        self.assertEqual(r["rechecks"], ["demo"])              # another installer: is there still something newer?
        self.assertEqual(r["toasts"], [["ok", "Demo-1.1.pkg is the installer now. Nothing has been changed in Intune yet."]])
        # straight on to the Publish preview; nothing is published without a second click
        self.assertEqual((r["preview"], r["published"]), ("A new package is built and uploaded to “Demo” in Intune.", 0))

    def test_options(self):
        r = self.run_js(self.SETUP + """
  const options = async (over, set) => {
    checkAnswer = check(over);
    view.startUpdate();
    await view.flowChoose("updater");
    await detected();
    Object.assign(view.updater, set || {});
    const seen = { copy: view.updater.copy_source, canRemove: view.updateCanRemoveOld, relation: view.updateRelation.label, label: view.updateCurrentLabel };
    posts.length = 0;
    await view.updateApply();
    view.planView = null;
    return { ...seen, sent: posts[0][1] };
  };
  return {
    upload: await options({ uploaded: true, copy_default: false, installer: "New.pkg" }, { copy_source: true, remove_old: true }),
    sameName: await options({ uploaded: true, installer: "Demo-1.0.pkg", relation: "same" }, { remove_old: true }),
    referenced: await options({ copy_default: false, relation: "older", current_from: "installer" }, { remove_old: true }),
    oldOutside: await options({ relation: "unknown", current_from: null, old_source: { name: "Demo-1.0.pkg", exists: true, rel: null } }, { remove_old: true }),
    oldGone: await options({ old_source: { name: "Demo-1.0.pkg", exists: false, rel: "source/Demo-1.0.pkg" } }, { remove_old: true }),
  };
""")
        body = lambda **kw: {"incoming_id": "0123456789abcdef", "watch_feed": False, **kw}        # noqa: E731
        self.assertEqual(r["upload"], {"copy": True, "canRemove": True, "relation": "newer", "label": "In Intune now",
                                       "sent": body(copy_source=False, remove_old=True)})      # an upload is moved, not copied
        self.assertEqual(r["sameName"], {"copy": True, "canRemove": False, "relation": "same version", "label": "In Intune now",
                                         "sent": body(copy_source=False, remove_old=False)})   # it is replaced, not deleted
        self.assertEqual(r["referenced"], {"copy": False, "canRemove": True, "relation": "older", "label": "In the project now",
                                           "sent": body(copy_source=False, remove_old=True)})
        self.assertEqual(r["oldOutside"], {"copy": True, "canRemove": False, "relation": "version not comparable", "label": "So far",
                                           "sent": body(copy_source=True, remove_old=False)})
        self.assertEqual(r["oldGone"]["canRemove"], False)

    def test_failures_and_cancel(self):
        r = self.run_js(self.SETUP + """
  view.startUpdate();
  await view.flowChoose("updater");
  follows[0].handlers.status({ status: "failed", error: "no .app or .pkg found" });
  const failed = { step: view.updater.step, error: view.updater.error };
  checkAnswer = new Error("the installer has not been inspected yet");
  await view.flowChoose("updater");
  await detected();
  const refused = { step: view.updater.step, error: view.updater.error };
  checkAnswer = check({ warnings: ["this installer (0.9) is older"] });
  await view.flowChoose("updater");
  await detected();
  applyAnswer = new Error("'demo' already has a build job");
  await view.updateApply();
  const busy = { step: view.updater.step, applying: view.updater.applying, toasts: toasts(), warnings: view.updater.check.warnings };
  view.updateBack();
  const back = { step: view.updater.step, check: view.updater.check };
  // cancelled while the inspection runs: its late answer opens nothing
  await view.flowChoose("updater");
  view.cancelUpdate();
  const before = posts.length;
  await detected();
  const cancelled = { updater: view.updater, closed: closed.length, posts: posts.length - before };
  // the stream breaks for good while inspecting
  view.startUpdate();
  await view.flowChoose("updater");
  follows[follows.length - 1].handlers.error(true);
  const lost = { step: view.updater.step, error: view.updater.error };
  // another flow takes over
  view.newPackage();
  const wizard = { updater: view.updater, wizard: view.wizard.step };
  // not while the project has a job, and the picker cancelled
  view.cancelWizard();
  view.detail.active_job = { id: "j" };
  view.startUpdate();
  const whileBusy = view.updater;
  view.detail.active_job = null;
  view.startUpdate();
  picked = null;
  const n = posts.length;
  await view.flowChoose("updater");
  return { failed, refused, busy, back, cancelled, lost, wizard, whileBusy, nothingPicked: [view.updater.step, posts.length - n] };
""")
        self.assertEqual(r["failed"], {"step": "source", "error": "no .app or .pkg found"})
        self.assertEqual(r["refused"], {"step": "source", "error": "the installer has not been inspected yet"})
        self.assertEqual(r["busy"], {"step": "compare", "applying": False, "toasts": [["err", "'demo' already has a build job"]],
                                     "warnings": ["this installer (0.9) is older"]})
        self.assertEqual(r["back"], {"step": "source", "check": None})
        self.assertEqual(r["cancelled"], {"updater": None, "closed": 4, "posts": 0})
        self.assertEqual(r["lost"]["step"], "source")
        self.assertIn("connection to the server was lost", r["lost"]["error"])
        self.assertEqual(r["wizard"], {"updater": None, "wizard": "source"})
        self.assertEqual((r["whileBusy"], r["nothingPicked"]), (None, ["source", 0]))

    def test_the_wizard_uses_the_same_installer_steps(self):
        r = self.run_js(self.SETUP + """
  let uploaded = null;
  api.upload = async (url, file, progress) => { progress(5, 10); uploaded = [url, file.name, view.wizard.upload.loaded]; return { id: "feedfeedfeedfeed" }; };
  view.newPackage();
  await view.wizardChoose();
  const inspecting = view.wizard.step;
  await detected();
  const details = { step: view.wizard.step, form: view.wizard.form.folder, updater: view.updater };
  view.newPackage();
  view.wizardDrop({ dataTransfer: { files: [{ name: "Demo.pkg", size: 10 }] } });
  await settle();
  return { inspecting, details, uploaded, step: view.wizard.step, upload: view.wizard.upload, posts: posts.map((p) => p[1]) };
""")
        self.assertEqual((r["inspecting"], r["details"]), ("inspect", {"step": "details", "form": "demo", "updater": None}))
        self.assertEqual((r["uploaded"], r["step"], r["upload"]), (["/api/macos/incoming", "Demo.pkg", 5], "inspect", None))
        self.assertEqual(r["posts"], [{"path": "/Users/a/Downloads/Demo-1.1.pkg"}, {"incoming_id": "feedfeedfeedfeed"}])


    def test_the_first_installer_of_a_handwritten_recipe(self):
        """No app in Intune, no installer yet, a link in the recipe: the page can fetch it."""
        r = self.run_js(self.SETUP + """
  server.app_id = null; server.state = {}; server.installer = { known: false };
  Object.assign(view.detail, { app_id: null, state: {}, installer: { known: false }, source: { name: "Demo.pkg", exists: false },
                               download: { url: "https://example.com/latest", host: "example.com", last: null } });
  const first = view.installerNeverSeen;
  view.startUpdate(view.detail.download.url);
  await settle();
  const inspecting = { step: view.updater.step, link: view.updater.link };
  checkAnswer = check({ uploaded: true, relation: "unknown", current_from: null, current_version: null,
                        old_source: { name: "Demo.pkg", exists: false, rel: "source/Demo.pkg" } });
  await detected({ ...INFO, uploaded: true });
  const compare = { step: view.updater.step, canRemove: view.updateCanRemoveOld };
  await view.updateApply();
  view.detail.installer = { known: true };
  return { first, inspecting, compare, posts: posts.map((p) => p[0]), sent: posts[0][1], source: view.detail.source,
           updater: view.updater, preview: view.planView, later: view.installerNeverSeen };
""")
        self.assertEqual((r["first"], r["later"]), (True, False))
        self.assertEqual(r["inspecting"], {"step": "inspect", "link": "https://example.com/latest"})
        self.assertEqual(r["compare"], {"step": "compare", "canRemove": False})
        self.assertEqual(r["posts"], ["/api/macos/inspect", "/api/macos/projects/demo/update?dry_run=true",
                                      "/api/macos/projects/demo/update"])
        self.assertEqual(r["sent"], {"url": "https://example.com/latest"})
        self.assertEqual((r["source"]["exists"], r["updater"], r["preview"]), (True, None, None))

    def test_a_download_link(self):
        r = self.run_js(self.SETUP + """
  // Update…: the recipe's link is offered again; a new package starts with an empty field
  server.download = { url: "https://example.com/latest", host: "example.com", last: null };
  view.detail.download = server.download;
  view.startUpdate();
  const offered = view.updater.url;
  view.updater.url = "  https://dl.example.com/files/Demo-1.1.pkg  ";
  await view.flowUrl("updater");
  const inspecting = { step: view.updater.step, link: view.updater.link, host: view.linkHost(view.updater.link), path: view.updater.path };
  checkAnswer = check({ uploaded: true, download: { url: "https://dl.example.com/files/Demo-1.1.pkg" },
                        new_signer: { team_id: "ABCDE12345", name: "Example Corp" } });
  await detected({ ...INFO, uploaded: true });
  const compare = { step: view.updater.step, signer: view.signerText(view.updater.check.new_signer) };
  // a failed download goes back to the field, with the link still in it
  view.updateBack();
  await view.flowUrl("updater");
  follows[follows.length - 1].handlers.status({ status: "failed", error: "the link leads to a web page at dl.example.com" });
  const failed = { step: view.updater.step, error: view.updater.error, url: view.updater.url.trim() };
  // what is no https link never reaches the server
  const before = posts.length;
  const refused = [];
  for (const bad of ["", "   ", "example.com/App.dmg", "http://example.com/App.dmg", "ftp://example.com/App.dmg", "https://example.com"]) {
    Object.assign(view.updater, { url: bad, error: null });
    await view.flowUrl("updater");
    refused.push([view.updater.step, !!view.updater.error]);
  }
  const unsent = posts.length - before;
  view.cancelUpdate();
  view.newPackage();
  const empty = view.wizard.url;
  view.wizard.url = "http://127.0.0.1:8000/Demo.dmg";
  await view.flowUrl("wizard");
  return { offered, inspecting, compare, failed, refused, unsent, empty, wizard: [view.wizard.step, view.wizard.link],
           posts: posts.filter((p) => p[0] === "/api/macos/inspect").map((p) => p[1]),
           unsigned: view.signerText(null), nameless: view.signerText({ team_id: "ABCDE12345", name: null }) };
""")
        link = "https://dl.example.com/files/Demo-1.1.pkg"
        self.assertEqual(r["offered"], "https://example.com/latest")
        self.assertEqual(r["inspecting"], {"step": "inspect", "link": link, "host": "dl.example.com", "path": None})
        self.assertEqual(r["compare"], {"step": "compare", "signer": "Example Corp (ABCDE12345)"})
        self.assertEqual(r["failed"], {"step": "source", "error": "the link leads to a web page at dl.example.com", "url": link})
        self.assertEqual(r["refused"], [["source", False], ["source", False]] + [["source", True]] * 4)
        self.assertEqual((r["unsent"], r["empty"]), (0, ""))
        self.assertEqual(r["wizard"], ["inspect", "http://127.0.0.1:8000/Demo.dmg"])
        self.assertEqual(r["posts"], [{"url": link}, {"url": link}, {"url": "http://127.0.0.1:8000/Demo.dmg"}])
        self.assertEqual((r["unsigned"], r["nameless"]), ("Not signed", "Team (ABCDE12345)"))


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class TrackerViewTest(unittest.TestCase):
    """New versions: what an update check found, on the page (the list flag, the note with "Get …",
    the Source card, and the feed option in the wizard and in Update…)."""

    FEED = "https://example.com/appcast.xml"
    UPDATES = {"source": {"kind": "sparkle", "ref": FEED, "host": "example.com", "label": "update feed", "name": "example.com",
                          "where": "at example.com"},
               "checked": "2026-12-21T10:00:00+00:00", "error": None, "found_at": "2026-12-21T10:00:00+00:00",
               "found": {"version": "1.1", "url": "https://dl.example.com/Demo-1.1.dmg", "notes_url": None, "published": None},
               "get_url": "https://dl.example.com/Demo-1.1.dmg", "get_from": "sparkle",
               "current_version": "1.0", "current_from": "intune", "state": "available", "notes": []}
    DETAIL = {**UpdateViewTest.DETAIL, "updates": UPDATES, "download": None,
              "installer": {"known": True, "kind": "app", "feed": None, "feed_looked": True}}
    run_js = MacosViewTest.run_js
    SETUP = UpdateViewTest.SETUP

    def test_the_answer_in_words(self):
        r = self.run_js("""
  const words = (over) => {
    view.detail.updates = over === null ? null : { ...server.updates, ...over };
    return { line: view.trackLine, cls: view.trackClass, get: !!view.trackAvailable, have: view.trackHave, stale: !!view.trackStale };
  };
  const notes = (over) => { view.detail.updates = { ...server.updates, notes: ["a note"], ...over }; return [view.trackLine, view.trackNotes]; };
  const offer = (over) => { view.detail.updates = { ...server.updates, ...over };
                            return { first: view.trackFirst, get: view.trackOffer?.get_url || null, line: view.trackLine, notes: view.trackNotes }; };
  return {
    first: offer({ state: "unknown", unknown: "no_installer", current_version: null, current_from: null, notes: ["a note"] }),
    firstNoLink: offer({ state: "unknown", unknown: "no_installer", get_url: null }),
    notInspected: offer({ state: "unknown", unknown: "not_inspected", notes: ["inspect it"] }),
    notComparable: offer({ state: "unknown", unknown: "not_comparable" }),
    newer: offer({}),
    sameFile: notes({ state: "current", same_file: true }),
    unknownNotes: notes({ state: "unknown" }),
    availableNotes: notes({}),
    available: words({}),
    staged: words({ state: "staged" }),
    current: words({ state: "current", found: { version: "1.0" } }),
    unknown: words({ state: "unknown", current_version: null, current_from: null }),
    unchecked: words({ state: "unchecked", found: null, checked: null }),
    error: words({ state: "error", found: null, error: "example.com answered 404 for the update feed" }),
    stale: words({ error: "no connection to the server" }),
    project: words({ current_from: "installer" }).have,
    none: words(null),
  };
""")
        self.assertEqual(r["available"], {"line": "1.1 is available", "cls": "ok-text", "get": True, "have": "In Intune: 1.0.", "stale": False})
        self.assertEqual((r["staged"]["line"], r["staged"]["get"]), ("1.1 is in the project and not published yet", False))
        self.assertEqual((r["current"]["line"], r["current"]["get"], r["current"]["cls"]), ("up to date (it offers 1.0)", False, ""))
        self.assertEqual((r["unknown"]["line"], r["unknown"]["have"]), ("it offers 1.1; whether that is newer can't be told", ""))
        # no installer and nothing published: the note with "Get …" is shown as for a newer version
        self.assertEqual(r["first"], {"first": True, "get": "https://dl.example.com/Demo-1.1.dmg",
                                      "line": "it offers 1.1; the project has no installer yet", "notes": []})
        self.assertEqual((r["firstNoLink"]["first"], r["firstNoLink"]["get"]), (True, None))
        self.assertEqual(r["notInspected"], {"first": False, "get": None, "notes": ["inspect it"],
                                             "line": "it offers 1.1; the project's installer was not inspected yet"})
        self.assertEqual(r["notComparable"], {"first": False, "get": None, "notes": [],
                                              "line": "it offers 1.1; whether that is newer can't be told"})
        self.assertEqual((r["newer"]["first"], r["newer"]["get"]), (False, "https://dl.example.com/Demo-1.1.dmg"))
        # notes of an answer that offers nothing are in the Source card; an offer has them in its note
        self.assertEqual(r["sameFile"], ["nothing new to get (it names 1.1)", ["a note"]])
        self.assertEqual(r["unknownNotes"][1], ["a note"])
        self.assertEqual(r["availableNotes"], ["1.1 is available", []])
        self.assertEqual(r["unchecked"]["line"], "not asked yet")
        self.assertEqual((r["error"]["line"], r["error"]["cls"], r["error"]["stale"]),
                         ("could not be read (example.com answered 404 for the update feed)", "warn-text", False))
        self.assertEqual((r["stale"]["line"], r["stale"]["stale"]), ("1.1 is available", True))      # the answer from before, said as such
        self.assertEqual(r["project"], "In the project: 1.0.")
        self.assertEqual(r["none"], {"line": "", "cls": "", "get": False, "have": "", "stale": False})

    def test_what_an_unwatched_project_is_told(self):
        r = self.run_js("""
  const hint = (installer, over) => {
    Object.assign(view.detail, { updates: null, installer, source: { name: "a.dmg", exists: true }, ...over });
    return view.feedHint;
  };
  const out = {
    found: hint({ known: true, kind: "app", feed: "https://example.com/appcast.xml", feed_looked: true }),
    none: hint({ known: true, kind: "app", feed: null, feed_looked: true }),
    pkg: hint({ known: true, kind: "pkg", feed: null, feed_looked: true }),
    before: hint({ known: true, kind: "app", feed: null, feed_looked: false }),     // inspected before feeds were read
    never: hint({ known: false, kind: null }),
    missing: hint({ known: false, kind: null }, { source: { name: "a.dmg", exists: false } }),
    watched: hint({ known: true, kind: "app", feed: "https://example.com/appcast.xml", feed_looked: true }, { updates: server.updates }),
  };
  // while editing: the feed the installer names is offered when the field holds something else
  Object.assign(view.detail, { installer: { known: true, kind: "app", feed: "https://example.com/appcast.xml", feed_looked: true } });
  await view.startEdit();
  out.suggest = [view.feedSuggestion];
  view.draft.updates_sparkle = "https://example.com/appcast.xml";
  out.suggest.push(view.feedSuggestion);
  view.draft = null;                       // as right after Save: the template is evaluated once more
  out.suggest.push(view.feedSuggestion);
  return out;
""")
        self.assertEqual({k: r[k] for k in ("found", "none", "pkg", "before", "never", "missing", "watched")},
                         {"found": "found", "none": "none", "pkg": "pkg", "before": "ask", "never": "ask", "missing": "", "watched": ""})
        self.assertEqual(r["suggest"], ["https://example.com/appcast.xml", "", ""])

    def test_checks_while_the_page_is_open(self):
        r = self.run_js("""
  let answer = { checked: ["demo", "other"], available: ["demo"] }, lists = 0;
  api.post = async (url, body) => { posts.push([url, body]); if (answer instanceof Error) throw answer; return answer; };
  view.loadProjects = async () => { lists++; };
  view.detail.updates = { ...server.updates, state: "unchecked", found: null };
  view.detail.recipe.name = "Edited on screen";
  await view.checkUpdates();
  const first = { posts: posts.map((p) => p[0]), lists, state: view.detail.updates.state, name: view.detail.recipe.name };
  await view.checkUpdates();                       // asked a moment ago: the server is not bothered again
  const again = posts.length;
  await view.checkUpdates(true);
  const forced = posts[posts.length - 1][0];
  answer = { checked: [], available: [] };         // nothing was due: nothing to reload
  view._updatesAsked = 0;
  await view.checkUpdates();
  const quiet = lists;
  answer = new Error("offline");                   // a failed look is silent, and the next occasion asks again
  view._updatesAsked = 0;
  await view.checkUpdates();
  const retry = view._updatesAsked;
  // something about the project changed: asked again at once, whatever the clock says
  answer = { checked: [], available: [] };
  await view.checkUpdates();
  const before = posts.length;
  realRecheck.call(view);
  await settle();
  return { first, again, forced, quiet, retry, rechecked: posts.length - before, toasts: toasts() };
""")
        self.assertEqual(r["first"], {"posts": ["/api/macos/updates/check"], "lists": 1, "state": "available", "name": "Edited on screen"})
        self.assertEqual((r["again"], r["forced"], r["quiet"]), (1, "/api/macos/updates/check?force=true", 2))
        self.assertEqual((r["retry"], r["rechecked"], r["toasts"]), (0, 1, []))

    def test_check_now_watch_and_stop(self):
        r = self.run_js("""
  let lists = 0, fail = null;
  view.loadProjects = async () => { lists++; };
  api.post = async (url, body) => { posts.push([url, body]); if (fail) throw fail; return { updates: { ...server.updates, state: "current" }, update: {} }; };
  api.put = async (url, body) => { posts.push([url, body]); if (fail) throw fail; return { ...server, updates: body.sparkle ? server.updates : null }; };
  await view.checkNow();
  const now = { state: view.detail.updates.state, lists, busy: view.updateChecking };
  await view.watchFeed(null);
  const stopped = { updates: view.detail.updates, toast: toasts().pop() };
  await view.watchFeed("https://example.com/appcast.xml");
  const watching = { host: view.detail.updates.source.host, toast: toasts().pop() };
  fail = new Error("example.com answered 404 for the update feed");
  await view.checkNow();
  await view.watchFeed("https://example.com/appcast.xml");
  return { now, stopped, watching, posts: posts.map((p) => [p[0], p[1]]), failed: toasts().slice(-2), busy: view.updateChecking };
""")
        self.assertEqual(r["now"], {"state": "current", "lists": 1, "busy": False})
        self.assertEqual(r["stopped"], {"updates": None, "toast": ["ok", "No longer watching for new versions."]})
        self.assertEqual(r["watching"], {"host": "example.com", "toast": ["ok", "Watching example.com for new versions."]})
        self.assertEqual(r["posts"][:3], [["/api/macos/projects/demo/check", {}], ["/api/macos/projects/demo/updates", {"sparkle": None}],
                                          ["/api/macos/projects/demo/updates", {"sparkle": "https://example.com/appcast.xml"}]])
        self.assertEqual(r["failed"], [["err", "Could not look for a new version: example.com answered 404 for the update feed"],
                                       ["err", "example.com answered 404 for the update feed"]])
        self.assertFalse(r["busy"])

    def test_get_takes_the_found_version_into_update(self):
        r = self.run_js(self.SETUP + """
  // "Get 1.1…": Update… opens and fetches the version right away
  view.startUpdate(view.trackAvailable.get_url);
  await settle();
  const got = { step: view.updater.step, link: view.updater.link, offered: view.updater.offered, posts: posts.map((p) => [p[0], p[1]]) };
  view.cancelUpdate();
  // plain "Update…": the found version's link is in the field, nothing is fetched yet
  posts.length = 0;
  view.startUpdate();
  const plain = { step: view.updater.step, url: view.updater.url, posts: posts.length };
  view.cancelUpdate();
  // nothing newer found: the recipe's own link, as before
  view.detail.updates = { ...server.updates, state: "current" };
  view.detail.download = { url: "https://example.com/latest", host: "example.com", last: null };
  view.startUpdate();
  const current = { url: view.updater.url, offered: view.updater.offered };
  view.cancelUpdate();
  view.startUpdate({ type: "click" });             // called with the click event: not a link
  const event = { step: view.updater.step, url: view.updater.url };
  return { got, plain, current, event };
""")
        link = "https://dl.example.com/Demo-1.1.dmg"
        self.assertEqual(r["got"], {"step": "inspect", "link": link, "offered": {"version": "1.1", "url": link, "where": "at example.com"},
                                    "posts": [["/api/macos/inspect", {"url": link}]]})
        self.assertEqual(r["plain"], {"step": "source", "url": link, "posts": 0})
        self.assertEqual(r["current"], {"url": "https://example.com/latest", "offered": None})
        self.assertEqual(r["event"], {"step": "source", "url": "https://example.com/latest"})

    def test_get_fetches_what_the_server_says(self):
        r = self.run_js(self.SETUP + """
  // the catalogue found the version, the recipe names its own download link: that one is fetched
  Object.assign(view.detail.updates, { get_url: "https://dl.example.com/enterprise/Demo.pkg", get_from: "recipe",
    source: { kind: "cask", ref: "demo", host: "formulae.brew.sh", label: "Homebrew cask catalogue", name: "demo", where: "in the Homebrew cask catalogue (demo)" } });
  view.startUpdate();
  const own = { url: view.updater.url, offered: view.updater.offered };
  view.cancelUpdate();
  // a version that names no usable installer: nothing to fetch, the recipe's link is offered as always
  Object.assign(view.detail.updates, { get_url: null, get_from: null });
  view.detail.download = { url: "https://example.com/latest", host: "example.com", last: null };
  view.startUpdate();
  return { own, none: { url: view.updater.url, offered: view.updater.offered } };
""")
        self.assertEqual(r["own"], {"url": "https://dl.example.com/enterprise/Demo.pkg", "offered": {
            "version": "1.1", "url": "https://dl.example.com/enterprise/Demo.pkg", "where": "in the Homebrew cask catalogue (demo)"}})
        self.assertEqual(r["none"], {"url": "https://example.com/latest", "offered": None})

    def test_catalogue_search(self):
        r = self.run_js("""
  const gets = [], puts = [];
  let answer = { q: "", results: [{ token: "demo", names: ["Demo"], why: ["installs Demo.app"] }], catalogue: { count: 2, stale: null } };
  let hold = null;
  api.get = async (url) => {
    gets.push(url);
    if (hold) await hold;
    if (answer instanceof Error) throw answer;
    return JSON.parse(JSON.stringify(answer));
  };
  let putAnswer = null;
  api.put = async (url, body) => { puts.push([url, body]); if (putAnswer) throw putAnswer; return { ...server, updates: { ...server.updates, state: "current" } }; };
  view.loadProjects = async () => {};
  view.detail.updates = null;
  await view.openCaskSearch();
  const opened = { gets: [...gets], results: view.caskSearch.results.map((c) => c.token), loading: view.caskSearch.loading, loaded: view.caskSearch.loaded };
  // typing: the answer to an earlier text is not shown over a later one
  let release;
  hold = new Promise((r) => { release = r; });
  view.caskSearch.q = "chro";
  const slow = view.caskSearchRun();
  view.caskSearch.q = "chrome";
  hold = null;
  answer = { q: "chrome", results: [{ token: "google-chrome", names: ["Google Chrome"], why: [] }], catalogue: { count: 2, stale: null } };
  await view.caskSearchRun();
  answer = { q: "chro", results: [{ token: "chromium", names: [], why: [] }], catalogue: { count: 2, stale: null } };
  release();
  await slow;
  const typed = { results: view.caskSearch.results.map((c) => c.token), loading: view.caskSearch.loading, last: gets[gets.length - 1] };
  // a refused pick stays in the dialog; a pick that worked closes it and shows the project
  putAnswer = new Error("'demo' already has a publish job (running)");
  await view.pickCask("google-chrome");
  const refused = { open: !!view.caskSearch, error: view.caskSearch.error, picking: view.caskSearch.picking };
  putAnswer = null;
  await view.pickCask("google-chrome");
  const picked = { open: !!view.caskSearch, state: view.detail.updates.state, toast: toasts().pop(), puts };
  // the catalogue can't be had
  answer = new Error("formulae.brew.sh answered 503 for the Homebrew cask catalogue");
  await view.openCaskSearch();
  const failed = { error: view.caskSearch.error, results: view.caskSearch.results, loading: view.caskSearch.loading };
  view.caskSearch = null;
  await view.caskSearchRun();              // closed meanwhile: nothing happens
  return { opened, typed, refused, picked, failed, quiet: gets.length };
""")
        self.assertEqual(r["opened"], {"gets": ["/api/macos/projects/demo/casks?q="], "results": ["demo"], "loading": False, "loaded": True})
        self.assertEqual(r["typed"], {"results": ["google-chrome"], "loading": False, "last": "/api/macos/projects/demo/casks?q=chrome"})
        self.assertEqual(r["refused"], {"open": True, "error": "'demo' already has a publish job (running)", "picking": None})
        self.assertEqual(r["picked"], {"open": False, "state": "current", "toast": ["ok", "Watching the catalogue's entry google-chrome for new versions."],
                                       "puts": [["/api/macos/projects/demo/updates", {"cask": "google-chrome"}]] * 2})
        self.assertEqual(r["failed"], {"error": "formulae.brew.sh answered 503 for the Homebrew cask catalogue", "results": [], "loading": False})
        self.assertEqual(r["quiet"], 4)

    def test_the_feed_option_in_the_wizard_and_in_update(self):
        r = self.run_js(self.SETUP + """
  const FEED = "https://example.com/appcast.xml";
  const created = [];
  const realPost = api.post;
  api.post = async (url, body) => {
    if (url === "/api/macos/projects") { created.push(body.watch_feed); throw new Error("stop here"); }
    return realPost(url, body);
  };
  const wizard = async (info, set) => {
    view.newPackage();
    await view.wizardChoose();
    await detected({ ...INFO, prefix: "com.x.pkg", ...info });
    const preset = view.wizard.form.watch_feed;
    Object.assign(view.wizard.form, set || {});
    await view.wizardCreate();
    view.cancelWizard();
    return preset;
  };
  const presets = [await wizard({ feed: FEED }), await wizard({ feed: FEED }, { watch_feed: false }), await wizard({ feed: null }),
                   await wizard({ feed: null }, { watch_feed: true })];
  const update = async (over, set) => {
    checkAnswer = check(over);
    view.startUpdate();
    await view.flowChoose("updater");
    await detected();
    const seen = { offer: view.updateFeedOffer, preset: view.updater.watch_feed };
    Object.assign(view.updater, set || {});
    posts.length = 0;
    await view.updateApply();
    view.planView = null;
    return { ...seen, sent: posts[0][1].watch_feed };
  };
  return {
    presets, created,
    unwatched: await update({ feed: FEED, feed_watched: null }),
    declined: await update({ feed: FEED, feed_watched: null }, { watch_feed: false }),
    other: await update({ feed: FEED, feed_watched: "https://example.org/old.xml" }),
    switched: await update({ feed: FEED, feed_watched: "https://example.org/old.xml" }, { watch_feed: true }),
    same: await update({ feed: FEED, feed_watched: FEED }, { watch_feed: true }),
    none: await update({ feed: null, feed_watched: FEED }, { watch_feed: true }),
  };
""")
        feed = self.FEED
        self.assertEqual((r["presets"], r["created"]), ([True, True, False, False], [True, False, False, False]))
        self.assertEqual(r["unwatched"], {"offer": feed, "preset": True, "sent": True})
        self.assertEqual(r["declined"]["sent"], False)
        self.assertEqual(r["other"], {"offer": feed, "preset": False, "sent": False})       # the recipe's own choice stays unless asked
        self.assertEqual(r["switched"]["sent"], True)
        self.assertEqual(r["same"], {"offer": "", "preset": False, "sent": False})
        self.assertEqual(r["none"], {"offer": "", "preset": False, "sent": False})


NETWORK_STUBS = """
const net = { down: false }, routes = {}, requests = [], sources = [];
const fetch = async (url, opts) => {
  requests.push([opts.method, url]);
  if (net.down) throw new TypeError("Load failed");
  const route = routes[url] || { status: 404, body: { detail: "not found" } };
  const { status, body } = typeof route === "function" ? route(opts) : route;
  return { ok: status < 400, status, text: async () => JSON.stringify(body) };
};
class EventSource {
  constructor(url) { this.url = url; this.readyState = 0; this.handlers = {}; sources.push(this); }
  addEventListener(kind, f) { this.handlers[kind] = f; }
  close() { this.readyState = 2; }
  fire(kind, data) { this.handlers[kind]({ data: JSON.stringify(data) }); }
}
class FormData {}
const settle = async () => { for (let i = 0; i < 50; i++) await null; };
"""


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class ConnectionTest(unittest.TestCase):
    """What the page does when the server, the event stream or the Microsoft session goes away
    (the real api.js and app.js stores on a fake network)."""

    def run_js(self, body: str) -> dict:
        stubs = SHELL_STUBS.split("let server = null;")[0]      # everything but the fake api
        out = jsc(stubs + NETWORK_STUBS + (STATIC / "api.js").read_text() + (STATIC / "app.js").read_text() + f"""
listeners["alpine:init"]();
const conn = stores.conn, con = stores.console, auth = stores.auth, events = [];
for (const name of ["server-back", "job-finished", "auth-changed"]) bus.addEventListener(name, (ev) => events.push(name));
routes["/api/info"] = {{ status: 200, body: {{ api_version: EXPECTED_API_VERSION }} }};
const toasts = () => stores.toast.items.map((t) => [t.kind, t.message]);
const failed = async (promise) => {{ try {{ await promise; return null; }} catch (e) {{ return [e.status, e.code, e.message]; }} }};
(async () => {{
{body}
}})().then((r) => print(JSON.stringify(r)), (e) => print(JSON.stringify({{ threw: String(e) + (e.stack || "") }})));
""")
        r = json.loads(out)
        self.assertNotIn("threw", r if isinstance(r, dict) else {}, r)
        return r

    def test_server_gone_and_back(self):
        r = self.run_js("""
  net.down = true;
  const error = await failed(api.get("/api/macos/projects"));
  const down = { offline: conn.offline, polling: intervals.filter(Boolean).length };
  await failed(api.get("/api/macos/projects"));              // more failures don't stack up timers
  const still = intervals.filter(Boolean).length;
  await intervals[0]();                                       // the poll, while still down
  const polled = { offline: conn.offline, events: [...events] };
  net.down = false;
  await intervals[0]();
  return { error, down, still, polled, offline: conn.offline, polling: intervals.filter(Boolean).length, events };
""")
        self.assertEqual(r["error"], [0, "offline", "no connection to the macpackager server"])
        self.assertEqual((r["down"], r["still"]), ({"offline": True, "polling": 1}, 1))
        self.assertEqual(r["polled"], {"offline": True, "events": []})
        self.assertEqual((r["offline"], r["polling"], r["events"]), (False, 0, ["server-back"]))

    def test_restarted_server_locks_the_page(self):
        r = self.run_js("""
  net.down = true;
  await failed(api.get("/api/info"));
  net.down = false;
  routes["/api/info"] = { status: 401, body: { detail: "session locked", code: "session_locked" } };
  await intervals[0]();
  const state = { offline: conn.offline, locked: conn.locked, polling: intervals.filter(Boolean).length, events: [...events] };
  net.down = true;                                            // and it stays that way
  await failed(api.get("/api/info"));
  return { state, offline: conn.offline, locked: conn.locked };
""")
        self.assertEqual(r["state"], {"offline": False, "locked": True, "polling": 0, "events": []})
        self.assertEqual((r["offline"], r["locked"]), (False, True))

    def test_interrupted_job_stream(self):
        r = self.run_js("""
  const job = { id: "j1", kind: "publish", title: "Publish demo", project: "demo", status: "running" };
  con.follow(job);
  sources[0].fire("log", { message: "uploading", ts: 1 });
  sources[0].onerror();                                       // readyState 0: the browser reconnects by itself
  await settle();
  const interrupted = { reconnecting: con.reconnecting, running: !!con.running, probed: requests.some((q) => q[1] === "/api/info") };
  sources[0].onopen();
  const resumed = { reconnecting: con.reconnecting, lines: con.lines.length, sources: sources.length };

  // the browser gives up (the server answers the stream with an error) but the job is still there
  routes["/api/jobs/j1"] = { status: 200, body: { ...job, status: "succeeded", result: { uploaded: true } } };
  sources[0].readyState = 2;
  sources[0].onerror();
  await settle();
  const refollowed = { sources: sources.length, url: sources[1].url, lines: con.lines.length };
  sources[1].fire("status", { status: "succeeded", result: { uploaded: true }, ts: 2 });
  sources[1].handlers.end({});
  const finished = { status: con.job.status, events: [...events] };

  // the same, but the server was restarted: it doesn't know the job
  events.length = 0;
  con.follow({ ...job, id: "j2" });
  routes["/api/jobs/j2"] = { status: 404, body: { detail: "no such job: j2" } };
  sources[2].readyState = 2;
  sources[2].onerror();
  await settle();
  return { interrupted, resumed, refollowed, finished,
           lost: { status: con.job.status, running: !!con.running, events, last: con.lines.map((l) => l.level).slice(-2) } };
""")
        self.assertEqual(r["interrupted"], {"reconnecting": True, "running": True, "probed": True})
        self.assertEqual(r["resumed"], {"reconnecting": False, "lines": 1, "sources": 1})
        self.assertEqual(r["refollowed"], {"sources": 2, "url": "/api/jobs/j1/events", "lines": 0})
        self.assertEqual(r["finished"], {"status": "succeeded", "events": ["job-finished"]})
        self.assertEqual(r["lost"], {"status": "lost", "running": False, "events": ["job-finished"], "last": ["error", "error"]})

    def test_cancel(self):
        r = self.run_js("""
  const job = { id: "j1", kind: "publish", title: "Publish demo", project: "demo", status: "running", cancellable: true, cancelling: false };
  const posts = () => requests.filter((q) => q[0] === "POST").map((q) => q[1]);
  con.follow({ ...job, id: "j0", kind: "signin", cancellable: false });
  const signin = con.canCancel;
  con.follow(job);
  const offered = con.canCancel;
  routes["/api/jobs/j1/cancel"] = { status: 200, body: job };
  await con.cancel();
  await con.cancel();                                         // a second click asks nothing
  const asked = { posts: posts(), cancelling: con.job.cancelling };
  sources[1].fire("status", { status: "cancelled", ts: 2 });
  sources[1].handlers.end({});
  const ended = { status: con.job.status, running: !!con.running, can: con.canCancel, error: con.job.error || null, toasts: toasts(), events: [...events] };

  // the publish has begun to change Intune: no Cancel, and a click that was under way is told so
  con.follow({ ...job, id: "j2" });
  routes["/api/jobs/j2/cancel"] = { status: 409, body: { detail: "this job can't be cancelled (any more)" } };
  await con.cancel();
  const late = { cancelling: con.job.cancelling, toasts: toasts() };
  sources[2].fire("cancellable", { value: false });
  return { signin, offered, asked, ended, late, closed: con.canCancel };
""")
        self.assertEqual((r["signin"], r["offered"], r["closed"]), (False, True, False))
        self.assertEqual(r["asked"], {"posts": ["/api/jobs/j1/cancel"], "cancelling": True})
        self.assertEqual(r["ended"], {"status": "cancelled", "running": False, "can": False, "error": None, "toasts": [],
                                      "events": ["job-finished"]})
        self.assertEqual(r["late"], {"cancelling": False,
                                     "toasts": [["warn", "Not cancelled: this job can't be cancelled (any more)"]]})

    def test_a_stream_that_keeps_failing_is_given_up(self):
        r = self.run_js("""
  const job = { id: "j1", kind: "build", title: "Build demo", project: "demo", status: "running" };
  routes["/api/jobs/j1"] = { status: 200, body: job };
  con.follow(job);
  for (let i = 0; i < 6 && con.job.status !== "lost"; i++) {
    const es = sources[sources.length - 1];
    es.readyState = 2;
    es.onerror();
    await settle();
  }
  const gaveUp = { sources: sources.length, status: con.job.status, running: !!con.running };
  // a stream that opens counts as working again
  con.follow({ ...job, id: "j2" });
  routes["/api/jobs/j2"] = { status: 200, body: { ...job, id: "j2" } };
  sources[sources.length - 1].onopen();
  const es = sources[sources.length - 1];
  es.readyState = 2;
  es.onerror();
  await settle();
  return { gaveUp, again: con.job.status, events };
""")
        self.assertEqual(r["gaveUp"], {"sources": 4, "status": "lost", "running": False})
        self.assertEqual((r["again"], r["events"]), ("running", ["job-finished"]))

    def test_stream_lost_while_the_server_is_unreachable(self):
        r = self.run_js("""
  const job = { id: "j1", kind: "build", title: "Build demo", project: "demo", status: "running" };
  con.follow(job);
  net.down = true;
  sources[0].readyState = 2;
  sources[0].onerror();
  await settle();
  const waiting = { reconnecting: con.reconnecting, status: con.job.status, offline: conn.offline };
  net.down = false;
  routes["/api/jobs/j1"] = { status: 200, body: { ...job, status: "failed", error: "boom" } };
  bus.addEventListener("server-back", () => con.resync());    // what the app shell does
  await intervals[0]();
  await settle();
  return { waiting, sources: sources.length, reconnecting: con.reconnecting };
""")
        self.assertEqual(r["waiting"], {"reconnecting": True, "status": "running", "offline": True})
        self.assertEqual((r["sources"], r["reconnecting"]), (2, False))

    def test_expired_microsoft_session(self):
        r = self.run_js("""
  auth.signedIn = true;
  auth.account = "admin@contoso.com";
  routes["/api/auth/status"] = { status: 200, body: { configured: true, signed_in: false, account: "admin@contoso.com" } };
  routes["/api/groups?q=mac"] = { status: 401, body: { detail: "not signed in to Microsoft", code: "not_signed_in" } };
  const first = await failed(api.get("/api/groups?q=mac"));
  await settle();
  await failed(api.get("/api/groups?q=mac"));                 // already known: no second notice
  await settle();
  return { first, signedIn: auth.signedIn, toasts: toasts(), events,
           statusCalls: requests.filter((q) => q[1] === "/api/auth/status").length };
""")
        self.assertEqual(r["first"][:2], [401, "not_signed_in"])
        self.assertEqual((r["signedIn"], r["events"], r["statusCalls"]), (False, ["auth-changed"], 1))
        self.assertEqual(r["toasts"], [["warn", "Your Microsoft session has expired: sign in again."]])

    def test_sign_in_banner_says_why_and_how_long(self):
        r = self.run_js("""
  con.follow({ id: "j1", kind: "publish", title: "Publish demo", project: "demo", status: "running" });
  const idle = [con.signinReason, con.signinLeft];
  con.now = 1000;
  sources[0].fire("browser_signin", { timeout: 300, redirect_uri: "http://localhost", ts: 990 });
  const browser = [con.signinReason, con.signinLeft];
  sources[0].fire("device_code", { user_code: "ABCD", verification_uri: "https://x", expires_in: 900, ts: 100 });
  const late = [!!con.browserSignin, con.signinLeft];
  routes["/api/auth/status"] = { status: 200, body: { configured: true, signed_in: true, account: "admin@contoso.com" } };
  sources[0].fire("signin_end", { ts: 1001 });
  await settle();
  const topBar = [auth.signedIn, auth.account];        // the publish job signed in: the page knows at once
  const over = [con.signinReason, con.signinLeft];
  con.follow({ id: "j2", kind: "signin", title: "Sign in to Microsoft", status: "running" });
  sources[1].fire("device_code", { user_code: "ABCD", verification_uri: "https://x", expires_in: 900, ts: 1000 });
  return { idle, browser, late, over, topBar, own: [con.signinReason, con.signinLeft] };
""")
        self.assertEqual(r["idle"], ["", ""])
        self.assertIn("“Publish demo” is waiting", r["browser"][0])
        self.assertEqual(r["browser"][1], "4:50 left")
        self.assertEqual(r["late"], [False, "time is up"])
        self.assertEqual(r["over"], ["", ""])
        self.assertEqual(r["topBar"], [True, "admin@contoso.com"])
        self.assertEqual(r["own"], ["", "15:00 left"])


@unittest.skipUnless(JSC.exists(), "JavaScriptCore (jsc) not available")
class PayloadTreeTest(unittest.TestCase):
    """The Payload tab's tree: the pure model (macos-recipe.js) and what the view does with it."""

    def model(self, body: str):
        return json.loads(jsc(RECIPE_JS.read_text() + f"""
const names = (rows) => rows.map((r) => "  ".repeat(r.depth) + r.name + (r.type === "file" ? " +" + r.index : r.type === "installer" ? " *" : ""));
print(JSON.stringify((() => {{ {body} }})()));
"""))

    def test_paths(self):
        r = self.model("""
  return [["/Library//Preferences/", "/Library/./x", "/", "relative/x", "", null, "/a/../b", "  /a b/c  "].map(macosNormPath),
          ["/a/b", "/a", "/"].map(macosParentPath), [macosJoinPath("/", "x"), macosJoinPath("/a/", "x")]];
""")
        self.assertEqual(r[0], ["/Library/Preferences", "/Library/x", "/", None, None, None, None, "/a b/c"])
        self.assertEqual(r[1:], [["/a", "/", "/"], ["/x", "/a/x"]])

    def test_tree_puts_everything_in_its_folder(self):
        r = self.model("""
  const tree = macosPayloadTree(
    [{ path: "/Applications/Firefox.app", bundle_id: "org.mozilla.firefox", version: "134.0" }],
    [{ src: "files/policies.json", dest: "/Applications/Firefox.app/Contents/Resources/distribution/policies.json", mode: "0644" },
     { src: "files/b.plist", dest: "/Library/Preferences/b.plist" },
     { src: "files/A.plist", dest: "/Library/Preferences/A.plist" },
     { src: "files/lost.txt", dest: "" }, { src: "/Users/x/rel.txt", dest: "etc/rel.txt" }],
    ["/Library/LaunchDaemons", "/Applications"]);
  const rows = macosPayloadRows(tree, {}, true);
  const app = rows.find((x) => x.type === "installer");
  return { names: names(rows), unplaced: tree.unplaced, app: [app.bundle_id, app.version, app.count, app.hasChildren],
           counts: Object.fromEntries(rows.filter((x) => x.depth <= 1).map((x) => [x.path, x.count])),
           keys: new Set(rows.map((x) => x.key)).size === rows.length };
""")
        self.assertEqual(r["names"], [
            "/",
            "  Applications",
            "    Firefox.app *",
            "      Contents",
            "        Resources",
            "          distribution",
            "            policies.json +0",
            "  Library",
            "    LaunchDaemons",
            "    Preferences",
            "      A.plist +2",
            "      b.plist +1"])
        self.assertEqual(r["unplaced"], [{"index": 3, "name": "lost.txt"}, {"index": 4, "name": "rel.txt"}])
        self.assertEqual(r["app"], ["org.mozilla.firefox", "134.0", 1, True])
        self.assertEqual(r["counts"], {"/": 3, "/Applications": 1, "/Library": 2})
        self.assertTrue(r["keys"])

    def test_closed_folders_duplicates_and_folders_holding_files(self):
        r = self.model("""
  const files = [{ src: "files/Tools", dest: "/Library/Tools" }, { src: "files/extra.sh", dest: "/Library/Tools/extra.sh" },
                 { src: "files/one.plist", dest: "/Library/Preferences/x.plist" }, { src: "files/two.plist", dest: "/Library/Preferences/x.plist" },
                 { src: "files/Other.app", dest: "/Applications/App.app" }];
  const tree = macosPayloadTree([{ path: "/Applications/App.app" }], files, []);
  const open = macosPayloadRows(tree, {}, false);
  const closed = macosPayloadRows(tree, { "/Library": true }, false);
  const tools = open.find((x) => x.path === "/Library/Tools");
  return { open: names(open), closed: names(closed), library: closed.find((x) => x.path === "/Library"),
           tools: [tools.type, tools.index, tools.hasChildren, tools.count],
           dup: open.filter((x) => x.duplicate).map((x) => x.key), replaces: open.filter((x) => x.replaces).map((x) => x.path) };
""")
        self.assertEqual(r["open"], ["Applications", "  App.app +4", "Library", "  Preferences", "    x.plist +2", "    x.plist +3",
                                     "  Tools +0", "    extra.sh +1"])
        self.assertEqual(r["closed"], ["Applications", "  App.app +4", "Library"])
        self.assertEqual((r["library"]["open"], r["library"]["hasChildren"], r["library"]["count"]), (False, True, 4))
        self.assertEqual(r["tools"], ["file", 0, True, 2])
        self.assertEqual((r["dup"], r["replaces"]), (["f2", "f3"], ["/Applications/App.app"]))

    DETAIL = {"name": "demo", "app_id": None, "source": {"kind": "dmg", "exists": True},
              "installer": {"known": True, "kind": "app", "inner": "Rectangle.app",
                            "items": [{"path": "/Applications/Rectangle.app", "bundle_id": "com.knollsoft.Rectangle", "version": "0.80"}]},
              "files": [{"rel": "files/Tools", "path": "/p/files/Tools", "dest": "/Library/Tools", "mode": None, "is_dir": True, "exists": True}],
              "recipe": {"name": "Demo", "source": "Rectangle.dmg", "identifier": "com.x.demo",
                         "files": [{"src": "files/Tools", "dest": "/Library/Tools"}], "intune": {"displayName": "Demo"}}}

    def view(self, body: str):
        out = jsc(SHELL_STUBS + "var clearTimeout = () => {};\nconst prompts = [];\nlet promptAnswer = null;\n"
                  "const prompt = (m) => { prompts.push(m); return promptAnswer; };\n"
                  + "".join((STATIC / f).read_text() for f in ("app.js", "platform/macos-recipe.js", "platform/macos.js"))
                  + f"""
server = {json.dumps(self.DETAIL)};
listeners["alpine:init"]();
const posts = [];
api.post = async (url, body) => {{ posts.push(url); return {{ id: "job1", kind: "inspect", project: "demo", status: "queued" }}; }};
stores.console.follow = () => {{}};
const view = macosView();
view.selected = "demo";
view.detail = JSON.parse(JSON.stringify(server));
view.editing = true;
view.draft = macosDraftFromRecipe(view.detail.recipe);
const names = () => view.payloadRows.map((r) => "  ".repeat(r.depth) + r.name + (r.type === "file" ? " +" + r.index : r.type === "installer" ? " *" : ""));
const drop = (files, items) => ({{ dataTransfer: {{ files: files || [], items: items || [] }} }});
const row = (path) => view.payloadRows.find((r) => r.path === path);
(async () => {{
{body}
}})().then((r) => print(JSON.stringify(r)), (e) => print(JSON.stringify({{ threw: String(e) + (e.stack || "") }})));
""")
        r = json.loads(out)
        self.assertNotIn("threw", r if isinstance(r, dict) else {}, r)
        return r

    def test_view_shows_installer_app_and_follows_the_install_folder(self):
        r = self.view("""
  const start = names();
  const target = view.payloadTarget;
  view.draft.app_install_dir = "/Applications/Utilities/";
  const moved = view.installerItems.map((i) => i.path);
  view.draft.source = "Other.dmg";                 // not saved yet: nobody knows what is in it
  const other = { known: view.installerKnown, items: view.installerItems.length };
  view.editing = false;
  const readOnly = view.payloadView.map((x) => [x.depth, x.name, x.type]);
  return { start, target, moved, other, readOnly, icons: [view.payloadIcon({ type: "file", hasChildren: false }, true),
           view.payloadIcon({ type: "file" }, false), view.payloadIcon({ type: "installer" }, false)] };
""")
        self.assertEqual(r["start"], ["/", "  Applications", "    Rectangle.app *", "  Library", "    Application Support",
                                      "    LaunchAgents", "    LaunchDaemons", "    Preferences", "    Tools +0"])
        self.assertEqual(r["target"], "/Library/Preferences")
        self.assertEqual(r["moved"], ["/Applications/Utilities/Rectangle.app"])
        self.assertEqual(r["other"], {"known": False, "items": 0})
        self.assertEqual(r["readOnly"], [[0, "Applications", "folder"], [1, "Rectangle.app", "installer"],
                                         [0, "Library", "folder"], [1, "Tools", "file"]])
        self.assertEqual(r["icons"], ["📁", "📄", "📦"])

    def test_adding_moving_and_removing_files(self):
        r = self.view("""
  view.payloadToggle(row("/Library"));
  const collapsed = names().length;
  view.payloadSelect(row("/Applications/Rectangle.app"));
  const kind = view.payloadSel.kind;
  view.addPayloadItem("files/policies.json", "policies.json", null, "0644");     // into the selected bundle
  const inApp = view.draft.files[1].dest;
  const selected = [view.payloadSel, view.payloadFile.src, view.payloadTarget];
  view.payloadFile.mode = "0755";                                                // the side panel edits the recipe entry itself

  view.addPayloadItem("files/a.plist", "a.plist", "/Library/Preferences", "0644");   // the target folder opens again
  const reopened = names().includes("    Preferences");

  // drag the plist onto another folder, onto a plain file (= that file's folder), and onto itself
  view.payloadDragStart({}, row("/Library/Preferences/a.plist"));
  view.payloadDrop(drop(), row("/Library/LaunchDaemons"));
  const moved = view.draft.files[2].dest;
  view.payloadDragStart({}, view.payloadRows.find((x) => x.index === 2));
  view.payloadDrop(drop(), row("/Applications/Rectangle.app/policies.json"));
  const besideFile = view.draft.files[2].dest;
  view.movePayload(0, "/Library/Tools");                                         // a folder into itself: ignored
  view.movePayload(0, "/Library");                                               // where it already is: ignored
  const tools = view.draft.files[0].dest;

  view.payloadSel = { kind: "file", index: 2 };
  view.removePayload(2);
  return { collapsed, kind, inApp, selected, mode: view.draft.files[1].mode, reopened, moved, besideFile, tools,
           left: view.draft.files.map((f) => f.dest), after: view.payloadSel, drag: view.payloadDrag,
           recipe: macosRecipeFromDraft(view.draft, view.detail.recipe).files };
""")
        self.assertEqual((r["collapsed"], r["kind"]), (4, "installer"))
        self.assertEqual(r["inApp"], "/Applications/Rectangle.app/policies.json")
        self.assertEqual(r["selected"], [{"kind": "file", "index": 1}, "files/policies.json", "/Applications/Rectangle.app"])
        self.assertEqual((r["mode"], r["reopened"]), ("0755", True))
        self.assertEqual((r["moved"], r["besideFile"], r["tools"]),
                         ("/Library/LaunchDaemons/a.plist", "/Applications/Rectangle.app/a.plist", "/Library/Tools"))
        self.assertEqual(r["left"], ["/Library/Tools", "/Applications/Rectangle.app/policies.json"])
        self.assertEqual((r["after"], r["drag"]), ({"kind": "folder", "path": "/Applications/Rectangle.app"}, None))
        self.assertEqual(r["recipe"], [{"src": "files/Tools", "dest": "/Library/Tools"},
                                       {"src": "files/policies.json", "dest": "/Applications/Rectangle.app/policies.json", "mode": "0755"}])

    def test_drops_folders_and_new_folders(self):
        r = self.view("""
  const uploaded = [];
  view.uploadOne = async (kind, file) => { uploaded.push(file.name); return { rel: "files/" + file.name }; };
  const file = (name) => ({ name });
  const item = (name, dir) => ({ kind: "file", webkitGetAsEntry: () => ({ isDirectory: dir }), getAsFile: () => file(name) });
  // from the Finder onto a folder row: uploaded and placed there; a dropped folder is refused
  await view.payloadDrop(drop([file("a.plist"), file("Stuff")], [item("a.plist", false), item("Stuff", true)]), row("/Library/LaunchAgents"));
  // onto the tab, outside the tree: into the selected folder
  view.payloadSel = { kind: "folder", path: "/Library/Preferences" };
  view.onDrop(drop([file("b.plist")]));
  await null; await null; await null;

  promptAnswer = "/opt/tool/";
  view.payloadSel = { kind: "folder", path: "/" };
  view.payloadNewFolder();
  const made = { sel: view.payloadSel, shown: !!row("/opt/tool"), removable: view.payloadFolderRemovable(view.payloadFolderRow),
                 known: view.payloadFolderRemovable(row("/Library/Preferences")) };
  promptAnswer = "../etc";
  view.payloadNewFolder();
  promptAnswer = null;
  view.payloadNewFolder();                          // cancelled
  view.payloadRemoveFolder(row("/opt/tool"));

  stores.picker.open = async () => "/Users/a/Fonts";
  view.payloadSel = { kind: "folder", path: "/Library" };
  await view.choosePayloadFolder();
  const folder = view.draft.files[view.draft.files.length - 1];
  await view.inspectInstaller();
  return { uploaded, dests: view.draft.files.slice(1, 3).map((f) => [f.dest, f.mode]), made, gone: !row("/opt/tool"),
           folders: view.payloadFolders, toasts: stores.toast.items.map((t) => t.kind), folder,
           isDir: view.payloadIsDir(view.payloadRows.find((x) => x.name === "Fonts")),
           savedDir: view.payloadIsDir(row("/Library/Tools")), posts };
""")
        self.assertEqual(r["uploaded"], ["a.plist", "b.plist"])
        self.assertEqual(r["dests"], [["/Library/LaunchAgents/a.plist", "0644"], ["/Library/Preferences/b.plist", "0644"]])
        self.assertEqual(r["made"], {"sel": {"kind": "folder", "path": "/opt/tool"}, "shown": True, "removable": True, "known": False})
        self.assertEqual((r["gone"], r["folders"], r["toasts"]), (True, [], ["warn", "err"]))
        self.assertEqual(r["folder"], {"src": "/Users/a/Fonts", "dest": "/Library/Fonts", "mode": ""})
        self.assertEqual((r["isDir"], r["savedDir"]), (True, True))
        self.assertEqual(r["posts"], ["/api/macos/projects/demo/inspect"])


if __name__ == "__main__":
    unittest.main()
