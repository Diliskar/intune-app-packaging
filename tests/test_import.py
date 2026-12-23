"""Import from Intune: an existing app becomes a project (importer.py), without a network."""
import base64
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, importer, workflow  # noqa: E402
from macpackager.builder import BuildResult  # noqa: E402
from macpackager.intune import content, macos  # noqa: E402
from macpackager.intune.graph import GraphError  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.sources import BundleInfo  # noqa: E402
from macpackager.state import import_warnings, load_state  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

APP = "3f0f2c6f-2d77-4d07-9f2a-09128b965c22"
G1, G2, G3 = (f"{n}0000000-0000-0000-0000-000000000000" for n in "123")
PNG = b"\x89PNG\r\n\x1a\n" + b"icon" * 20
PRE = b"#!/bin/zsh\r\necho pre\n"          # kept byte for byte, also without a final newline
POST = b"#!/bin/zsh\necho post"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def target(kind, group=None, filter_id=None, filter_type="none"):
    t = {"@odata.type": f"#microsoft.graph.{kind}", "deviceAndAppManagementAssignmentFilterId": filter_id,
         "deviceAndAppManagementAssignmentFilterType": filter_type}
    if group:
        t["groupId"] = group
    return t


def assignment(intent, kind, group=None, **kw):
    return {"id": "x", "intent": intent, "settings": None, "source": "direct", "target": target(kind, group, **kw)}


def app(**over) -> dict:
    """An app as GET mobileApps/{id} answers (shape taken from the test tenant, 2026-12-20)."""
    return {
        "@odata.type": "#microsoft.graph.macOSPkgApp", "id": APP,
        "displayName": "Rectangle", "description": "Window manager\nsecond line", "publisher": "Knollsoft",
        "privacyInformationUrl": None, "informationUrl": "https://rectangleapp.com", "owner": "", "developer": "",
        "notes": "", "publishingState": "published", "isAssigned": True, "roleScopeTagIds": ["0"],
        "committedContentVersion": "6", "fileName": "Rectangle-2.0.5.pkg", "size": 4930928,
        "primaryBundleId": "com.knollsoft.Rectangle", "primaryBundleVersion": "2.0.5", "ignoreVersionDetection": False,
        "largeIcon": {"type": "image/png", "value": b64(PNG)},
        "includedApps": [{"bundleId": "com.knollsoft.Rectangle", "bundleVersion": "2.0.5"}],
        "minimumSupportedOperatingSystem": {"v10_15": False, "v11_0": False, "v12_0": False, "v13_0": True,
                                            "v14_0": False, "v15_0": False, "v26_0": False},
        "preInstallScript": {"scriptContent": b64(PRE)}, "postInstallScript": {"scriptContent": b64(POST)},
        "assignments": [assignment("required", "groupAssignmentTarget", G1),
                        assignment("available", "allLicensedUsersAssignmentTarget"),
                        assignment("required", "exclusionGroupAssignmentTarget", G2)],
        **over,
    }


class FakeGraph:
    """Answers for one app; records what a publish sends."""

    def __init__(self, app_data=None, names=None):
        self.app = app_data or app()
        self.names = names if names is not None else {G1: "Mac - Pilot", G2: "Mac - Kiosk"}
        self.calls = []
        self.committed = False
        self.token_provider = lambda: "token"

    def _err(self, status):
        return GraphError(SimpleNamespace(status_code=status, json=lambda: {"error": {"code": "NotFound"}},
                                          request=SimpleNamespace(method="GET"), url="x", text=""))

    def get(self, path, headers=None):
        if "/files/" in path:
            return {"uploadState": "commitFileSuccess" if self.committed else "azureStorageUriRequestSuccess",
                    "azureStorageUri": "https://blob/x?sas=1"}
        if path.startswith("/groups/"):
            gid = path.split("/")[2].split("?")[0]
            if "transitiveMembers" in path:
                return {"value": [{"@odata.type": "#microsoft.graph.user", "id": "u1"}]}
            if gid not in self.names:
                raise self._err(404)
            return {"id": gid, "displayName": self.names[gid], "groupTypes": [], "membershipRule": None}
        if path == f"{content.APPS}/{self.app['id']}":
            return {k: v for k, v in self.app.items() if k != "assignments"}
        raise self._err(404)

    def get_all(self, path):
        if path.endswith("/assignments"):
            return list(self.app["assignments"])
        return [{k: v for k, v in self.app.items() if k not in ("assignments", "largeIcon")}]

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        if path.endswith("/getByIds"):
            return {"value": [{"id": i, "displayName": self.names[i]} for i in body["ids"] if i in self.names]}
        if path.endswith("/contentVersions"):
            return {"id": "7"}
        if path.endswith("/files"):
            self.committed = False
            return {"id": "f1"}
        if path.endswith("/commit"):
            self.committed = True
        return None

    def patch(self, path, body):
        self.calls.append(("PATCH", path, body))

    def sent(self):
        return [f"{c[0]} {c[1].split('mobileApps')[-1]}" for c in self.calls if not c[1].endswith("/getByIds")]


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def imported(self, graph=None, folder="rectangle", **kw):
        snap = importer.load_app(graph or FakeGraph(), APP)
        s = importer.suggest(snap, "com.contoso.pkg")
        return snap, importer.create_project(snap, self.tmp / folder, name=kw.get("name", s["name"]),
                                             identifier=kw.get("identifier", s["identifier"]))


class ReadAppTest(Base):
    def test_everything_a_recipe_holds(self):
        snap = importer.load_app(FakeGraph(), APP)
        self.assertEqual((snap.display_name, snap.publisher, snap.description, snap.minimum_os, snap.version),
                         ("Rectangle", "Knollsoft", "Window manager\nsecond line", "13.0", "2.0.5"))
        self.assertEqual((snap.information_url, snap.privacy_url, snap.developer), ("https://rectangleapp.com", "", ""))
        self.assertEqual((snap.pre_install_script, snap.post_install_script, snap.icon, snap.icon_type),
                         (PRE, POST, PNG, "image/png"))
        self.assertEqual([(a.intent, a.target, a.exclude) for a in snap.assignments],
                         [("required", G1, False), ("available", "allUsers", False), ("required", G2, True)])
        self.assertEqual((snap.content_version, snap.file_name, snap.warnings), ("6", "Rectangle-2.0.5.pkg", []))
        self.assertEqual(snap.group_names, {G1: "Mac - Pilot", G2: "Mac - Kiosk"})

    def test_minimum_os(self):
        self.assertEqual(importer.minimum_os({"v10_15": True, "v13_0": False}), "10.15")
        self.assertEqual(importer.minimum_os({"v26_0": True, "v14_0": True, "v15_0": "yes"}), "14.0")
        self.assertIsNone(importer.minimum_os({"v13_0": False}))
        self.assertIsNone(importer.minimum_os(None))
        for version in ("10.15", "13.0", "26.0"):       # the way back, as publish sends it
            self.assertEqual(importer.minimum_os(macos._min_os(version)), version)

    def test_what_a_recipe_cannot_hold_is_said(self):
        snap = importer.read_app(app(
            committedContentVersion=None, minimumSupportedOperatingSystem={"v13_0": False},
            largeIcon={"type": "image/gif", "value": b64(b"GIF89a")}, preInstallScript={"scriptContent": "%%%"},
            assignments=[
                assignment("required", "groupAssignmentTarget", G1, filter_id="f-1", filter_type="include"),
                assignment("availableWithoutEnrollment", "allLicensedUsersAssignmentTarget"),
                assignment("available", "allDevicesAssignmentTarget"),
                assignment("required", "configurationManagerCollectionAssignmentTarget"),
                assignment("uninstall", "groupAssignmentTarget", G3)]), {G1: "Mac - Pilot"})
        self.assertEqual([(a.intent, a.target) for a in snap.assignments], [("required", G1)])
        self.assertEqual((snap.icon, snap.pre_install_script, snap.minimum_os, snap.content_version),
                         (None, None, "13.0", None))
        text = "\n".join(snap.warnings)
        for part in ("no package in Intune yet", "no minimum macOS version", "preInstallScript could not be read",
                     "icon (image/gif)", "'Mac - Pilot' uses an assignment filter (include)",
                     "All users has the intent 'availableWithoutEnrollment'", "available assignment to All devices",
                     "a target of type configurationManagerCollectionAssignmentTarget",
                     f"group {G3} has the intent 'uninstall'",
                     "the 4 left out would be removed from the app"):
            self.assertIn(part, text)
        self.assertEqual(len(snap.warnings), 10)

    def test_nothing_taken_over_would_remove_them_all(self):
        snap = importer.read_app(app(assignments=[assignment("availableWithoutEnrollment", "groupAssignmentTarget", G1)]))
        self.assertEqual(snap.assignments, [])
        self.assertIn("None of the app's assignments could be taken over", snap.warnings[-1])
        self.assertIn("all 1 would be removed from the app", snap.warnings[-1])
        self.assertIn(f"group {G1}", snap.warnings[0])       # no name known: the id

    def test_group_names_are_optional(self):
        graph = FakeGraph()
        graph.post = mock.Mock(side_effect=graph._err(403))
        snap = importer.load_app(graph, APP)
        self.assertEqual((len(snap.assignments), snap.group_names), (3, {}))

    def test_only_pkg_apps(self):
        with self.assertRaises(PackagingError) as cm:
            macos.get_app(FakeGraph(app(**{"@odata.type": "#microsoft.graph.macOSDmgApp"})), APP)
        self.assertIn("is a macOSDmgApp, not a macOS app (PKG)", str(cm.exception))
        with self.assertRaises(PackagingError) as cm:
            macos.get_app(FakeGraph(), APP.replace("3f", "4a"))
        self.assertIn("no app with the id", str(cm.exception))

    def test_find_app_by_id_or_name(self):
        graph = FakeGraph()
        self.assertEqual(macos.find_app(graph, f" {APP} "), APP)
        self.assertEqual(macos.find_app(graph, "rectangle"), APP)
        with self.assertRaises(PackagingError) as cm:
            macos.find_app(graph, "Firefox")
        self.assertIn("no macOS PKG app named 'Firefox'", str(cm.exception))
        graph.get_all = lambda path: [{"id": "a", "displayName": "Rectangle"}, {"id": "b", "displayName": "Rectangle"}]
        with self.assertRaises(PackagingError) as cm:
            macos.find_app(graph, "Rectangle")
        self.assertIn("2 macOS PKG apps named 'Rectangle'", str(cm.exception))

    def test_suggestions(self):
        s = importer.suggest(importer.read_app(app(displayName=" Google Chrome 131.0.1 ")), "com.contoso.pkg")
        self.assertEqual(s, {"name": "Google Chrome", "folder": "googlechrome", "identifier": "com.contoso.pkg.googlechrome"})
        s = importer.suggest(importer.read_app(app(displayName="")))
        self.assertEqual((s["name"], s["identifier"]), ("com.knollsoft.Rectangle", "com.example.pkg.comknollsoftrectangle"))
        self.assertEqual(importer.installer_placeholder("Rectangle-2.0.5.pkg"), "source/Rectangle-2.0.5.pkg")
        for odd in ("", None, "../../etc/passwd", ".hidden.pkg", "setup.exe"):
            self.assertEqual(importer.installer_placeholder(odd), "source/installer.pkg", odd)
        self.assertEqual(importer.installer_placeholder("a/b/App.dmg"), "source/App.dmg")


class CreateProjectTest(Base):
    def test_project_folder(self):
        snap, project = self.imported()
        d = self.tmp / "rectangle"
        self.assertEqual(sorted(p.relative_to(d).as_posix() for p in d.rglob("*")),
                         [".macpackager-state.json", "files", "files/icon.png", "recipe.yaml", "scripts",
                          "scripts/intune-post.sh", "scripts/intune-pre.sh", "source"])
        self.assertEqual(((d / "scripts/intune-pre.sh").read_bytes(), (d / "scripts/intune-post.sh").read_bytes(),
                          (d / "files/icon.png").read_bytes()), (PRE, POST, PNG))
        self.assertEqual((project.name, project.identifier, project.source, project.intune.app_id),
                         ("Rectangle", "com.contoso.pkg.rectangle", d / "source" / "Rectangle-2.0.5.pkg", APP))
        text = (d / "recipe.yaml").read_text()
        self.assertIn(f"# Imported from Intune on ", text.splitlines()[1])
        self.assertIn(f"Rectangle ({APP})", text.splitlines()[1])
        self.assertIn(f"\n  appId: {APP}\n", text)
        for example in ("# appId:", "# icon:", "# preInstallScript:", "# postInstallScript:"):
            self.assertNotIn(example, text)
        self.assertIn("#  preinstall: scripts/preinstall.sh", text)       # examples for what isn't set stay
        self.assertIn(f'    - intent: required\n      group: "{G2}"\n      exclude: true\n', text)
        state = load_state(project)
        self.assertEqual({k: state.get(k) for k in ("app_id", "content_version", "version", "pkg", "updated", "fingerprint")},
                         {"app_id": APP, "content_version": "6", "version": "2.0.5", "pkg": "Rectangle-2.0.5.pkg",
                          "updated": None, "fingerprint": None})
        self.assertEqual(state["imported"]["warnings"], [])
        self.assertTrue(workflow.uploaded_before(project))

    def test_publishing_unchanged_sends_what_intune_has(self):
        source = app(displayName="Tool: v2 #1 'x' \"y\" {z} ", description="Zeile 1\r\nZeile 2: ünïcode\t– " + "lang " * 1200,
                     publisher="12:30", developer="0x1F", owner="yes", notes="  two\n\nlines  ",
                     privacyInformationUrl="https://example.com/privacy?a=1&b=2", ignoreVersionDetection=True,
                     minimumSupportedOperatingSystem={"v10_15": True, "v13_0": False},
                     largeIcon={"type": "image/jpeg", "value": b64(b"\xff\xd8\xffjpeg")})
        graph = FakeGraph(source)
        _snap, project = self.imported(graph, name="Tool")
        project = load_project(project.base_dir)
        body = macos.metadata_body(project.intune)
        for key in ("displayName", "description", "publisher", "developer", "owner", "notes", "informationUrl",
                    "privacyInformationUrl", "ignoreVersionDetection"):
            self.assertEqual(body[key], source[key], key)
        self.assertEqual([k for k, v in body["minimumSupportedOperatingSystem"].items() if v is True], ["v10_15"])
        self.assertEqual((body["preInstallScript"]["scriptContent"], body["postInstallScript"]["scriptContent"]),
                         (b64(PRE), b64(POST)))
        self.assertEqual(body["largeIcon"], {"@odata.type": "#microsoft.graph.mimeContent", **source["largeIcon"]})
        self.assertEqual(project.intune.icon.name, "icon.jpg")
        sent = content.assignment_body(graph, project.intune.assignments)["mobileAppAssignments"]
        self.assertEqual([(a["intent"], a["target"]["@odata.type"], a["target"].get("groupId")) for a in sent],
                         [(a["intent"], a["target"]["@odata.type"], a["target"].get("groupId")) for a in source["assignments"]])

    def test_bare_app(self):
        graph = FakeGraph(app(largeIcon=None, preInstallScript=None, postInstallScript=None, assignments=[],
                              informationUrl=None, description="", fileName=None))
        _snap, project = self.imported(graph)
        s = project.intune
        self.assertEqual((s.icon, s.pre_install_script, s.post_install_script, s.assignments, s.information_url),
                         (None, None, None, [], ""))
        self.assertEqual(project.source.name, "installer.pkg")
        text = (project.base_dir / "recipe.yaml").read_text()
        self.assertIn("# icon: files/icon.png", text)
        self.assertIn("  assignments:\n  #  - intent: required", text)      # still valid for uncommenting
        self.assertFalse((project.base_dir / "files" / "icon.png").exists())

    def test_nothing_is_overwritten_and_nothing_left_behind(self):
        snap = importer.load_app(FakeGraph(), APP)
        with self.assertRaises(PackagingError):         # invalid identifier: the new folder is gone again
            importer.create_project(snap, self.tmp / "new", name="Rectangle", identifier="nodots")
        self.assertFalse((self.tmp / "new").exists())

        mine = self.tmp / "mine"
        (mine / "scripts").mkdir(parents=True)
        (mine / "notes.txt").write_text("keep")
        with self.assertRaises(PackagingError):
            importer.create_project(snap, mine, name="Rectangle", identifier="nodots")
        self.assertEqual(sorted(p.name for p in mine.rglob("*") if p.is_file()), ["notes.txt"])

        (mine / "scripts" / "intune-pre.sh").write_text("my own")
        with self.assertRaises(PackagingError) as cm:
            importer.create_project(snap, mine, name="Rectangle", identifier="com.x.pkg.rectangle")
        self.assertIn("intune-pre.sh already exists", str(cm.exception))
        self.assertEqual((mine / "scripts" / "intune-pre.sh").read_text(), "my own")
        self.assertFalse((mine / "recipe.yaml").exists())

        self.imported()
        with self.assertRaises(PackagingError) as cm:
            self.imported()
        self.assertIn("recipe.yaml already exists", str(cm.exception))


@mock.patch.object(content.time, "sleep", lambda s: None)
@mock.patch.object(content.requests, "put", return_value=SimpleNamespace(ok=True))
class PublishImportedTest(Base):
    def test_without_the_installer_metadata_and_assignments(self, _put):
        graph = FakeGraph(app(assignments=[
            assignment("required", "groupAssignmentTarget", G1, filter_id="f-1", filter_type="exclude"),
            assignment("available", "allLicensedUsersAssignmentTarget")]))
        _snap, project = self.imported(graph)
        project = load_project(project.base_dir)
        self.assertEqual(len(import_warnings(project)), 1)
        with self.assertRaises(PackagingError) as cm:
            workflow.build_project(project, progress=lambda m: None)
        self.assertIn("installer not found", str(cm.exception))
        with self.assertRaises(PackagingError):
            workflow.publish_project(project, graph, progress=lambda m: None, force_upload=True)
        self.assertEqual(graph.sent(), [])

        lines = []
        res = workflow.publish_project(project, graph, progress=lines.append)
        self.assertEqual(graph.sent(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
        self.assertEqual((res.app_id, res.created, res.uploaded, res.version, res.content_version),
                         (APP, False, False, "2.0.5", "6"))
        self.assertEqual(len(res.warnings), 2)
        self.assertTrue(res.warnings[0].startswith("imported from Intune: the required assignment to 'Mac - Pilot' "
                                                   "uses an assignment filter (exclude)"), res.warnings)
        self.assertIn("installer not found", res.warnings[1])
        self.assertTrue(any(line.startswith("warning: imported from Intune:") for line in lines), lines)
        # said once: after a publish from this project, the recipe is what counts
        self.assertEqual(import_warnings(project), [])
        res = workflow.publish_project(project, graph, progress=lambda m: None)
        self.assertEqual(len(res.warnings), 1)

    def test_with_an_installer_a_new_version_of_the_same_app(self, _put):
        graph = FakeGraph()
        _snap, project = self.imported(graph)
        project.source.write_bytes(b"the vendor pkg")
        project = load_project(project.base_dir)
        self.assertTrue(workflow.needs_upload(project))
        pkg = self.tmp / "out.pkg"
        pkg.write_bytes(b"x" * 1000)
        built = BuildResult(pkg, "2.0.6", [BundleInfo("com.knollsoft.Rectangle", "2.0.6", "/Applications/Rectangle.app")],
                            "com.contoso.pkg.rectangle")
        with mock.patch.object(workflow, "build", return_value=built):
            res = workflow.publish_project(project, graph, progress=lambda m: None)
            self.assertEqual((res.app_id, res.created, res.uploaded, res.version, res.content_version),
                             (APP, False, True, "2.0.6", "7"))
            sent = graph.sent()
            self.assertEqual(sent[0], f"POST /{APP}/microsoft.graph.macOSPkgApp/contentVersions")
            self.assertEqual(sent[-2:], [f"PATCH /{APP}", f"POST /{APP}/assign"])
            self.assertFalse(any(s == "POST " for s in sent))        # no second app
            state = load_state(project)
            self.assertEqual((state["version"], state["content_version"], bool(state["fingerprint"])), ("2.0.6", "7", True))
            graph.calls.clear()
            res = workflow.publish_project(load_project(project.base_dir), graph, progress=lambda m: None)
            self.assertEqual((res.uploaded, graph.sent()), (False, [f"PATCH /{APP}", f"POST /{APP}/assign"]))


class CliTest(Base):
    def run_cli(self, *argv, graph=None):
        out = io.StringIO()
        with mock.patch.object(cli, "_graph", return_value=graph or FakeGraph()), \
                mock.patch.object(cli, "load_config", return_value=SimpleNamespace(identifier_prefix="com.contoso.pkg")), \
                mock.patch.object(cli.logging, "basicConfig"), redirect_stdout(out):   # leave the test run's logging alone
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_import(self):
        d = self.tmp / "rect"
        code, out = self.run_cli("import", "Rectangle", str(d))
        self.assertEqual(code, 0, out)
        self.assertIn(f"app:        Rectangle 2.0.5 ({APP})", out)
        self.assertIn("taken over: metadata, 3 assignment(s), Intune pre-install script, Intune post-install script, icon", out)
        self.assertIn(str(d / "source" / "Rectangle-2.0.5.pkg"), out)
        project = load_project(d)
        self.assertEqual((project.identifier, project.intune.app_id), ("com.contoso.pkg.rectangle", APP))
        with self.assertLogs("macpackager", "ERROR") as logs:
            code, _ = self.run_cli("import", APP, str(d))
        self.assertEqual(code, 1)
        self.assertIn("already exists", logs.output[0])

    def test_names_and_warnings(self):
        graph = FakeGraph(app(assignments=[assignment("availableWithoutEnrollment", "allLicensedUsersAssignmentTarget")]))
        code, out = self.run_cli("import", APP, str(self.tmp / "p"), "--name", "Rect", "--identifier", "org.x.rect",
                                 graph=graph)
        self.assertEqual(code, 0, out)
        self.assertIn("warning:    the assignment to All users has the intent 'availableWithoutEnrollment'", out)
        project = load_project(self.tmp / "p")
        self.assertEqual((project.name, project.identifier, project.intune.display_name), ("Rect", "org.x.rect", "Rectangle"))
        self.assertEqual(json.loads((self.tmp / "p" / ".macpackager-state.json").read_text())["imported"]["warnings"],
                         graph and importer.load_app(graph, APP).warnings)


try:        # `unittest discover -s tests` and `unittest tests.test_import` name the modules differently
    from test_web import H, WebBase, sse_events
except ImportError:
    from tests.test_web import H, WebBase, sse_events


class ImportApiTest(WebBase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.graph = FakeGraph()
        patcher = mock.patch.object(self.app.state.ctx.auth, "graph", return_value=self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)

    def do_import(self, folder="rectangle", **over):
        return self.client.post("/api/macos/import", headers=H, json={
            "app_id": APP, "folder": folder, "name": "Rectangle", "identifier": "com.contoso.pkg.rectangle", **over})

    def test_needs_a_sign_in(self):
        mock.patch.stopall()
        for r in (self.client.get("/api/macos/apps"), self.client.get(f"/api/macos/apps/{APP}"), self.do_import()):
            self.assertEqual((r.status_code, r.json()["code"]), (401, "not_signed_in"))
        self.assertFalse(self.projects.exists())

    def test_list_and_preview(self):
        apps = self.client.get("/api/macos/apps").json()
        self.assertEqual([(a["id"], a["displayName"], a["primaryBundleVersion"], a["fileName"], a["project"]) for a in apps],
                         [(APP, "Rectangle", "2.0.5", "Rectangle-2.0.5.pkg", None)])
        p = self.client.get(f"/api/macos/apps/{APP}").json()
        self.assertEqual((p["displayName"], p["primaryBundleVersion"], p["minimumOS"], p["has_package"], p["project"]),
                         ("Rectangle", "2.0.5", "13.0", True, None))
        self.assertEqual(p["suggested"], {"name": "Rectangle", "folder": "rectangle", "identifier": "com.example.pkg.rectangle"})
        self.assertEqual((p["scripts"], p["source"], p["warnings"]),
                         ({"pre": True, "post": True}, "source/Rectangle-2.0.5.pkg", []))
        self.assertEqual(p["icon"], "data:image/png;base64," + b64(PNG))
        self.assertEqual(p["assignments"], [
            {"intent": "required", "group": G1, "exclude": False, "name": "Mac - Pilot"},
            {"intent": "available", "group": "allUsers", "exclude": False, "name": None},
            {"intent": "required", "group": G2, "exclude": True, "name": "Mac - Kiosk"}])
        self.assertNotIn("scriptContent", json.dumps(p))
        self.assertEqual(self.client.get("/api/macos/apps/Rectangle").status_code, 400)
        r = self.client.get(f"/api/macos/apps/{APP.replace('3f', '4a')}")
        self.assertEqual(r.status_code, 400)
        self.assertIn("no app with the id", r.json()["detail"])
        self.assertFalse(self.projects.exists())        # looking changes nothing

    def test_import_makes_a_project(self):
        r = self.do_import()
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["name"], d["app_id"], d["status"], d["error"]), ("rectangle", APP, "nosource", None))
        self.assertTrue(d["message"].startswith("Imported from Intune, where package 2.0.5 is."), d["message"])
        self.assertEqual((d["source"]["exists"], d["source"]["rel"], d["has_icon"], d["import_warnings"]),
                         (False, "source/Rectangle-2.0.5.pkg", True, []))
        self.assertEqual((d["scripts"]["intune_pre"]["rel"], d["scripts"]["intune_post"]["rel"]),
                         ("scripts/intune-pre.sh", "scripts/intune-post.sh"))
        self.assertEqual(len(d["recipe"]["intune"]["assignments"]), 3)
        self.assertIn("at", d["state"]["imported"])
        self.assertIsNone(d["state"].get("updated"))
        self.assertEqual(self.graph.sent(), [])            # nothing was changed in Intune

        item = self.client.get("/api/macos/projects").json()[0]
        self.assertEqual((item["name"], item["status"], item["version"], item["app_id"]), ("rectangle", "nosource", "2.0.5", APP))
        self.assertEqual(self.client.get("/api/macos/projects/rectangle/icon").content, PNG)
        self.assertEqual(self.client.get("/api/macos/apps").json()[0]["project"], "rectangle")
        p = self.client.get(f"/api/macos/apps/{APP}").json()
        self.assertEqual((p["project"], p["suggested"]["folder"], p["prefix"]), ("rectangle", "rectangle-2", "com.contoso.pkg"))

        # one project per app, one app per folder
        r = self.do_import(folder="rectangle")
        self.assertEqual(r.status_code, 409)
        r = self.do_import(folder="again")
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "this app already belongs to the project 'rectangle'"))
        self.assertFalse((self.projects / "again").exists())

    def test_refused_imports_leave_nothing_behind(self):
        for over, status in (({"folder": "../up"}, 400), ({"folder": ".hidden"}, 400), ({"identifier": "nodots"}, 400),
                             ({"name": "  "}, 400), ({"app_id": "Rectangle"}, 400),
                             ({"app_id": APP.replace("3f", "4a")}, 400)):
            r = self.do_import(**over)
            self.assertEqual(r.status_code, status, (over, r.text))
        self.assertEqual(list(self.projects.iterdir()) if self.projects.exists() else [], [])
        r = self.client.post("/api/macos/import", json={"app_id": APP, "folder": "x", "name": "X", "identifier": "a.b"})
        self.assertEqual(r.status_code, 403)               # a write without the header

    def test_warnings_stay_until_the_first_publish(self):
        self.graph.app = app(assignments=[
            assignment("required", "groupAssignmentTarget", G1, filter_id="f-1", filter_type="include")])
        p = self.client.get(f"/api/macos/apps/{APP}").json()
        self.assertEqual(len(p["warnings"]), 1)
        d = self.do_import().json()
        self.assertEqual(d["import_warnings"], p["warnings"])
        self.assertEqual(self.client.post("/api/macos/projects/rectangle/build", headers=H).status_code, 400)
        r = self.client.post("/api/macos/projects/rectangle/publish", headers=H, json={"force_upload": True})
        self.assertEqual(r.status_code, 400)

        job = self.client.post("/api/macos/projects/rectangle/publish", headers=H, json={}).json()
        events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
        result = events[-2][1]["result"]
        self.assertEqual((result["uploaded"], result["created"], result["app_id"]), (False, False, APP))
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(self.graph.sent(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
        d = self.client.get("/api/macos/projects/rectangle").json()
        self.assertEqual((d["import_warnings"], d["status"]), ([], "nosource"))

    def test_installer_added_after_the_import(self):
        self.do_import()
        (self.projects / "rectangle" / "source" / "Rectangle-2.0.5.pkg").write_bytes(b"vendor pkg")
        d = self.client.get("/api/macos/projects/rectangle").json()
        self.assertEqual(d["status"], "changed")
        self.assertIn("no package was uploaded from this project yet", d["message"])


if __name__ == "__main__":
    unittest.main()
