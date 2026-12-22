"""Scope tags in recipes, and deleting a project's app from Intune (no network)."""
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import workflow  # noqa: E402
from macpackager.intune import content  # noqa: E402
from macpackager.intune.graph import GraphClient  # noqa: E402
from macpackager.plan import publish_plan, render  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.recipe_io import read_recipe, save_recipe  # noqa: E402
from macpackager.state import load_state, save_state, upload_history  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

try:
    from test_import import APP, Base, FakeGraph, app
    from test_web import H, WebBase, make_project, sse_events
    from test_web_js import MacosViewTest as _View, RecipeRoundTripTest as _RoundTrip
except ImportError:
    from tests.test_import import APP, Base, FakeGraph, app
    from tests.test_web import H, WebBase, make_project, sse_events
    from tests.test_web_js import MacosViewTest as _View, RecipeRoundTripTest as _RoundTrip

js_view, js_recipe = _View.run_js, _RoundTrip.run_js
VIEW_DETAIL = _View.DETAIL
del _View, _RoundTrip           # not to be run a second time from here

TAGS = [{"id": "0", "displayName": "Default"}, {"id": "2", "displayName": "Berlin"}, {"id": "3", "displayName": "Paris"}]


class Graph(FakeGraph):
    """Also has scope tags (tags=None: the permission to read them is missing) and deletes."""

    def __init__(self, app_data=None, tags=TAGS, gone=False):
        super().__init__(app_data)
        self.tags, self.gone = tags, gone

    def get(self, path, headers=None):
        if self.gone and path.startswith(content.APPS):
            raise self._err(404)
        return super().get(path, headers)

    def get_all(self, path):
        if path.endswith("/roleScopeTags"):
            self.calls.append(("GET", path))
            if self.tags is None:
                raise self._err(403)
            return self.tags
        return super().get_all(path)

    def delete(self, path):
        self.calls.append(("DELETE", path))
        self.gone = True

    def patched(self):
        return [c[2] for c in self.calls if c[0] == "PATCH"]


class ScopeTagTest(Base):
    def project(self, tags, graph=None):
        _snap, project = self.imported(graph)
        data = read_recipe(project.base_dir)
        data["intune"]["scopeTags"] = tags
        save_recipe(project.base_dir, data)
        return load_project(project.base_dir)

    def test_recipe(self):
        p = self.project(["2", "Berlin", "2"])
        self.assertEqual(p.intune.scope_tags, ["2", "Berlin"])
        self.assertIn('- "2"', p.recipe.read_text())                    # an id stays a string
        text = p.recipe.read_text()
        for bad in ("scopeTags: Berlin", "scopeTags: [true]", 'scopeTags: [""]', "scopeTags: [{a: 1}]"):
            p.recipe.write_text(text[:text.index("  scopeTags:")] + f"  {bad}\n")
            with self.assertRaisesRegex(PackagingError, "scopeTags must be a list", msg=bad):
                load_project(p.recipe)
        p.recipe.write_text(text[:text.index("  scopeTags:")] + "  scopeTags: [7]\n")
        self.assertEqual(load_project(p.recipe).intune.scope_tags, ["7"])

    def test_without_tags_nothing_is_asked_or_sent(self):
        g = Graph(tags=None)
        project = self.project(None)
        self.assertEqual(publish_plan(project, g).errors, [])
        workflow.publish_project(project, g)
        self.assertNotIn("roleScopeTagIds", g.patched()[0])
        self.assertFalse([c for c in g.calls if c[1].endswith("/roleScopeTags")])

    def test_names_become_ids_and_the_preview_agrees(self):
        g = Graph()
        project = self.project(["berlin", "3"])
        plan = publish_plan(project, g)
        self.assertEqual([(m["label"], m["before"], m["after"]) for m in plan.metadata],
                         [("Scope tags", "Default", "Berlin, Paris")])
        self.assertIn("  Scope tags: 'Default' -> 'Berlin, Paris'", render(plan))
        workflow.publish_project(project, g)
        self.assertEqual(g.patched()[0]["roleScopeTagIds"], ["2", "3"])
        g.app["roleScopeTagIds"] = ["3", "2"]                           # same tags in another order: no change
        self.assertEqual(publish_plan(project, g).metadata, [])

    def test_default_equals_no_tag(self):
        self.assertEqual(publish_plan(self.project(["0"]), Graph(app(roleScopeTagIds=[]))).metadata, [])

    def test_unknown_tags_stop_the_publish_before_anything_changes(self):
        for tag in ("Rome", "99"):
            g = Graph()
            project = self.project([tag])
            self.assertIn(tag, publish_plan(project, g).errors[0])
            with self.assertRaisesRegex(PackagingError, "nothing was changed in Intune"):
                workflow.publish_project(project, g)
            self.assertEqual(g.patched(), [])
            shutil.rmtree(project.base_dir)

    def test_without_the_permission_ids_work_and_names_do_not(self):
        g = Graph(tags=None)
        project = self.project(["2"])
        plan = publish_plan(project, g)
        self.assertEqual((plan.errors, plan.metadata[0]["after"]), ([], "id 2"))
        self.assertTrue([w for w in plan.warnings if "scope tag id 2 could not be checked" in w])
        result = workflow.publish_project(project, g)
        self.assertTrue([w for w in result.warnings if "scope tag id 2 could not be checked" in w])
        self.assertFalse([w for w in publish_plan(project, Graph()).warnings if "scope tag" in w])
        self.assertEqual(g.patched()[0]["roleScopeTagIds"], ["2"])
        data = read_recipe(project.base_dir)
        data["intune"]["scopeTags"] = ["Berlin"]
        save_recipe(project.base_dir, data)
        self.assertIn("DeviceManagementRBAC.Read.All", publish_plan(load_project(project.base_dir), g).errors[0])

    def test_import_keeps_tags(self):
        g = Graph(app(roleScopeTagIds=["0", "2"]))
        snap, project = self.imported(g)
        self.assertEqual((snap.scope_tags, project.intune.scope_tags), (["0", "2"], ["0", "2"]))
        self.assertNotIn("# scopeTags", project.recipe.read_text())
        self.assertEqual(publish_plan(project, g).metadata, [])
        snap, project = self.imported(Graph(), folder="plain")          # only Default: not worth a key
        self.assertEqual(project.intune.scope_tags, [])
        self.assertIn("# scopeTags", project.recipe.read_text())

    def test_a_new_app_is_created_with_them(self):
        from macpackager.builder import BuildResult
        from macpackager.intune import macos
        project = self.project(["Berlin"])
        project.intune.app_id = None
        pkg = self.tmp / "a.pkg"
        pkg.write_bytes(b"x")
        g, bodies = Graph(), []
        g.post = lambda path, body: bodies.append(body) or {"id": "new"}
        with mock.patch.object(macos, "upload_content", return_value="1"):
            macos.publish(g, project.intune, BuildResult(pkg, "1.0", [], "com.x.demo"))
        self.assertEqual(bodies[0]["roleScopeTagIds"], ["2"])


class DeleteTest(Base):
    def test_the_app_goes_and_the_project_stays(self):
        _snap, project = self.imported()
        save_state(project, fingerprint="f", history=[{"pkg": "a.pkg", "size": 1, "content_version": "6"}])
        g = Graph()
        r = workflow.delete_from_intune(project, g, APP)
        self.assertEqual(r, {"app_id": APP, "name": "Rectangle", "existed": True})
        self.assertEqual([c for c in g.calls if c[0] == "DELETE"], [("DELETE", f"{content.APPS}/{APP}")])
        after = load_project(project.base_dir)
        self.assertIsNone(after.intune.app_id)
        self.assertEqual(len(after.intune.assignments), 3)
        self.assertEqual(set(load_state(after)), {"history"})
        self.assertEqual(len(upload_history(after)), 1)
        self.assertEqual(publish_plan(after, g).action, "create")

    def test_an_app_that_is_gone_is_only_unlinked(self):
        _snap, project = self.imported()
        g = Graph(gone=True)
        self.assertFalse(workflow.delete_from_intune(project, g, APP)["existed"])
        self.assertFalse([c for c in g.calls if c[0] == "DELETE"])
        self.assertIsNone(load_project(project.base_dir).intune.app_id)

    def test_refusals_change_nothing(self):
        _snap, project = self.imported()
        before = (project.recipe.read_text(), load_state(project))
        other = Graph(app(**{"@odata.type": "#microsoft.graph.win32LobApp"}))
        failing = Graph()
        failing.delete = mock.Mock(side_effect=failing._err(403))
        for g, app_id in ((Graph(), "another-id"), (other, APP), (failing, APP)):
            with self.assertRaises(PackagingError):
                workflow.delete_from_intune(project, g, app_id)
            self.assertFalse([c for c in g.calls if c[0] == "DELETE"])
            self.assertEqual((project.recipe.read_text(), load_state(project)), before)

    def test_graph_client_sends_delete(self):
        client = GraphClient(lambda: "t")
        client.session = mock.Mock()
        client.session.request.return_value = mock.Mock(status_code=204, ok=True, content=b"")
        self.assertIsNone(client.delete("/x"))
        self.assertEqual(client.session.request.call_args.args[0], "DELETE")


class ApiTest(WebBase):
    def test_delete_job_and_scope_tags(self):
        make_project(self.tmp / "projects", "demo", app_id=APP)
        g, ctx = Graph(), self.app.state.ctx
        self.assertEqual(self.client.get("/api/scope-tags").status_code, 401)          # signed out
        url = "/api/macos/projects/demo/delete"
        with mock.patch.object(ctx.auth, "graph", return_value=g):
            self.assertEqual([t["displayName"] for t in self.client.get("/api/scope-tags").json()["tags"]],
                             ["Berlin", "Default", "Paris"])
            self.assertEqual(self.client.get("/api/macos/projects/demo/intune").json()["roleScopeTagIds"], ["0"])
            self.assertEqual(self.client.post(url, headers=H, json={}).status_code, 422)
            self.assertEqual(self.client.post(url, headers=H, json={"app_id": "other"}).status_code, 409)
            self.assertFalse(g.gone)
            job = self.client.post(url, headers=H, json={"app_id": APP}).json()
            events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
            self.assertEqual((events[-2][1]["status"], events[-2][1]["result"]["name"]), ("succeeded", "Rectangle"))
            g.tags = None
            r = self.client.get("/api/scope-tags").json()
        self.assertEqual(r["tags"], [])
        self.assertIn("DeviceManagementRBAC.Read.All", r["error"])
        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual((d["status"], d["app_id"]), ("new", None))


class PageTest(unittest.TestCase):
    DETAIL = VIEW_DETAIL

    def test_recipe_round_trip(self):
        for value in (["2", "Berlin"], [], None):
            recipe = {"name": "a", "source": "b", "identifier": "c.d", "intune": {"publisher": "X", "scopeTags": value}}
            self.assertEqual(js_recipe(self, recipe)["intune"], recipe["intune"], value)
        self.assertNotIn("scopeTags", js_recipe(self, recipe | {"intune": {"publisher": "X"}})["intune"])
        recipe["intune"]["scopeTags"] = ["2"]
        self.assertNotIn("scopeTags", js_recipe(self, recipe, "draft.intune.scopeTags = [];")["intune"])

    def test_tag_editor(self):
        r = js_view(self, """
  const other = api.get;
  api.get = async (url) => url === "/api/scope-tags" ? { tags: [{ id: "2", displayName: "Berlin" }], error: null } : other(url);
  await view.loadScopeTags();
  view.draft = macosDraftFromRecipe(view.detail.recipe);
  for (const t of ["berlin", "Berlin", " ", "7", "Rome"]) { view.tagInput = t; view.addTag(); }
  const tags = [...view.draft.intune.scopeTags];
  view.removeTag("7");
  return { tags, left: view.draft.intune.scopeTags, labels: tags.map((t) => view.tagLabel(t)), input: view.tagInput };
""")
        self.assertEqual(r, {"tags": ["2", "7", "Rome"], "left": ["2", "Rome"], "labels": ["Berlin", "id 7", "Rome"], "input": ""})

    def test_delete_asks_first(self):
        r = js_view(self, """
  view.detail.app_id = "a1";
  let answer = { displayName: "Live name", isAssigned: true };
  const other = api.get;
  api.get = async (url) => { if (!url.endsWith("/intune")) return other(url); if (answer instanceof Error) throw answer; return answer; };
  const deletes = () => posts.filter((p) => p[0].endsWith("/delete"));
  await view.askDelete();
  const asked = [view.deleteView.name, view.deleteView.gone, deletes().length];
  view.deleteView = null;
  await view.confirmDelete();
  const cancelled = deletes().length;
  answer = Object.assign(new Error("gone"), { status: 404 });
  await view.askDelete();
  const gone = [view.deleteView.name, view.deleteView.gone];
  view.deleteView = null;
  answer = Object.assign(new Error("no connection"), { status: 502 });
  await view.askDelete();
  const failed = view.deleteView;
  answer = { displayName: "Live name" };
  await view.askDelete();
  await view.confirmDelete();
  return { asked, cancelled, gone, failed, deletes: deletes(), toasts: toasts(), busy: view.deletePreparing };
""")
        self.assertEqual(r, {"asked": ["Live name", False, 0], "cancelled": 0, "gone": ["Demo", True], "failed": None,
                             "deletes": [["/api/macos/projects/demo/delete", {"app_id": "a1"}]],
                             "toasts": [["err", "Delete can't be prepared: no connection"]], "busy": False})


if __name__ == "__main__":
    unittest.main()
