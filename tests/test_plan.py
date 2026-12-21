"""The publish preview (plan.py): what a Publish would do, against a pretend Intune."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, workflow  # noqa: E402
from macpackager.builder import BuildResult  # noqa: E402
from macpackager.intune import content  # noqa: E402
from macpackager.plan import publish_plan, removals, render  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.recipe_io import read_recipe, save_recipe  # noqa: E402
from macpackager.sources import BundleInfo  # noqa: E402
from macpackager.state import load_state, save_contents, save_state  # noqa: E402

try:        # `unittest discover -s tests` and `unittest tests.test_plan` name the modules differently
    from test_import import APP, G1, G2, G3, POST, Base, FakeGraph, app, assignment, b64
    from test_web import H, WebBase, make_project
except ImportError:
    from tests.test_import import APP, G1, G2, G3, POST, Base, FakeGraph, app, assignment, b64
    from tests.test_web import H, WebBase, make_project


class Graph(FakeGraph):
    """Also answers a lookup by group name (no group has the name)."""

    def get(self, path, headers=None):
        if path.startswith("/groups?$filter="):
            return {"value": []}
        return super().get(path, headers)


def rows(plan):
    return [(a["change"], a["intent"], a["name"] or a["target"], a["exclude"]) for a in plan.assignments]


class PlanTest(Base):
    def project(self, graph=None, edit=None, folder="rectangle"):
        """Rectangle imported from the pretend Intune; `edit(recipe)` changes its recipe."""
        _snap, project = self.imported(graph or Graph(), folder=folder)
        if edit:
            data = read_recipe(project.base_dir)
            edit(data)
            save_recipe(project.base_dir, data)
        return load_project(project.base_dir)

    def test_an_unchanged_import_changes_nothing(self):
        graph = Graph()
        plan = publish_plan(self.project(graph), graph)
        self.assertEqual((plan.action, plan.reason, plan.installer_missing), ("metadata", "the installer file is missing", True))
        self.assertEqual((plan.app_id, plan.display_name, plan.version_in_intune, plan.version_new),
                         (APP, "Rectangle", "2.0.5", None))
        self.assertEqual((plan.compared, plan.metadata, plan.errors), (True, [], []))
        self.assertEqual(plan.live["content_version"], "6")
        self.assertEqual(plan.assignment_mode, "replace")
        self.assertEqual(rows(plan), [("keep", "required", "Mac - Pilot", False), ("keep", "available", "All users", False),
                                      ("keep", "required", "Mac - Kiosk", True)])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn("installer not found", plan.warnings[0])
        self.assertEqual(graph.sent(), [])                  # looking changes nothing

    def test_changed_details_and_assignments(self):
        def edit(r):
            r["intune"]["description"] = "A new description"
            r["intune"]["minimumOS"] = "14.0"
            r["intune"]["ignoreVersionDetection"] = True
            r["intune"]["owner"] = "IT"
            r["intune"]["assignments"] = [{"intent": "required", "group": G1}, {"intent": "required", "group": G3},
                                          {"intent": "uninstall", "group": "allUsers"}]
        graph = Graph(names={G1: "Mac - Pilot", G2: "Mac - Kiosk", G3: "Mac - All"})
        project = self.project(graph, edit)
        (project.base_dir / "scripts" / "intune-post.sh").write_bytes(POST + b"\n# more\n")
        plan = publish_plan(project, graph)
        changed = {m["field"]: (m["change"], m["before"], m["after"]) for m in plan.metadata}
        self.assertEqual(changed, {
            "description": ("changed", "Window manager\nsecond line", "A new description"),
            "owner": ("changed", "", "IT"),
            "minimumSupportedOperatingSystem": ("changed", "13.0", "14.0"),
            "ignoreVersionDetection": ("changed", "on", "ignored (any version counts as installed)"),
            "postInstallScript": ("changed", "", "")})
        self.assertEqual(rows(plan), [
            ("keep", "required", "Mac - Pilot", False), ("add", "required", "Mac - All", False),
            ("add", "uninstall", "All users", False),
            ("remove", "available", "All users", False), ("remove", "required", "Mac - Kiosk", True)])
        self.assertEqual(plan.assignments[1]["summary"], "1 user")
        text = "\n".join(render(plan))
        self.assertIn("  Description: 'Window manager\\nsecond line' -> 'A new description'", text)
        self.assertIn("  + required  Mac - All", text)
        self.assertIn("  - required  Mac - Kiosk (excluded)", text)

    def test_line_endings_are_not_a_change(self):
        graph = Graph(app(description="one\r\ntwo  "))
        plan = publish_plan(self.project(graph, lambda r: r["intune"].update(description="one\ntwo")), graph)
        self.assertEqual(plan.metadata, [])

    def test_a_filter_is_dropped_and_other_targets_go(self):
        graph = Graph(app(assignments=[
            assignment("required", "groupAssignmentTarget", G1, filter_id="f-1", filter_type="include"),
            assignment("availableWithoutEnrollment", "allLicensedUsersAssignmentTarget")]))
        plan = publish_plan(self.project(graph), graph)
        self.assertEqual(rows(plan), [("change", "required", "Mac - Pilot", False),
                                      ("remove", "availableWithoutEnrollment", "All users", False)])
        self.assertIn("assignment filter (include) is dropped", plan.assignments[0]["note"])
        self.assertTrue(any(w.startswith("imported from Intune:") for w in plan.warnings))

    def test_a_recipe_without_assignments_removes_them_all(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].update(assignments=[]))
        plan = publish_plan(project, graph)
        self.assertEqual(plan.assignment_mode, "clear")
        self.assertEqual(rows(plan), [("remove", "required", "Mac - Pilot", False), ("remove", "available", "All users", False),
                                      ("remove", "required", "Mac - Kiosk", True)])
        self.assertTrue(any("Publish removes all 3 of the app in Intune" in w for w in plan.warnings), plan.warnings)
        self.assertIn("so all of the app's are removed:", "\n".join(render(plan)))
        self.assertIn("removes any the app has", publish_plan(project, None).warnings[-1])     # signed out: said blind
        graph.calls.clear()
        lines = []
        workflow.publish_project(project, graph, progress=lines.append)         # and that is what happens
        self.assertEqual(graph.sent(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
        self.assertEqual(graph.calls[-1][2], {"mobileAppAssignments": []})
        self.assertIn("warning: removed all 3 assignment(s) of the app: the recipe has none", lines)

        # nothing there to remove: nothing is sent, and nothing is said
        bare = Graph(app(assignments=[]))
        project = self.project(bare, folder="bare")
        plan = publish_plan(project, bare)
        self.assertEqual((plan.assignment_mode, plan.assignments), ("none", []))
        self.assertFalse(any("no assignments" in w for w in plan.warnings), plan.warnings)
        workflow.publish_project(project, bare, progress=lambda m: None)
        self.assertEqual(bare.sent(), [f"PATCH /{APP}"])

    def test_a_script_that_left_the_recipe_is_removed_from_the_app(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].pop("preInstallScript"))
        plan = publish_plan(project, graph)
        self.assertEqual([(m["field"], m["change"]) for m in plan.metadata], [("preInstallScript", "removed")])
        self.assertIn("Publish removes it from the app in Intune", plan.metadata[0]["note"])
        workflow.publish_project(project, graph, progress=lambda m: None)
        patch = [c for c in graph.calls if c[0] == "PATCH"][0][2]
        self.assertIsNone(patch["preInstallScript"])            # null removes it (an empty script would not)
        self.assertTrue(patch["postInstallScript"]["scriptContent"])
        # an app that never had one: null again, which changes nothing, and the preview is quiet
        graph.app["preInstallScript"] = None
        self.assertEqual(publish_plan(project, graph).metadata, [])

    def test_new_script_and_icon(self):
        graph = Graph(app(preInstallScript=None, largeIcon={"type": "image/png", "value": b64(b"another icon")}))
        project = self.project(graph)
        (project.base_dir / "scripts" / "intune-pre.sh").write_text("#!/bin/zsh\n")
        data = read_recipe(project.base_dir)
        data["intune"]["preInstallScript"] = "scripts/intune-pre.sh"
        save_recipe(project.base_dir, data)
        plan = publish_plan(load_project(project.base_dir), graph)
        self.assertEqual([(m["field"], m["change"]) for m in plan.metadata], [("preInstallScript", "added")])
        graph.app["largeIcon"]["value"] = b64(b"changed in the portal")
        plan = publish_plan(load_project(project.base_dir), graph)
        self.assertEqual([(m["field"], m["change"]) for m in plan.metadata],
                         [("preInstallScript", "added"), ("largeIcon", "changed")])

    def test_signed_out_only_the_project_speaks(self):
        plan = publish_plan(self.project(), None)
        self.assertEqual((plan.action, plan.compared, plan.compare_note, plan.metadata, plan.live),
                         ("metadata", False, "not signed in", [], None))
        self.assertEqual(plan.assignment_mode, "unknown")
        self.assertEqual(rows(plan), [(None, "required", G1, False), (None, "available", "All users", False),
                                      (None, "required", G2, True)])
        self.assertIn("replace whatever the app has", "\n".join(render(plan)))

    def test_groups_that_do_not_resolve(self):
        def edit(r):
            r["intune"]["assignments"] = [{"intent": "required", "group": "Nobody"}, {"intent": "required", "group": G3}]
        graph = Graph()
        plan = publish_plan(self.project(graph, edit), graph)
        self.assertEqual(len(plan.errors), 2)
        self.assertIn("no group is named 'Nobody'", plan.errors[0])
        self.assertEqual([(a["change"], a["level"]) for a in plan.assignments[:2]], [("add", "error"), ("add", "error")])
        self.assertEqual([r[0] for r in rows(plan)][2:], ["remove", "remove", "remove"])

    def test_an_app_that_is_gone(self):
        graph = Graph()
        project = self.project(graph)
        graph.app = app(id=APP.replace("3f", "4a"))
        plan = publish_plan(project, graph)
        self.assertEqual((plan.compared, plan.assignment_mode), (False, "unknown"))
        self.assertIn(f"no app with the id {APP} in Intune", plan.errors[0])
        self.assertIn("clear the Intune app id", plan.errors[0])

    def test_a_package_replaced_from_somewhere_else(self):
        graph = Graph(app(committedContentVersion="9", primaryBundleVersion="2.0.7"))
        project = self.project(Graph())
        plan = publish_plan(project, graph)
        self.assertTrue(any("content version 9, 2.0.7" in w and "replaced from somewhere else. Publish leaves it" in w
                            for w in plan.warnings), plan.warnings)

    def test_upload_after_the_installer_was_put_in_place(self):
        graph = Graph()
        project = self.project(graph)
        self.assertTrue(publish_plan(project, graph, force_upload=True).errors[0].startswith("installer not found"))
        project.source.write_bytes(b"the vendor pkg")
        plan = publish_plan(project, graph)
        self.assertEqual((plan.action, plan.reason, plan.version_in_intune, plan.version_new, plan.errors),
                         ("upload", "nothing was uploaded from this project since the import", "2.0.5", None, []))
        self.assertIn("version 2.0.5 -> (read from the installer)", "\n".join(render(plan)))
        save_contents(project, {"kind": "pkg", "inner": "Rectangle-2.0.5.pkg", "pkg_version": "1",
                                "items": [{"path": "/Applications/Rectangle.app", "bundle_id": "x", "version": "2.0.6"}]})
        self.assertEqual(publish_plan(project, graph).version_new, "2.0.6")

        # the preview and the publish agree: upload now, metadata only afterwards, upload again when forced
        pkg = self.tmp / "out.pkg"
        pkg.write_bytes(b"x" * 1000)
        built = BuildResult(pkg, "2.0.6", [BundleInfo("com.knollsoft.Rectangle", "2.0.6", "/Applications/Rectangle.app")],
                            "com.contoso.pkg.rectangle")
        with mock.patch.object(workflow, "build", return_value=built), \
                mock.patch.object(content.time, "sleep", lambda s: None), \
                mock.patch.object(content.requests, "put", return_value=SimpleNamespace(ok=True)):
            self.assertTrue(workflow.publish_project(project, graph, progress=lambda m: None).uploaded)
            project = load_project(project.base_dir)
            plan = publish_plan(project, graph)
            self.assertEqual((plan.action, plan.reason, plan.version_in_intune),
                             ("metadata", "the package is unchanged since the last upload", "2.0.6"))
            self.assertFalse(workflow.publish_project(project, graph, progress=lambda m: None).uploaded)
            self.assertEqual(publish_plan(project, graph, force_upload=True).reason, "Force upload is on")
            project.source.write_bytes(b"the next vendor pkg")
            self.assertEqual(publish_plan(project, graph).reason, "the package inputs changed since the last upload")
            save_state(project, app_id="another")
            self.assertEqual(publish_plan(project, graph).reason, "no upload is on record for this app")

    def test_a_new_app(self):
        project = self.project(None, lambda r: r["intune"].pop("appId"))
        plan = publish_plan(project, Graph())
        self.assertEqual((plan.action, plan.errors[0][:19]), ("create", "installer not found"))
        project.source.write_bytes(b"pkg")
        graph = Graph()
        plan = publish_plan(project, graph)
        self.assertEqual((plan.action, plan.reason, plan.app_id, plan.compared, plan.errors),
                         ("create", "the recipe has no appId yet", None, False, []))
        self.assertEqual((plan.assignment_mode, [r[0] for r in rows(plan)]), ("new", ["add", "add", "add"]))
        self.assertIn("publish would: create a NEW app in Intune", render(plan)[0])


class PlanCliTest(Base):
    def test_dry_run(self):
        graph = Graph()
        _snap, project = self.imported(graph)
        out = io.StringIO()
        with mock.patch.object(cli, "_graph", return_value=graph), mock.patch.object(cli.logging, "basicConfig"), \
                redirect_stdout(out):
            code = cli.main(["publish", str(project.base_dir), "--dry-run"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("publish would: update metadata and assignments of 'Rectangle' (no upload)", out.getvalue())
        self.assertIn("  = required  Mac - Kiosk (excluded)", out.getvalue())
        self.assertIn("nothing was changed (--dry-run)", out.getvalue())
        self.assertEqual(graph.sent(), [])
        self.assertIsNone(load_state(project).get("updated"))
        with mock.patch.object(cli, "_graph", return_value=graph), mock.patch.object(cli.logging, "basicConfig"), \
                redirect_stdout(io.StringIO()), self.assertLogs("macpackager", "ERROR"):
            self.assertEqual(cli.main(["publish", str(project.base_dir), "--dry-run", "--force-upload"]), 1)


class RemovalsCliTest(Base):
    """The command line shows no preview, so it asks before a publish takes something away."""

    def project(self, graph, edit):
        _snap, project = self.imported(graph)
        data = read_recipe(project.base_dir)
        edit(data)
        save_recipe(project.base_dir, data)
        return load_project(project.base_dir)

    def run_cli(self, graph, argv, tty=True, answer=None):
        """(exit code, output, times asked)"""
        out = io.StringIO()
        ask = mock.Mock(side_effect=EOFError) if answer is None else mock.Mock(return_value=answer)
        with mock.patch.object(cli, "_graph", return_value=graph), mock.patch.object(cli.logging, "basicConfig"), \
                mock.patch.object(cli.sys, "stdin", SimpleNamespace(isatty=lambda: tty)), \
                mock.patch("builtins.input", ask), mock.patch.object(cli.log, "error"), redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue(), ask.call_count

    def test_what_a_publish_would_take_away(self):
        graph = Graph()
        self.assertEqual(removals(self.imported(graph, folder="same")[1], graph), [])
        project = self.project(graph, lambda r: (r["intune"].update(assignments=[]), r["intune"].pop("preInstallScript")))
        self.assertEqual(removals(project, graph), ["the Intune pre-install script",
                                                    "all 3 assignments: the app is then deployed to nobody"])
        self.assertEqual(graph.sent(), [])
        one = Graph(app(assignments=[assignment("required", "groupAssignmentTarget", G1)]))
        self.assertEqual(removals(project, one)[-1], "all 1 assignment: the app is then deployed to nobody")
        self.assertEqual(removals(project, Graph(app(assignments=[], preInstallScript=None))), [])

    def test_no_assignments_in_the_recipe_is_asked_about(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].update(assignments=[]))
        argv = ["publish", str(project.base_dir)]
        for answer in ("", "n", None):                              # Enter, no, and the input closed
            code, out, asked = self.run_cli(graph, argv, answer=answer)
            self.assertEqual((code, asked, graph.sent()), (1, 1, []), out)
        self.assertIn("this removes from 'Rectangle' in Intune", out)
        self.assertIn("  - all 3 assignments: the app is then deployed to nobody", out)
        code, out, asked = self.run_cli(graph, argv, answer="y")
        self.assertEqual((code, asked), (0, 1), out)
        self.assertEqual(graph.sent(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
        self.assertEqual(graph.calls[-1][2], {"mobileAppAssignments": []})

    def test_without_a_terminal_it_is_refused_unless_yes(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].pop("postInstallScript"))
        argv = ["publish", str(project.base_dir)]
        code, out, asked = self.run_cli(graph, argv, tty=False, answer="y")
        self.assertEqual((code, asked, graph.sent()), (1, 0, []), out)
        self.assertIn("  - the Intune post-install script", out)
        code, out, asked = self.run_cli(graph, argv + ["--yes"], tty=False)
        self.assertEqual((code, asked), (0, 0), out)
        self.assertIn("  - the Intune post-install script", out)            # still said
        self.assertIsNone([c for c in graph.calls if c[0] == "PATCH"][0][2]["postInstallScript"])

    def test_nothing_to_remove_is_not_asked_about(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].update(
            description="changed", assignments=[{"intent": "required", "group": G1}]))   # two assignments go: not asked
        code, out, asked = self.run_cli(graph, ["publish", str(project.base_dir)], tty=False)
        self.assertEqual((code, asked), (0, 0), out)
        self.assertNotIn("this removes", out)
        self.assertEqual(graph.sent(), [f"PATCH /{APP}", f"POST /{APP}/assign"])

    def test_an_app_that_is_gone_stops_it(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].update(appId="00000000-0000-0000-0000-00000000dead"))
        code, _out, asked = self.run_cli(graph, ["publish", str(project.base_dir)])
        self.assertEqual((code, asked, graph.sent()), (1, 0, []))

    def test_upload_asks_too(self):
        graph = Graph()
        project = self.project(graph, lambda r: r["intune"].update(assignments=[]))
        pkg = self.tmp / "old.pkg"
        pkg.write_bytes(b"pkg")
        with mock.patch.object(cli, "open_source") as opened:
            code, out, asked = self.run_cli(graph, ["upload", str(project.base_dir), str(pkg)], answer="n")
        self.assertEqual((code, asked, graph.sent()), (1, 1, []), out)
        opened.assert_not_called()


class PlanApiTest(WebBase):
    def test_signed_in_and_signed_out(self):
        projects = self.tmp / "projects"
        projects.mkdir()
        make_project(projects, "demo")
        plan = self.client.get("/api/macos/projects/demo/plan").json()
        self.assertEqual((plan["signed_in"], plan["action"], plan["uploads"], plan["compared"], plan["portal_url"]),
                         (False, "create", True, False, None))
        self.assertEqual([(a["change"], a["intent"]) for a in plan["assignments"]], [("add", "required")])

        make_project(projects, "known", app_id=APP)
        graph = Graph(names={G1: "Mac - Pilot", G2: "Mac - Kiosk", "4e8fe112-6d0c-43b4-86fe-fdb8030a37f4": "Mac - Test"})
        with mock.patch.object(self.app.state.ctx.auth, "graph", return_value=graph):
            plan = self.client.get("/api/macos/projects/known/plan?force_upload=true").json()
        self.assertEqual((plan["signed_in"], plan["action"], plan["reason"], plan["compared"]),
                         (True, "upload", "Force upload is on", True))
        self.assertIn(APP, plan["portal_url"])
        self.assertEqual({m["field"] for m in plan["metadata"]} >= {"displayName", "description"}, True)
        self.assertEqual([(a["change"], a["name"]) for a in plan["assignments"]],
                         [("add", "Mac - Test"), ("remove", "Mac - Pilot"), ("remove", "All users"), ("remove", "Mac - Kiosk")])
        self.assertEqual(graph.sent(), [])
        self.assertEqual(self.client.get("/api/macos/projects/nope/plan").status_code, 404)


if __name__ == "__main__":
    unittest.main()
