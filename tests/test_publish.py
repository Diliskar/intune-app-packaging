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
from macpackager.intune import content, graph as graph_mod, groups, macos  # noqa: E402
from macpackager.intune.graph import GraphError  # noqa: E402
from macpackager.project import Assignment, load_project  # noqa: E402
from macpackager.sources import BundleInfo  # noqa: E402
from macpackager.state import load_state, package_fingerprint, save_state  # noqa: E402
from macpackager.util import Cancelled, CancelToken, PackagingError, cancellable  # noqa: E402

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
        if path.endswith(f"/mobileApps/{APP}"):         # the app as the command line reads it before a publish
            return {"@odata.type": "#microsoft.graph.macOSPkgApp", "displayName": "Demo"}
        return {}

    def get_all(self, path):
        return []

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
            patch = [c for c in g.calls if c[0] == "PATCH"][0][2]
            self.assertEqual(patch["description"], "second")
            self.assertNotIn("primaryBundleVersion", patch)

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


    def test_a_new_app_has_nothing_to_remove(self, _put):
        """Scripts and assignments the recipe lacks are removed from an existing app; a new one has none."""
        d = project_dir(self.tmp, app_id="")
        text = (d / "recipe.yaml").read_text()
        (d / "recipe.yaml").write_text(text[:text.index("  assignments:")])
        g = FakeGraph()
        bodies = []
        g.post = lambda path, body, post=g.post: (bodies.append((path, body)), post(path, body))[1]
        g.get_all = lambda path: self.fail(f"nothing to look up for a new app: {path}")
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            res = workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertTrue(res.created)
        created = [b for p, b in bodies if p.endswith("/deviceAppManagement/mobileApps")][0]
        self.assertNotIn("preInstallScript", created)
        self.assertNotIn("postInstallScript", created)
        self.assertFalse(any(p.endswith("/assign") for p, _ in bodies))
        # the same recipe against the app that exists now: null for the scripts, and a look at its assignments
        body = macos.metadata_body(load_project(d).intune)
        self.assertEqual((body["preInstallScript"], body["postInstallScript"]), (None, None))
        asked = []
        g.get_all = lambda path: asked.append(path) or []
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertEqual(asked, ["/deviceAppManagement/mobileApps/new-app/assignments"])
        self.assertFalse(any(p.endswith("/assign") for p, _ in bodies))     # it has none: nothing to remove

    def test_cancel_works_until_intune_is_changed(self, _put):
        project = load_project(project_dir(self.tmp))
        g, token = FakeGraph(), CancelToken()

        def cancelled_at_the_end(project, out_dir, **kw):       # the package is built, nothing is uploaded yet
            token.cancel()
            return fake_build(self.tmp)

        with mock.patch.object(workflow, "build", side_effect=cancelled_at_the_end), cancellable(token), \
                self.assertRaises(Cancelled):
            workflow.publish_project(project, g, progress=lambda m: None)
        self.assertEqual(g.names(), [])
        self.assertNotIn("content_version", load_state(project))

        token, late = CancelToken(), []                         # once it changes Intune, it runs to its end
        g.post = lambda path, body, post=g.post: (late.append(token.cancel()), post(path, body))[1]
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)), cancellable(token):
            self.assertTrue(workflow.publish_project(project, g, progress=lambda m: None).uploaded)
        self.assertEqual(set(late), {False})

    def test_every_upload_is_kept_in_the_history(self, _put):
        import hashlib
        from macpackager.state import upload_history
        d = project_dir(self.tmp)
        g = FakeGraph()

        def build(project, out_dir, **kw):              # what the builder does: the package lands in dist/
            out_dir.mkdir(parents=True, exist_ok=True)
            built = fake_build(self.tmp)
            built.bundles[0].build = build_number
            built.pkg_path = out_dir / f"Demo-{version}.pkg"
            built.pkg_path.write_bytes(payload)
            built.version = version
            return built

        with mock.patch.object(workflow, "build", side_effect=build):
            version, payload, build_number = "2.0.6", b"x" * 1000, "2.0.6.4711"
            workflow.publish_project(load_project(d), g, progress=lambda m: None)
            self.assertEqual(load_state(load_project(d))["build"], "2.0.6.4711")      # the app's CFBundleVersion (update.current_build)
            workflow.publish_project(load_project(d), g, progress=lambda m: None)                 # metadata only
            self.assertEqual(load_state(load_project(d))["build"], "2.0.6.4711")
            version, payload, build_number = "2.0.7", b"y" * 1200, None
            workflow.publish_project(load_project(d), g, progress=lambda m: None, force_upload=True)
        project = load_project(d)
        history = upload_history(project)                # newest first
        self.assertEqual([(e["version"], e["pkg"], e["size"], e["kept"], e["app_id"]) for e in history],
                         [("2.0.7", "Demo-2.0.7.pkg", 1200, True, APP), ("2.0.6", "Demo-2.0.6.pkg", 1000, True, APP)])
        self.assertEqual(history[1]["sha256"], hashlib.sha256(b"x" * 1000).hexdigest())
        self.assertEqual((history[0]["bundles"], history[0]["pkg_identifier"], history[0]["source"]),
                         ([{"bundle_id": "com.example.demo", "version": "2.0.6", "build": None,
                            "install_path": "/Applications/Demo.app"}],
                          "com.example.pkg.demo", "x.pkg"))
        self.assertEqual(history[1]["bundles"][0]["build"], "2.0.6.4711")
        self.assertIsNone(load_state(project)["build"])                               # an app without one: known, and none
        self.assertEqual(history[0]["content_version"], load_state(project)["content_version"])
        self.assertEqual(load_state(project)["bundle_id"], "com.example.demo")
        # a package file that is gone, or was built again with other content, is not "kept"
        (d / "dist" / "Demo-2.0.6.pkg").unlink()
        (d / "dist" / "Demo-2.0.7.pkg").write_bytes(b"rebuilt")
        self.assertEqual([e["kept"] for e in upload_history(project)], [False, False])
        save_state(project, history="broken")
        self.assertEqual(upload_history(project), [])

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


DEVICES, USERS, MIXED, EMPTY, GONE, DYN = (f"{n}0000000-0000-0000-0000-000000000000" for n in "123456")


class Directory:
    """Fake Graph for group lookups: a few groups with members, addressed by id or name."""

    GROUPS = {
        DEVICES: ("Mac - Devices", ["device"] * 3 + ["group"]),
        USERS: ("Mac - Users", ["user"]),
        MIXED: ("Mac - Everything", ["user", "device", "device"]),
        EMPTY: ("Mac - Empty", []),
        DYN: ("Mac - Dynamic", None),
    }

    def __init__(self):
        self.calls = []
        self.token_provider = lambda: "token"
        self.forbidden = False

    def _err(self, status):
        resp = SimpleNamespace(status_code=status, json=lambda: {"error": {"code": "x", "message": "y"}},
                               request=SimpleNamespace(method="GET"), url="x", text="")
        return GraphError(resp)

    def _group(self, gid, name=None):
        name = name or self.GROUPS[gid][0]
        dynamic = gid == DYN
        return {"id": gid, "displayName": name, "groupTypes": ["DynamicMembership"] if dynamic else [],
                "membershipRule": '(device.deviceOSType -eq "MacMDM")' if dynamic else None}

    def get(self, path, headers=None):
        self.calls.append(path)
        if self.forbidden:
            raise self._err(403)
        if "/transitiveMembers" in path:
            gid = path.split("/")[2]
            return {"value": [{"@odata.type": f"#microsoft.graph.{t}", "id": str(i)}
                              for i, t in enumerate(self.GROUPS[gid][1])]}
        if path.startswith("/groups?$filter="):
            name = path.split("eq%20'" if "eq%20'" in path else "eq '")[1].split("'")[0].replace("%20", " ")
            if name == "Twins":
                return {"value": [self._group(USERS, "Twins"), self._group(MIXED, "Twins")]}
            return {"value": [self._group(g) for g, (n, _) in self.GROUPS.items() if n == name]}
        gid = path.split("/")[2].split("?")[0]
        if gid not in self.GROUPS:
            raise self._err(404)
        return self._group(gid)

    post = patch = None      # a check never writes


def A(intent, target, exclude=False):
    return Assignment(intent=intent, target=target, exclude=exclude)


class GroupCheckTest(unittest.TestCase):
    def check(self, *assignments, graph=None):
        self.graph = graph or Directory()
        return groups.check_assignments(self.graph, list(assignments))

    def test_kinds_and_summaries(self):
        got = self.check(A("required", DEVICES), A("required", USERS), A("required", MIXED), A("required", EMPTY),
                         A("required", DYN), A("required", "allDevices"), A("required", "Mac - Users"))
        self.assertEqual([(c.kind, c.summary) for c in got],
                         [("device", "3 devices"), ("user", "1 user"), ("mixed", "1 user, 2 devices"),
                          ("empty", "no members"), ("device", "dynamic device group"), ("device", ""),
                          ("user", "1 user")])
        self.assertEqual({c.level for c in got}, {"ok"})
        self.assertEqual((got[0].display_name, got[6].group_id), ("Mac - Devices", USERS))
        self.assertEqual([c.index for c in got], list(range(7)))
        # the dynamic group is judged by its rule: its members are never listed
        self.assertFalse(any(DYN in c and "transitiveMembers" in c for c in self.graph.calls))

    def test_available_for_a_device_group_is_a_warning(self):
        got = self.check(A("available", DEVICES), A("available", DYN), A("available", USERS), A("available", MIXED),
                         A("available", EMPTY), A("available", "allUsers"), A("required", DEVICES))
        self.assertEqual([c.level for c in got], ["warning", "warning", "ok", "ok", "ok", "ok", "ok"])
        self.assertIn("'Mac - Devices' holds devices only", got[0].message)
        self.assertEqual(groups.problems(got)[0], [])
        self.assertEqual(len(groups.problems(got)[1]), 2)

    def test_names_and_ids_that_do_not_resolve_are_errors(self):
        got = self.check(A("required", "Nobody"), A("required", "Twins"), A("required", GONE), A("required", "It's"))
        self.assertEqual([c.level for c in got], ["error"] * 4)
        self.assertIn("no group is named 'Nobody'", got[0].message)
        self.assertIn("2 groups are named 'Twins'", got[1].message)
        self.assertIn(f"group {GONE} was not found", got[2].message)
        self.assertIn("displayName eq 'It%27%27s'", self.graph.calls[-1])     # quote doubled for OData
        errors, warnings = groups.problems(got)
        self.assertEqual((len(errors), warnings), (4, []))

    def test_exclusion_of_the_other_kind_does_nothing(self):
        got = self.check(A("required", "allUsers"), A("required", DEVICES, exclude=True))
        self.assertEqual(got[1].level, "warning")
        self.assertIn("required for users", got[1].message)
        got = self.check(A("required", "allDevices"), A("required", USERS, exclude=True))
        self.assertIn("Exclude a device group instead", got[1].message)
        # same kind, a mixed or unknown include, or another intent: nothing to say
        for include in (A("required", "allDevices"), A("required", MIXED), A("required", EMPTY),
                        A("available", "allUsers")):
            with self.subTest(include=include.target):
                self.assertEqual(self.check(include, A("required", DEVICES, exclude=True))[1].level, "ok")
        # an excluded device group is not an "available for devices" problem
        self.assertEqual(self.check(A("available", USERS), A("available", USERS, exclude=True))[1].level, "ok")

    def test_each_group_is_looked_up_once(self):
        self.check(A("required", DEVICES), A("required", DEVICES, exclude=True), A("available", "allUsers"))
        self.assertEqual(len(self.graph.calls), 2)       # the group and its members

    def test_a_lookup_that_fails_is_not_a_verdict(self):
        g = Directory()
        g.forbidden = True
        got = self.check(A("available", DEVICES), graph=g)
        self.assertEqual(got[0].level, "unchecked")
        self.assertIn("Group.Read.All", got[0].message)
        self.assertEqual(groups.problems(got), ([], [got[0].message]))

    def test_members_that_can_not_be_listed_leave_the_kind_open(self):
        g = Directory()
        real = g.get

        def get(path, headers=None):
            if "transitiveMembers" in path:
                raise g._err(403)
            return real(path, headers)

        g.get = get
        got = self.check(A("available", DEVICES), graph=g)
        self.assertEqual((got[0].level, got[0].kind, got[0].display_name), ("ok", None, "Mac - Devices"))


@mock.patch.object(content.time, "sleep", lambda s: None)
@mock.patch.object(content.requests, "put", return_value=SimpleNamespace(ok=True))
class PreflightTest(unittest.TestCase):
    """publish_project checks the groups before it builds, creates or uploads anything."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def graph(self):
        g, d = FakeGraph(), Directory()
        real = g.get
        g.get = lambda path, headers=None: d.get(path) if path.startswith("/groups") else real(path, headers)
        return g

    def project(self, assignments: str, app_id=""):
        d = project_dir(self.tmp, app_id=app_id)
        text = (d / "recipe.yaml").read_text()
        head = text[:text.index("  assignments:")]
        (d / "recipe.yaml").write_text(head + "  assignments:\n" + assignments)
        return d

    def test_unknown_group_stops_before_the_build(self, _put):
        d = self.project("    - intent: required\n      group: Nobody\n")
        g = self.graph()
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)) as build:
            with self.assertRaises(PackagingError) as cm:
                workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertIn("no group is named 'Nobody'", str(cm.exception))
        self.assertIn("nothing was changed in Intune", str(cm.exception))
        self.assertEqual(build.call_count, 0)
        self.assertEqual(g.names(), [])                       # no app, no upload
        self.assertIsNone(load_project(d).intune.app_id)

    def test_unknown_group_stops_a_metadata_only_publish_too(self, _put):
        d = self.project(f"    - intent: required\n      group: {USERS}\n", app_id=APP)
        g = self.graph()
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            workflow.publish_project(load_project(d), g, progress=lambda m: None)
            (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace(USERS, GONE))
            g.calls.clear()
            with self.assertRaises(PackagingError):
                workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertEqual(g.names(), [])                       # the metadata PATCH didn't go out either

    def test_warnings_are_reported_and_do_not_stop_the_publish(self, _put):
        from macpackager.events import EventReporter
        d = self.project(f"    - intent: available\n      group: {DEVICES}\n")
        events, lines = [], []
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            res = workflow.publish_project(load_project(d), self.graph(), EventReporter(events.append))
        self.assertTrue(res.uploaded)
        self.assertEqual(len(res.warnings), 1)
        warned = [e for e in events if e.level == "warning"]
        self.assertEqual(len(warned), 1)
        self.assertTrue(warned[0].message.startswith("warning: 'Mac - Devices' holds devices only"))
        self.assertEqual(warned[0].to_dict()["level"], "warning")
        self.assertLess(events.index(warned[0]), [e.kind for e in events].index("stage"))   # before the build
        # the terminal gets the same line
        d2 = self.tmp / "second"
        d2.mkdir()
        project_dir(d2, app_id="")
        (d2 / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("appId: new-app", ""))
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            workflow.publish_project(load_project(d2), self.graph(), progress=lines.append)
        self.assertTrue(any(line.startswith("warning: 'Mac - Devices'") for line in lines), lines)


class FakeSession:
    """Stands in for requests.Session: plays back a list of responses or exceptions."""

    def __init__(self, *script):
        self.script, self.sent = list(script), []

    def request(self, method, url, json=None, timeout=None, headers=None):
        self.sent.append((method, url))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        status, body, resp_headers = (step + ({}, {}))[:3] if isinstance(step, tuple) else (step, {}, {})
        return SimpleNamespace(status_code=status, ok=status < 400, headers=resp_headers, content=b"x", text="",
                               json=lambda: body, url=url, request=SimpleNamespace(method=method))


class GraphClientTest(unittest.TestCase):
    def client(self, *script, **kwargs):
        c = graph_mod.GraphClient(lambda: "token", **kwargs)
        c.session = FakeSession(*script)
        return c

    def run_with_sleeps(self, call):
        slept = []
        with mock.patch.object(graph_mod.time, "sleep", slept.append), self.assertLogs("macpackager", "WARNING") as logs:
            result = call()
        return result, slept, logs.output

    def test_throttling_is_waited_out_and_said(self):
        c = self.client((429, {}, {"Retry-After": "7"}), (503, {}, {}), (200, {"id": "1"}, {}))
        result, slept, logs = self.run_with_sleeps(lambda: c.get("/x"))
        self.assertEqual((result, slept), ({"id": "1"}, [7.0, 4]))
        self.assertIn("is throttling requests (429): waiting 7s (attempt 1 of 5)", logs[0])
        self.assertIn("answered 503", logs[1])

    def test_throttling_that_never_ends_fails_with_a_hint(self):
        c = self.client(*[(429, {"error": {"code": "TooManyRequests", "message": "slow down"}}, {})] * 5)
        with mock.patch.object(graph_mod.time, "sleep"), self.assertLogs("macpackager", "WARNING"):
            with self.assertRaises(GraphError) as cm:
                c.post("/x", {})
        self.assertEqual(cm.exception.status, 429)
        self.assertIn("throttling this tenant", str(cm.exception))
        self.assertEqual(len(c.session.sent), 5)

    def test_a_page_request_does_not_wait_out_a_long_pause(self):
        c = self.client((429, {}, {"Retry-After": "60"}), retries=2, max_wait=5)
        with mock.patch.object(graph_mod.time, "sleep") as sleep:
            with self.assertRaises(GraphError):
                c.get("/x")
        sleep.assert_not_called()
        # a date instead of seconds falls back to the usual pause
        c = self.client((429, {}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), (200, {}, {}))
        _, slept, _ = self.run_with_sleeps(lambda: c.get("/x"))
        self.assertEqual(slept, [2])

    def test_network_errors(self):
        import requests
        down = requests.ConnectionError("HTTPSConnectionPool(host='graph.microsoft.com'): secret-in-url")
        c = self.client(down, requests.ReadTimeout("slow"), (200, {"ok": True}, {}))
        result, slept, logs = self.run_with_sleeps(lambda: c.get("/x"))          # reads are repeated
        self.assertEqual((result, slept), ({"ok": True}, [2, 4]))
        self.assertIn("could not be reached (no connection)", logs[0])
        self.assertIn("(timed out)", logs[1])

        c = self.client(down, (200, {}, {}))                                     # a POST may have arrived: not repeated
        with self.assertRaises(graph_mod.GraphUnavailable) as cm:
            c.post("/deviceAppManagement/mobileApps", {})
        self.assertEqual(len(c.session.sent), 1)
        self.assertIn("check the network connection", str(cm.exception))
        self.assertNotIn("secret-in-url", str(cm.exception))

        c = self.client(*[down] * 5)                                             # gives up in the end
        with mock.patch.object(graph_mod.time, "sleep"), self.assertLogs("macpackager", "WARNING"):
            with self.assertRaises(graph_mod.GraphUnavailable):
                c.patch("/x", {})
        self.assertEqual(len(c.session.sent), 5)


class BlobUploadTest(unittest.TestCase):
    def test_an_interrupted_block_is_sent_again(self):
        import requests
        from macpackager.events import EventReporter
        events = []
        answers = [requests.ConnectionError("https://blob/x?sig=SECRET"), SimpleNamespace(ok=False, status_code=500, text="busy"),
                   SimpleNamespace(ok=True)]
        with mock.patch.object(content.requests, "put", side_effect=answers) as put, \
                mock.patch.object(content.time, "sleep") as sleep:
            content._put("https://blob/x?sig=SECRET", b"data", {}, 10, "upload of block 1 of 3", EventReporter(events.append))
        self.assertEqual((put.call_count, [c.args[0] for c in sleep.call_args_list]), (3, [1, 2]))
        self.assertEqual([e.level for e in events], ["warning", "warning"])
        self.assertIn("upload of block 1 of 3 failed (no connection): trying again in 1s", events[0].message)
        self.assertIn("500 busy", events[1].message)
        self.assertFalse(any("SECRET" in e.message for e in events))

    def test_it_gives_up_after_a_few_attempts(self):
        import requests
        with mock.patch.object(content.requests, "put", side_effect=requests.Timeout("x")) as put, \
                mock.patch.object(content.time, "sleep"):
            with self.assertRaises(PackagingError) as cm:
                content._put("https://blob/x?sig=SECRET", b"data", {}, 10, "block list commit", content.as_reporter(lambda m: None))
        self.assertEqual(put.call_count, content.PUT_ATTEMPTS)
        self.assertEqual(str(cm.exception), "block list commit failed: timed out")


@mock.patch.object(content.time, "sleep", lambda s: None)
@mock.patch.object(content.requests, "put", return_value=SimpleNamespace(ok=True))
class MissingInstallerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_never_uploaded_nothing_happens(self, _put):
        d = project_dir(self.tmp, app_id="")
        (d / "src" / "x.pkg").unlink()
        g = FakeGraph()
        with self.assertRaises(PackagingError) as cm:
            workflow.publish_project(load_project(d), g, progress=lambda m: None)
        self.assertIn("installer not found", str(cm.exception))
        self.assertEqual(g.calls, [])
        with self.assertRaises(PackagingError) as cm:
            workflow.build_project(load_project(d), progress=lambda m: None)
        self.assertIn("Choose it again", str(cm.exception))

    def test_uploaded_before_metadata_and_assignments_still_go_out(self, _put):
        d = project_dir(self.tmp)
        g, lines = FakeGraph(), []
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)) as build:
            workflow.publish_project(load_project(d), g, progress=lambda m: None)
            self.assertTrue(workflow.uploaded_before(load_project(d)))
            (d / "src" / "x.pkg").unlink()
            (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace("first", "second"))
            g.calls.clear()
            res = workflow.publish_project(load_project(d), g, progress=lines.append)
            self.assertEqual(build.call_count, 1)
            self.assertEqual(g.names(), [f"PATCH /{APP}", f"POST /{APP}/assign"])
            self.assertEqual((res.uploaded, res.version, len(res.warnings)), (False, "2.0.6", 1))
            self.assertTrue(any(line.startswith("warning: installer not found") for line in lines), lines)
            # a new upload was asked for explicitly: that can't work
            g.calls.clear()
            with self.assertRaises(PackagingError):
                workflow.publish_project(load_project(d), g, progress=lambda m: None, force_upload=True)
            self.assertEqual(g.calls, [])

    def test_another_app_id_is_not_this_upload(self, _put):
        d = project_dir(self.tmp)
        with mock.patch.object(workflow, "build", return_value=fake_build(self.tmp)):
            workflow.publish_project(load_project(d), FakeGraph(), progress=lambda m: None)
        (d / "recipe.yaml").write_text((d / "recipe.yaml").read_text().replace(APP, APP.replace("3f", "4a")))
        self.assertFalse(workflow.uploaded_before(load_project(d)))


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
