"""Publish flow against a fake Graph client (no network)."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli  # noqa: E402
from macpackager.builder import BuildResult  # noqa: E402
from macpackager import workflow  # noqa: E402
from macpackager.intune import content, macos  # noqa: E402
from macpackager.intune.graph import GraphError  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.sources import BundleInfo  # noqa: E402
from macpackager.state import load_state, package_fingerprint  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

APP = "3f0f2c6f-2d77-4d07-9f2a-09128b965c22"


class FakeGraph:
    def __init__(self, fail_content_versions=0):
        self.calls = []
        self.fail = fail_content_versions
        self.committed = False
        self.token_provider = lambda: "token"

    def _err(self, status):
        resp = SimpleNamespace(status_code=status, json=lambda: {"error": {"code": "ConditionNotMet"}},
                               request=SimpleNamespace(method="POST"), url="x", text="")
        return GraphError(resp)

    def post(self, path, body):
        self.calls.append(("POST", path))
        if path.endswith("/contentVersions"):
            if self.fail:
                self.fail -= 1
                raise self._err(412)
            return {"id": "2"}
        if path.endswith("/files"):
            self.committed = False
            return {"id": "f1"}
        if path.endswith("/commit"):
            self.committed = True
        if path.endswith("/deviceAppManagement/mobileApps"):
            return {"id": "new-app"}
        return None

    def patch(self, path, body):
        self.calls.append(("PATCH", path, body))

    def get(self, path, headers=None):
        self.calls.append(("GET", path))
        if "/files/" in path:
            # before commit -> SAS URI ready, after commit -> commit done
            return {"uploadState": "commitFileSuccess" if self.committed else "azureStorageUriRequestSuccess",
                    "azureStorageUri": "https://blob/x?sas=1"}
        return {}

    def names(self):
        return [c[0] + " " + c[1].split("mobileApps")[-1] for c in self.calls if c[0] != "GET"]


def project_dir(tmp: Path, app_id=APP) -> Path:
    (tmp / "src").mkdir()
    (tmp / "src" / "x.pkg").write_bytes(b"fake pkg")
    (tmp / "pref.plist").write_text("<plist/>")
    (tmp / "recipe.yaml").write_text(f"""
name: Demo
source: src/x.pkg
identifier: com.example.pkg.demo
files:
  - src: pref.plist
    dest: /Library/Preferences/pref.plist
intune:
  {"appId: " + app_id if app_id else ""}
  publisher: Example
  description: first
  assignments:
    - intent: required
      group: allDevices
""")
    return tmp


def fake_build(tmp: Path) -> BuildResult:
    pkg = tmp / "out.pkg"
    pkg.write_bytes(b"x" * 1000)
    return BuildResult(pkg, "2.0.6", [BundleInfo("com.example.demo", "2.0.6", "/Applications/Demo.app")],
                       "com.example.pkg.demo")


@mock.patch.object(content.time, "sleep", lambda s: None)
@mock.patch.object(content.requests, "put", return_value=SimpleNamespace(ok=True))
class PublishTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_update_uploads_content_before_patching_metadata(self, _put):
        g = FakeGraph()
        project = load_project(project_dir(self.tmp))
        app_id, cv = macos.publish(g, project.intune, fake_build(self.tmp), progress=lambda m: None)
        self.assertEqual((app_id, cv), (APP, "2"))
        n = g.names()
        self.assertLess(n.index(f"POST /{APP}/microsoft.graph.macOSPkgApp/contentVersions"),
                        max(i for i, c in enumerate(n) if c == f"PATCH /{APP}" ))
        last_patch = [c for c in g.calls if c[0] == "PATCH"][-1][2]
        self.assertEqual(last_patch["primaryBundleVersion"], "2.0.6")
        self.assertEqual(n[-1], f"POST /{APP}/assign")

    def test_412_is_retried(self, _put):
        g = FakeGraph(fail_content_versions=2)
        project = load_project(project_dir(self.tmp))
        macos.publish(g, project.intune, fake_build(self.tmp), progress=lambda m: None)
        self.assertEqual(g.names().count(f"POST /{APP}/microsoft.graph.macOSPkgApp/contentVersions"), 3)

    def test_412_gives_up_eventually(self, _put):
        g = FakeGraph(fail_content_versions=99)
        project = load_project(project_dir(self.tmp))
        with self.assertRaises(GraphError):
            macos.publish(g, project.intune, fake_build(self.tmp), progress=lambda m: None)

    def test_cli_skips_upload_when_package_unchanged(self, _put):
        d = project_dir(self.tmp)
        args = SimpleNamespace(project=str(d), output=None, keep_workdir=False, sign=None, force_upload=False)
        g = FakeGraph()
        with mock.patch.object(cli, "_graph", return_value=g), \
                mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)) as b, \
                mock.patch("sys.stdout"):
            cli.cmd_publish(args)                 # no state yet -> full upload
            self.assertEqual(b.call_count, 1)
            self.assertEqual(load_state(load_project(d))["content_version"], "2")

            # change only the description -> metadata only, no build, no content version
            (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("first", "second"))
            g.calls.clear()
            cli.cmd_publish(args)
            self.assertEqual(b.call_count, 1)
            self.assertEqual(g.names(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
            self.assertEqual(g.calls[0][2]["description"], "second")
            self.assertNotIn("primaryBundleVersion", g.calls[0][2])

            # --force-upload re-uploads anyway
            args.force_upload = True
            cli.cmd_publish(args)
            self.assertEqual(b.call_count, 2)

            # change an added file -> full upload
            args.force_upload = False
            (d / "pref.plist").write_text("<plist>changed</plist>")
            cli.cmd_publish(args)
            self.assertEqual(b.call_count, 3)


    def test_first_publish_saves_app_id_to_recipe(self, _put):
        d = project_dir(self.tmp, app_id="")
        args = SimpleNamespace(project=str(d), output=None, keep_workdir=False, sign=None, force_upload=False)
        g = FakeGraph()
        with mock.patch.object(cli, "_graph", return_value=g), \
                mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)), \
                mock.patch("sys.stdout"):
            cli.cmd_publish(args)
        self.assertIn("POST /deviceAppManagement/mobileApps", [c[0] + " " + c[1] for c in g.calls])
        self.assertEqual(load_project(d).intune.app_id, "new-app")
        self.assertIn("appId: new-app", (d / "recipe.yaml").read_text())
        self.assertEqual(load_state(load_project(d))["app_id"], "new-app")

    def test_publish_project_reports_stages(self, _put):
        from macpackager.events import EventReporter
        events = []
        g = FakeGraph()
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            res = workflow.publish_project(load_project(project_dir(self.tmp)), g, EventReporter(events.append))
        self.assertTrue(res.uploaded)
        self.assertFalse(res.created)
        stages = [(e.stage, e.status) for e in events if e.kind == "stage"]
        self.assertEqual(stages, [("build", "start"), ("build", "done"), ("publish", "start"), ("publish", "done")])
        self.assertEqual({e.stage for e in events if e.kind == "progress"}, {"encrypting", "uploading"})


    def test_failed_assignment_after_create_keeps_app_id(self, _put):
        """The app exists in Intune once created: a later failure must not lose its id (duplicate apps)."""
        d = project_dir(self.tmp, app_id="")
        g = FakeGraph()
        real_post = g.post

        def post(path, body):
            if path.endswith("/assign"):
                raise g._err(400)
            return real_post(path, body)

        g.post = post
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            with self.assertRaises(PackagingError) as cm:
                workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertIn("Publish again", str(cm.exception))
        self.assertEqual(load_project(d).intune.app_id, "new-app")              # saved to the recipe
        state = load_state(load_project(d))
        self.assertEqual((state["app_id"], state["content_version"]), ("new-app", "2"))
        # next publish: package unchanged -> no new app, no new upload, just metadata + assignments
        g.post = real_post
        g.calls.clear()
        res = workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertEqual((res.app_id, res.uploaded, res.created), ("new-app", False, False))
        self.assertNotIn("POST /deviceAppManagement/mobileApps", [c[0] + " " + c[1] for c in g.calls])

    def test_available_all_devices_is_rejected_before_anything_happens(self, _put):
        d = project_dir(self.tmp)
        (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("intent: required", "intent: available"))
        with self.assertRaises(PackagingError) as cm:
            load_project(d)
        self.assertIn("allUsers", str(cm.exception))


class GroupsTest(unittest.TestCase):
    def test_search_and_names(self):
        g = mock.Mock()
        g.get.return_value = {"value": [{"id": "1", "displayName": "Mac - Pilot"}]}
        self.assertEqual(content.search_groups(g, 'Mac "Pilot\\'),
                         [{"id": "1", "displayName": "Mac - Pilot", "description": None}])
        path = g.get.call_args[0][0]
        self.assertIn("$search=%22displayName%3AMac%20Pilot%22", path)
        self.assertEqual(g.get.call_args[1]["headers"], {"ConsistencyLevel": "eventual"})
        self.assertEqual(content.search_groups(g, "  "), [])

        g.post.return_value = {"value": [{"id": APP, "displayName": "All Macs"}]}
        self.assertEqual(content.group_names(g, [APP, APP, "allDevices"]), {APP: "All Macs"})
        self.assertEqual(g.post.call_args[0][1]["ids"], [APP])


class FingerprintTest(unittest.TestCase):
    def test_only_package_inputs_matter(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = project_dir(Path(tmp))
            fp = package_fingerprint(load_project(d), None)
            self.assertEqual(fp, package_fingerprint(load_project(d), None))
            (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("first", "other"))
            self.assertEqual(fp, package_fingerprint(load_project(d), None))       # metadata: same
            self.assertNotEqual(fp, package_fingerprint(load_project(d), "Developer ID Installer: X"))
            (d / "src" / "x.pkg").write_bytes(b"new version")
            self.assertNotEqual(fp, package_fingerprint(load_project(d), None))    # new installer


if __name__ == "__main__":
    unittest.main()
