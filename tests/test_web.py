"""Web UI backend (M1): security, auth flow, jobs + SSE, settings, file browser."""
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from macpackager.util import PackagingError, check_cancelled, log, no_longer_cancellable, run  # noqa: E402

TOKEN = "test-token"
BASE = "http://127.0.0.1:8765"
H = {"X-Macpackager": "1"}


class FakeProvider:
    def __init__(self, on_device_code, signed_in=False):
        self.on_device_code = on_device_code
        self.signed_in = signed_in

    def __call__(self):
        if not self.signed_in:
            self.on_device_code({"user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin",
                                 "message": "sign in", "expires_in": 900})
            self.signed_in = True
        return "token"

    def status(self):
        return {"signed_in": self.signed_in, "mode": "delegated",
                "account": "admin@contoso.com" if self.signed_in else None, "tenant": "contoso"}

    def silent(self):
        return "token" if self.signed_in else None

    def sign_out(self):
        self.signed_in = False


class WaitingProvider(FakeProvider):
    """Interactive sign-in that waits for the user (`done`) and can be cancelled, like the real one."""
    sign_in = "browser"

    def __init__(self, on_device_code, on_browser, on_interactive_end):
        super().__init__(on_device_code)
        self.on_browser, self.on_interactive_end = on_browser, on_interactive_end
        self.done, self._cancel, self.methods = threading.Event(), threading.Event(), []

    def __call__(self, method=None):
        method = method or self.sign_in
        self.methods.append(method)
        self._cancel.clear()
        if method == "browser":
            self.on_browser({"timeout": 300, "redirect_uri": "http://localhost"})
        else:
            self.on_device_code({"user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin"})
        try:
            while not self.done.is_set():
                if self._cancel.wait(0.01):
                    raise PackagingError("sign-in cancelled")
        finally:
            self.on_interactive_end()
        self.signed_in = True
        return "token"

    def cancel_interactive(self):
        self._cancel.set()


def clean_env(**extra):
    """os.environ without the developer's own MACPKG_* settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MACPKG_")}
    return mock.patch.dict(os.environ, {**env, **extra}, clear=True)


def sse_events(client, path, headers=None):
    events = []
    with client.stream("GET", path, headers=headers or {}) as resp:
        assert resp.status_code == 200, resp.status_code
        kind = None
        for line in resp.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                events.append((kind, json.loads(line[6:])))
                if kind == "end":
                    break
    return events


class WebBase(unittest.TestCase):
    """App with a fake Microsoft sign-in and an authenticated client (no tests of its own)."""

    def setUp(self):
        if TestClient is None:
            self.skipTest("web dependencies not installed (uv sync)")
        from macpackager.web.app import create_app
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.providers = []

        def factory(on_device_code, **_callbacks):
            p = FakeProvider(on_device_code)
            self.providers.append(p)
            return p

        self.app = create_app(self.tmp / "projects", TOKEN, provider_factory=factory)
        self.app.state.config_path = self.tmp / "config.yaml"
        self.app.state.browse_roots = [self.tmp.resolve()]
        self.client = TestClient(self.app, base_url=BASE)
        self.client.__enter__()
        r = self.client.get(f"/?token={TOKEN}", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.client.cookies.set("macpkg_session", r.cookies["macpkg_session"])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self._tmp.cleanup()

    def fresh_client(self):
        return TestClient(self.app, base_url=BASE)


class WebTest(WebBase):
    # -- security ------------------------------------------------------------------
    def test_session_cookie_required(self):
        c = self.fresh_client()
        self.assertEqual(c.get("/api/info").status_code, 401)
        self.assertEqual(c.get("/api/info").json()["code"], "session_locked")   # the page tells this from "not signed in"
        self.assertEqual(c.get("/").status_code, 401)
        self.assertIn("locked", c.get("/").text)
        self.assertEqual(c.get("/?token=wrong", follow_redirects=False).status_code, 403)
        r = c.get(f"/?token={TOKEN}", follow_redirects=False)
        cookie = r.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=strict", cookie)

    def test_host_header_checked(self):
        self.assertEqual(self.client.get("/api/info", headers={"Host": "evil.example:8765"}).status_code, 403)
        self.assertEqual(self.client.get("/api/info", headers={"Host": "localhost:8765"}).status_code, 200)

    def test_state_changing_requests_need_csrf_header_and_same_origin(self):
        self.assertEqual(self.client.post("/api/auth/signout").status_code, 403)
        self.assertEqual(self.client.post("/api/auth/signout",
                                          headers={**H, "Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/signout", headers={**H, "Origin": BASE}).status_code, 200)

    def test_index_and_static(self):
        self.assertIn("macpackager", self.client.get("/").text)
        self.assertEqual(self.client.get("/static/api.js").status_code, 200)
        self.assertEqual(self.fresh_client().get("/static/api.js").status_code, 401)

    def test_page_and_scripts_are_always_revalidated(self):
        # Chrome otherwise serves app.js from its cache for minutes after an update (seen in session 4).
        for path in ("/", "/static/app.js", "/static/platform/macos.js", "/static/app.css"):
            r = self.client.get(path)
            self.assertEqual((r.status_code, r.headers.get("cache-control")), (200, "no-cache"), path)
        r = self.client.get("/static/app.js", headers={"If-None-Match": self.client.get("/static/app.js").headers["etag"]})
        self.assertEqual((r.status_code, r.headers.get("cache-control")), (304, "no-cache"))
        self.assertEqual(self.client.get("/api/info").headers["cache-control"], "no-store")

    def test_info(self):
        info = self.client.get("/api/info").json()
        self.assertEqual([p["id"] for p in info["platforms"]], ["macos", "windows"])
        self.assertFalse(info["platforms"][1]["enabled"])
        expected = re.search(r"EXPECTED_API_VERSION = (\d+);",
                             (Path(__file__).resolve().parents[1] / "macpackager/web/static/app.js").read_text())
        self.assertEqual(info["api_version"], int(expected.group(1)), "bump both together")

    # -- auth -------------------------------------------------------------------------
    def test_signin_flow_emits_device_code(self):
        st = self.client.get("/api/auth/status").json()
        self.assertEqual((st["configured"], st["signed_in"]), (True, False))
        r = self.client.get("/api/groups?q=mac")
        self.assertEqual((r.status_code, r.json()["code"]), (401, "not_signed_in"))
        r = self.client.post("/api/groups/check", headers=H, json={"assignments": [{"group": "Mac - Pilot"}]})
        self.assertEqual((r.status_code, r.json()["code"]), (401, "not_signed_in"))

        job = self.client.post("/api/auth/signin", headers=H).json()
        events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
        kinds = [k for k, _ in events]
        self.assertIn("device_code", kinds)
        self.assertEqual(dict(events)["device_code"]["user_code"], "ABCD-1234")
        self.assertEqual(events[-2][1]["status"], "succeeded")
        self.assertEqual(kinds[-1], "end")

        st = self.client.get("/api/auth/status").json()
        self.assertEqual((st["signed_in"], st["account"]), (True, "admin@contoso.com"))
        with mock.patch("macpackager.intune.content.search_groups",
                        return_value=[{"id": "1", "displayName": "Mac - Pilot", "description": None}]) as s:
            self.assertEqual(self.client.get("/api/groups?q=mac").json()[0]["displayName"], "Mac - Pilot")
            self.assertEqual(s.call_args[0][1], "mac")
        self.assertEqual(self.client.get("/api/groups?q=m").json(), [])  # too short, no Graph call

        # live check of assignment groups: one result per assignment, in order
        from macpackager.intune.groups import GroupCheck
        body = {"assignments": [{"intent": "available", "group": " Mac - Pilot "}, {"intent": "required", "group": "allUsers"}]}
        with mock.patch("macpackager.intune.groups.check_assignments",
                        return_value=[GroupCheck(0, "available", "Mac - Pilot", level="warning", message="devices only"),
                                      GroupCheck(1, "required", "allUsers", kind="user")]) as check:
            got = self.client.post("/api/groups/check", headers=H, json=body).json()
        self.assertEqual([(g["index"], g["level"], g["message"], g["kind"]) for g in got],
                         [(0, "warning", "devices only", None), (1, "ok", "", "user")])
        sent = check.call_args[0][1]
        self.assertEqual([(a.intent, a.target, a.exclude) for a in sent],
                         [("available", "Mac - Pilot", False), ("required", "allUsers", False)])
        for bad in ({"intent": "sometimes", "group": "x"}, {"intent": "required", "group": "  "}):
            self.assertEqual(self.client.post("/api/groups/check", headers=H, json={"assignments": [bad]}).status_code, 400)

        self.assertFalse(self.client.post("/api/auth/signout", headers=H).json()["signed_in"])

    def test_auth_not_configured(self):
        from macpackager.web.app import create_app

        def broken(**_callbacks):
            raise PackagingError("set MACPKG_TENANT_ID and MACPKG_CLIENT_ID (see README)")

        app = create_app(self.tmp, TOKEN, provider_factory=broken)
        with TestClient(app, base_url=BASE) as c:
            c.cookies.set("macpkg_session", TOKEN)
            st = c.get("/api/auth/status").json()
            self.assertFalse(st["configured"])
            self.assertIn("MACPKG_TENANT_ID", st["error"])
            r = c.post("/api/auth/signin", headers=H)
            self.assertEqual((r.status_code, r.json()["code"]), (503, "auth_not_configured"))

    def waiting_app(self):
        from macpackager.web.app import create_app
        providers = []

        def factory(**callbacks):
            providers.append(WaitingProvider(**callbacks))
            return providers[-1]

        app = create_app(self.tmp / "projects", TOKEN, provider_factory=factory)
        client = TestClient(app, base_url=BASE)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        client.cookies.set("macpkg_session", TOKEN)
        return app, client, providers

    def wait_for_event(self, app, job_id, kind, timeout=5):
        job, deadline = app.state.ctx.jobs.get(job_id), time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [e for e in job.events_since(0)[0] if e["kind"] == kind]
            if found:
                return found[0]
            time.sleep(0.01)
        self.fail(f"no {kind!r} event in job {job_id}: {job.events_since(0)[0]}")

    def test_browser_signin_switch_to_code_and_cancel(self):
        app, c, providers = self.waiting_app()
        jobs = app.state.ctx.jobs
        st = c.get("/api/auth/status").json()
        self.assertEqual((st["signed_in"], st["sign_in"]), (False, "browser"))

        first = c.post("/api/auth/signin", headers=H).json()
        self.assertEqual(self.wait_for_event(app, first["id"], "browser_signin")["redirect_uri"], "http://localhost")
        self.assertEqual(c.post("/api/auth/signin", headers=H).json()["id"], first["id"])   # still the same sign-in
        self.assertEqual(c.get("/api/auth/status").json()["signin_job"], first["id"])
        self.assertEqual(c.post("/api/auth/signin", headers=H, json={"method": "popup"}).status_code, 400)

        # "Use a code instead": the waiting browser sign-in is replaced
        second = c.post("/api/auth/signin", headers=H, json={"method": "device_code"}).json()
        self.assertNotEqual(second["id"], first["id"])
        self.assertTrue(jobs.get(first["id"]).wait(5))
        self.assertEqual((jobs.get(first["id"]).status, jobs.get(first["id"]).error), ("failed", "sign-in cancelled"))
        self.wait_for_event(app, first["id"], "signin_end")
        self.assertEqual(self.wait_for_event(app, second["id"], "device_code")["user_code"], "ABCD-1234")
        self.assertEqual(providers[0].methods, ["browser", "device_code"])

        # Cancel
        self.assertEqual(c.post("/api/auth/cancel").status_code, 403)                      # CSRF header needed
        self.assertEqual(c.post("/api/auth/cancel", headers=H).json(), {"ok": True})
        self.assertTrue(jobs.get(second["id"]).wait(5))
        self.assertEqual(jobs.get(second["id"]).error, "sign-in cancelled")
        self.assertFalse(c.get("/api/auth/status").json()["signed_in"])

        # and a sign-in that the user finishes
        third = c.post("/api/auth/signin", headers=H).json()
        self.wait_for_event(app, third["id"], "browser_signin")
        providers[0].done.set()
        self.assertTrue(jobs.get(third["id"]).wait(5))
        self.assertEqual(jobs.get(third["id"]).status, "succeeded")
        kinds = [e["kind"] for e in jobs.get(third["id"]).events_since(0)[0]]
        self.assertLess(kinds.index("browser_signin"), kinds.index("signin_end"))
        self.assertTrue(c.get("/api/auth/status").json()["signed_in"])

    def test_cancel_reaches_a_signin_that_has_not_started(self):
        app, c, providers = self.waiting_app()
        jobs, gate = app.state.ctx.jobs, threading.Event()
        self.addCleanup(gate.set)
        jobs.submit("build", "Busy", lambda reporter: gate.wait(5))
        queued = c.post("/api/auth/signin", headers=H).json()
        self.assertEqual(jobs.get(queued["id"]).status, "queued")
        c.post("/api/auth/cancel", headers=H)
        gate.set()
        self.assertTrue(jobs.get(queued["id"]).wait(5))
        self.assertEqual(jobs.get(queued["id"]).error, "sign-in cancelled")
        self.assertEqual(providers[0].methods, [])          # never asked the user

    def test_intune_settings_configure_the_sign_in_without_restart(self):
        from macpackager.intune import auth as engine_auth
        from macpackager.web.app import create_app
        client_id = "11111111-2222-3333-4444-555555555555"
        config = self.tmp / "config.yaml"
        app = create_app(self.tmp / "projects", TOKEN)       # the real, config-file based sign-in
        app.state.config_path = config
        msal_app = mock.Mock()
        msal_app.get_accounts.return_value = [{"username": "admin@contoso.com"}]
        msal_app.acquire_token_silent.return_value = {"access_token": "t"}
        with clean_env(), TestClient(app, base_url=BASE) as c, \
                mock.patch.object(engine_auth.msal, "PublicClientApplication", return_value=msal_app) as public, \
                mock.patch.object(engine_auth, "CACHE_PATH", self.tmp / "msal_cache.json"), \
                mock.patch("macpackager.web.api_common.installer_identities", return_value=[]):
            c.cookies.set("macpkg_session", TOKEN)
            st = c.get("/api/auth/status").json()
            self.assertFalse(st["configured"])
            self.assertIn("tenant and client id not set", st["error"])
            self.assertEqual(c.get("/api/settings").json()["intune"],
                             {"tenant_id": None, "client_id": None, "sign_in": "browser", "env": {},
                              "app_only": False, "error": None})

            for bad in ({"tenant_id": "https://contoso.com/"}, {"client_id": "macpackager"}, {"sign_in": "popup"}):
                self.assertEqual(c.put("/api/settings", headers=H, json={"intune": bad}).status_code, 400, bad)
            self.assertFalse(config.exists())

            s = c.put("/api/settings", headers=H, json={"intune": {
                "tenant_id": " contoso.onmicrosoft.com ", "client_id": client_id.upper(), "sign_in": "browser"}}).json()
            self.assertEqual((s["intune"]["tenant_id"], s["intune"]["client_id"]), ("contoso.onmicrosoft.com", client_id))
            st = c.get("/api/auth/status").json()
            self.assertEqual((st["configured"], st["signed_in"], st["tenant"], st["sign_in"]),
                             (True, True, "contoso.onmicrosoft.com", "browser"))
            self.assertEqual(public.call_args[0][0], client_id)
            self.assertIn("login.microsoftonline.com/contoso.onmicrosoft.com", public.call_args[1]["authority"])

            # only the method changes: same accounts, new provider
            c.put("/api/settings", headers=H, json={"intune": {
                "tenant_id": "contoso.onmicrosoft.com", "client_id": client_id, "sign_in": "device_code"}})
            msal_app.remove_account.assert_not_called()
            self.assertEqual(c.get("/api/auth/status").json()["sign_in"], "device_code")
            # other settings leave the connection alone
            builds = public.call_count
            c.put("/api/settings", headers=H, json={"identifier_prefix": "com.contoso.pkg"})
            c.get("/api/auth/status")
            self.assertEqual(public.call_count, builds)
            self.assertEqual(c.get("/api/settings").json()["intune"]["sign_in"], "device_code")

            # another tenant: the cached account is signed out
            c.put("/api/settings", headers=H, json={"intune": {
                "tenant_id": "fabrikam.com", "client_id": client_id, "sign_in": "device_code"}})
            msal_app.remove_account.assert_called_once_with({"username": "admin@contoso.com"})
            self.assertEqual(c.get("/api/auth/status").json()["tenant"], "fabrikam.com")
            self.assertIn("tenant_id: fabrikam.com", config.read_text())

    def test_environment_overrides_intune_settings(self):
        client_id = "11111111-2222-3333-4444-555555555555"
        with clean_env(MACPKG_TENANT_ID="env.example.com", MACPKG_CLIENT_SECRET="s3cret"), \
                mock.patch("macpackager.web.api_common.installer_identities", return_value=[]):
            s = self.client.put("/api/settings", headers=H, json={"intune": {
                "tenant_id": "contoso.onmicrosoft.com", "client_id": client_id}}).json()["intune"]
        self.assertEqual((s["tenant_id"], s["env"], s["app_only"]),
                         ("contoso.onmicrosoft.com", {"tenant_id": "env.example.com"}, True))
        text = (self.tmp / "config.yaml").read_text()
        self.assertIn("tenant_id: contoso.onmicrosoft.com", text)     # the file keeps its own value
        self.assertNotIn("s3cret", text)                              # the secret is never written

    # -- jobs ---------------------------------------------------------------------------
    def test_job_events_logs_failure_and_resume(self):
        jobs = self.app.state.ctx.jobs

        def work(reporter):
            reporter.log("step one")
            log.info("engine log line")          # captured from the logging module
            with reporter.task("encrypting", 10) as t:
                t.advance(10)
            raise PackagingError("boom")

        job = jobs.submit("build", "Build Demo", work, project="demo")
        self.assertTrue(job.wait(5))
        events = sse_events(self.client, f"/api/jobs/{job.id}/events")
        msgs = [e.get("message") for k, e in events if k == "log"]
        self.assertEqual(msgs, ["step one", "engine log line"])
        self.assertIn("progress", [k for k, _ in events])
        self.assertEqual(events[-2][1], {**events[-2][1], "status": "failed", "error": "boom"})

        # reconnect after the 3rd event: only later events are replayed
        resumed = sse_events(self.client, f"/api/jobs/{job.id}/events", headers={"Last-Event-ID": "2"})
        self.assertEqual(resumed[0][1]["seq"], 3)

        summary = self.client.get(f"/api/jobs/{job.id}").json()
        self.assertEqual((summary["status"], summary["error"], summary["project"]), ("failed", "boom", "demo"))
        self.assertEqual(self.client.get("/api/jobs").json()[0]["id"], job.id)
        self.assertEqual(self.client.get("/api/jobs/nope").status_code, 404)

    def test_jobs_run_one_at_a_time(self):
        import threading
        jobs = self.app.state.ctx.jobs
        gate, running = threading.Event(), []

        def slow(reporter):
            running.append(1)
            gate.wait(5)
            return {"n": len(running)}

        a = jobs.submit("build", "A", slow)
        b = jobs.submit("build", "B", lambda r: {"n": len(running)})
        self.assertFalse(b.wait(0.3))
        self.assertEqual(b.status, "queued")
        gate.set()
        self.assertTrue(b.wait(5))
        self.assertEqual((a.result, b.result), ({"n": 1}, {"n": 1}))

    def test_cancel_a_running_and_a_queued_job(self):
        jobs, started = self.app.state.ctx.jobs, threading.Event()

        def slow(reporter):
            started.set()
            run(["/bin/sleep", "20"])

        a = jobs.submit("build", "A", slow, can_cancel=True)
        b = jobs.submit("build", "B", lambda r: self.fail("ran although it was cancelled"), can_cancel=True)
        self.assertTrue(started.wait(5))
        self.assertTrue(self.client.get(f"/api/jobs/{a.id}").json()["cancellable"])
        for job in (b, a):
            self.assertEqual(self.client.post(f"/api/jobs/{job.id}/cancel", headers=H).status_code, 200)
            self.assertTrue(job.wait(5))
            self.assertEqual((job.status, job.error, job.summary()["cancellable"]), ("cancelled", None, False))
        self.assertIsNone(b.started)
        self.assertEqual(self.client.post(f"/api/jobs/{a.id}/cancel", headers=H).status_code, 409)
        self.assertEqual(self.client.post("/api/jobs/nope/cancel", headers=H).status_code, 404)
        after = jobs.submit("build", "C", lambda r: 1)           # the worker goes on
        self.assertTrue(after.wait(5))
        self.assertEqual(after.status, "succeeded")

    def test_a_job_past_the_point_of_no_return_is_not_cancelled(self):
        jobs, closed, go = self.app.state.ctx.jobs, threading.Event(), threading.Event()

        def work(reporter):
            no_longer_cancellable()
            closed.set()
            go.wait(5)
            check_cancelled()
            return "done"

        job = jobs.submit("publish", "P", work, can_cancel=True)
        fixed = jobs.submit("delete", "D", lambda r: 1)         # a kind that can't be cancelled at all
        self.assertTrue(closed.wait(5))
        self.assertFalse(job.summary()["cancellable"])
        for j in (job, fixed):
            self.assertEqual(self.client.post(f"/api/jobs/{j.id}/cancel", headers=H).status_code, 409)
        go.set()
        self.assertTrue(job.wait(5))
        self.assertEqual((job.status, job.result), ("succeeded", "done"))
        self.assertIn(("cancellable", False), [(e["kind"], e.get("value")) for e in job.events_since(0)[0]])

    # -- settings -----------------------------------------------------------------------
    def test_settings(self):
        with mock.patch("macpackager.web.api_common.installer_identities",
                        return_value=["Developer ID Installer: Contoso (TEAM1)"]):
            s = self.client.get("/api/settings").json()
            self.assertEqual(s["signing"], {"identity": None, "sign_by_default": False})
            self.assertEqual(s["identities"], ["Developer ID Installer: Contoso (TEAM1)"])
            r = self.client.put("/api/settings", headers=H, json={"signing": {"sign_by_default": True}})
            self.assertEqual(r.status_code, 400)
            r = self.client.put("/api/settings", headers=H, json={"signing": {
                "identity": "Developer ID Installer: Contoso (TEAM1)", "sign_by_default": True}})
            self.assertEqual(r.json()["signing"]["sign_by_default"], True)
        self.assertIn("sign_by_default: true", (self.tmp / "config.yaml").read_text())

    def test_projects_folder_setting_switches_at_once(self):
        from macpackager.web.app import create_app
        start, synced = self.tmp / "start", self.tmp / "OneDrive - Contoso" / "Packaging"
        synced.mkdir(parents=True)
        make_project(synced, "demo")
        (self.tmp / "file").write_text("")
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        config = self.tmp / "config.yaml"
        app = create_app(start, TOKEN, provider_factory=lambda on_device_code, **_: FakeProvider(on_device_code),
                         projects_source="default")
        app.state.config_path = config
        app.state.browse_roots = [self.tmp.resolve()]
        ctx = app.state.ctx
        with TestClient(app, base_url=BASE) as c, \
                mock.patch("macpackager.web.api_common.installer_identities", return_value=[]), \
                mock.patch("macpackager.web.api_common.default_projects_dir", return_value=start.resolve()):
            c.cookies.set("macpkg_session", TOKEN)

            def put(value, **more):
                return c.put("/api/settings", headers=H, json={"projects_dir": value, **more})

            self.assertEqual(c.get("/api/settings").json()["projects_dir"], {
                "path": str(start.resolve()), "exists": False, "source": "default", "stored": None,
                "default": str(start.resolve())})
            self.assertFalse(c.get("/api/info").json()["projects_dir_exists"])
            self.assertEqual(c.get("/api/macos/projects").json(), [])

            # a typo must not become a new folder; the web API stays inside the browse roots
            for bad in ("projects", str(self.tmp / "missing"), str(self.tmp / "file"), outside.name):
                self.assertEqual(put(bad).status_code, 400, bad)
            self.assertFalse(config.exists())
            self.assertEqual(ctx.projects_dir, start.resolve())

            # not while a build or publish works in the current folder (a waiting sign-in is fine)
            gate = threading.Event()
            self.addCleanup(gate.set)
            job = ctx.jobs.submit("build", "Busy", lambda reporter: gate.wait(5))
            r = put(str(synced))
            self.assertEqual((r.status_code, config.exists()), (400, False))
            self.assertIn("job is running", r.json()["detail"])
            gate.set()
            self.assertTrue(job.wait(5))

            s = put(f" {synced} ").json()["projects_dir"]
            self.assertEqual(s, {"path": str(synced.resolve()), "exists": True, "source": "config",
                                 "stored": str(synced), "default": str(start.resolve())})
            self.assertIn("projects_dir:", config.read_text())
            info = c.get("/api/info").json()
            self.assertEqual((info["projects_dir"], info["projects_dir_exists"]), (str(synced.resolve()), True))
            self.assertEqual([p["name"] for p in c.get("/api/macos/projects").json()], ["demo"])
            self.assertEqual(c.get("/api/macos/projects/demo").json()["path"], str((synced / "demo").resolve()))

            # the folder went away (sync client stopped): other settings can still be saved
            hidden = synced.rename(synced.parent / "Packaging.offline")
            r = put(str(synced), identifier_prefix="com.contoso.pkg")
            self.assertEqual((r.status_code, r.json()["projects_dir"]["exists"]), (200, False))
            hidden.rename(synced)

            # empty: back to the default
            s = put("").json()["projects_dir"]
            self.assertEqual((s["path"], s["source"], s["stored"]), (str(start.resolve()), "default", None))
            self.assertNotIn("projects_dir", config.read_text())
            self.assertEqual(c.get("/api/macos/projects").json(), [])

    def test_projects_folder_from_flag_or_environment_stays(self):
        # WebBase's app got its folder explicitly, like `macpackager ui --projects-dir`.
        other = self.tmp / "other"
        other.mkdir()
        with mock.patch("macpackager.web.api_common.installer_identities", return_value=[]):
            s = self.client.get("/api/settings").json()["projects_dir"]
            self.assertEqual((s["source"], s["path"]), ("flag", str((self.tmp / "projects").resolve())))
            s = self.client.put("/api/settings", headers=H, json={"projects_dir": str(other)}).json()["projects_dir"]
        self.assertEqual((s["source"], s["path"], s["stored"]),
                         ("flag", str((self.tmp / "projects").resolve()), str(other)))   # stored for the next run
        self.assertEqual(self.app.state.ctx.projects_dir, (self.tmp / "projects").resolve())

    # -- file browser ----------------------------------------------------------------------
    def test_fs_browse(self):
        (self.tmp / "Downloads").mkdir()
        (self.tmp / "Downloads" / "Firefox 134.dmg").write_bytes(b"x" * 10)
        (self.tmp / "Downloads" / "Some.app" / "Contents").mkdir(parents=True)
        (self.tmp / "Downloads" / "notes.txt").write_text("hi")
        (self.tmp / "Downloads" / "sub").mkdir()
        (self.tmp / "Downloads" / ".hidden").write_text("")

        r = self.client.get("/api/fs/browse").json()  # defaults to ~/Downloads
        self.assertEqual(Path(r["path"]), (self.tmp / "Downloads").resolve())
        self.assertEqual([(e["name"], e["type"]) for e in r["entries"]],
                         [("sub", "dir"), ("Firefox 134.dmg", "installer"), ("notes.txt", "file"),
                          ("Some.app", "installer")])
        self.assertEqual(Path(r["parent"]), self.tmp.resolve())
        self.assertEqual(self.client.get("/api/fs/browse", params={"path": "/etc"}).status_code, 403)
        self.assertEqual(self.client.get("/api/fs/browse",
                                         params={"path": str(self.tmp / "Downloads" / "..." )}).status_code, 404)
        self.assertIsNone(self.client.get("/api/fs/browse", params={"path": str(self.tmp)}).json()["parent"])


if __name__ == "__main__":
    unittest.main()


GROUP = "4e8fe112-6d0c-43b4-86fe-fdb8030a37f4"


def make_project(root: Path, name: str, app_id: str = "", extra: str = "") -> Path:
    d = root / name
    (d / "files").mkdir(parents=True)
    (d / "scripts").mkdir()
    (d / "src.pkg").write_bytes(b"fake vendor pkg")
    (d / "files" / "pref.plist").write_text("<plist/>")
    (d / "scripts" / "intune-post.sh").write_text("#!/bin/sh\necho hi\n")
    (d / "recipe.yaml").write_text(f"""\
name: {name.title()}
source: src.pkg
identifier: com.example.pkg.{name}
files:
  - src: files/pref.plist
    dest: /Library/Preferences/pref.plist
    mode: "0644"
intune:
  displayName: {name.title()} App
  publisher: Example
  description: test
  {"appId: " + app_id if app_id else ""}
  postInstallScript: scripts/intune-post.sh
  assignments:
    - intent: required
      group: "{GROUP}"
{extra}""")
    return d


class FakeGraph:
    def __init__(self):
        self.calls = []
        self.committed = False
        self.token_provider = lambda: "token"

    def post(self, path, body):
        self.calls.append(("POST", path))
        if path.endswith("/files"):
            return {"id": "f1"}
        if path.endswith("/commit"):
            self.committed = True
        if path.endswith("/contentVersions"):
            return {"id": "1"}
        if path.endswith("/deviceAppManagement/mobileApps"):
            return {"id": "11111111-2222-3333-4444-555555555555"}
        return None

    def patch(self, path, body):
        self.calls.append(("PATCH", path))

    def get(self, path, headers=None):
        if "/files/" in path:
            return {"uploadState": "commitFileSuccess" if self.committed else "azureStorageUriRequestSuccess",
                    "azureStorageUri": "https://blob/x?sas=1"}
        return {"id": path.rsplit("/", 1)[-1], "displayName": "Demo App", "primaryBundleVersion": "2.0.6",
                "publishingState": "published", "secret": "not exposed"}


class MacosApiTest(WebBase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.projects.mkdir()
        make_project(self.projects, "demo")
        make_project(self.projects, "broken", extra="bogus: [\n")
        (self.projects / "not-a-project").mkdir()

    def fake_build(self, project, out_dir, keep_workdir=False, sign_identity=None, progress=None):
        from macpackager.builder import BuildResult
        from macpackager.sources import BundleInfo
        out_dir.mkdir(parents=True, exist_ok=True)
        pkg = out_dir / f"{project.name}-2.0.6.pkg"
        pkg.write_bytes(b"x" * 2048)
        return BuildResult(pkg, "2.0.6", [BundleInfo("com.example.demo", "2.0.6", "/Applications/Demo.app")],
                           project.identifier, components=["c.pkg"])

    def test_list_and_detail(self):
        items = self.client.get("/api/macos/projects").json()
        self.assertEqual([i["name"] for i in items], ["broken", "demo"])
        broken, demo = items
        d0 = self.client.get("/api/macos/projects/demo").json()["recipe"]
        self.assertEqual(broken["status"], "error")
        self.assertIn("invalid recipe", broken["message"])
        self.assertEqual((demo["status"], demo["display_name"], demo["app_id"]), ("new", "Demo App", None))
        self.assertEqual((demo["publisher"], demo["identifier"]), (d0["intune"]["publisher"], d0["identifier"]))

        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual(d["recipe"]["intune"]["assignments"][0]["group"], GROUP)
        self.assertEqual(d["source"]["kind"], "pkg")
        self.assertEqual(d["files"][0]["mode"], "0644")
        self.assertEqual(d["files"][0]["rel"], "files/pref.plist")
        self.assertEqual(d["scripts"]["intune_post"]["rel"], "scripts/intune-post.sh")
        self.assertIsNone(d["scripts"]["preinstall"])
        self.assertEqual(d["signing"]["identity"], None)
        self.assertIn("name: Demo", d["yaml"])
        self.assertIsNotNone(self.client.get("/api/macos/projects/broken").json()["error"])

        s = self.client.get("/api/macos/projects/demo/scripts/intune_post").json()
        self.assertIn("echo hi", s["content"])
        self.assertEqual(self.client.get("/api/macos/projects/demo/scripts/preinstall").status_code, 404)
        self.assertEqual(self.client.get("/api/macos/projects/demo/icon").status_code, 404)

    def test_project_names_are_confined(self):
        self.assertEqual(self.client.get("/api/macos/projects/%2E%2E").status_code, 400)
        self.assertEqual(self.client.get("/api/macos/projects/.hidden").status_code, 400)
        self.assertEqual(self.client.get("/api/macos/projects/not-a-project").status_code, 404)
        self.assertEqual(self.client.get("/api/macos/projects/nope").status_code, 404)

    def test_build_job(self):
        from macpackager import workflow
        with mock.patch.object(workflow, "build", side_effect=self.fake_build):
            job = self.client.post("/api/macos/projects/demo/build", headers=H, json={"sign": False}).json()
            events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
        self.assertEqual(events[-2][1]["status"], "succeeded")
        result = events[-2][1]["result"]
        self.assertEqual((result["pkg"], result["version"], result["size"]), ("Demo-2.0.6.pkg", "2.0.6", 2048))
        stages = [(e["stage"], e["status"]) for k, e in events if k == "stage"]
        self.assertEqual(stages, [("build", "start"), ("build", "done")])
        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual(d["dist"][0]["name"], "Demo-2.0.6.pkg")
        self.assertEqual(self.client.post("/api/macos/projects/broken/build", headers=H).status_code, 400)

    def test_publish_job_creates_app_and_saves_app_id(self):
        from macpackager import workflow
        from macpackager.intune import content
        graph = FakeGraph()
        ctx = self.app.state.ctx
        with mock.patch.object(workflow, "build", side_effect=self.fake_build), \
                mock.patch.object(ctx.auth, "graph", return_value=graph), \
                mock.patch.object(content.time, "sleep", lambda s: None), \
                mock.patch.object(content.requests, "put", return_value=mock.Mock(ok=True)):
            job = self.client.post("/api/macos/projects/demo/publish", headers=H, json={}).json()
            events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
        status = events[-2][1]
        self.assertEqual(status["status"], "succeeded", status)
        new_id = "11111111-2222-3333-4444-555555555555"
        self.assertEqual((status["result"]["app_id"], status["result"]["created"]), (new_id, True))
        self.assertTrue(status["result"]["app_id_saved"])
        self.assertIn(new_id, status["result"]["portal_url"])
        kinds = [k for k, _ in events]
        self.assertIn("build_result", kinds)
        self.assertEqual({e["stage"] for k, e in events if k == "progress"}, {"encrypting", "uploading"})

        demo = [i for i in self.client.get("/api/macos/projects").json() if i["name"] == "demo"][0]
        self.assertEqual((demo["status"], demo["app_id"], demo["version"]), ("published", new_id, "2.0.6"))

        d = self.client.get("/api/macos/projects/demo").json()
        self.assertEqual([(u["version"], u["content_version"], u["pkg"], u["kept"]) for u in d["uploads"]],
                         [("2.0.6", "1", "Demo-2.0.6.pkg", True)])
        self.assertNotIn("history", d["state"])
        self.assertEqual(d["state"]["bundle_id"], "com.example.demo")

        # change a payload file -> "changed"
        (self.projects / "demo" / "files" / "pref.plist").write_text("<plist>new</plist>")
        demo = [i for i in self.client.get("/api/macos/projects").json() if i["name"] == "demo"][0]
        self.assertEqual(demo["status"], "changed")

        with mock.patch.object(ctx.auth, "graph", return_value=graph):
            app = self.client.get("/api/macos/projects/demo/intune").json()
        self.assertEqual((app["id"], app["primaryBundleVersion"]), (new_id, "2.0.6"))
        self.assertNotIn("secret", app)

    def test_missing_installer(self):
        from macpackager import workflow
        from macpackager.intune import content
        demo = lambda: [i for i in self.client.get("/api/macos/projects").json() if i["name"] == "demo"][0]  # noqa: E731
        src = self.projects / "demo" / "src.pkg"
        graph, ctx = FakeGraph(), self.app.state.ctx

        # never published: nothing can be done without the file, and both buttons say so at once
        kept = src.read_bytes()
        src.unlink()
        self.assertEqual(demo()["status"], "error")
        self.assertIn("installer not found", demo()["message"])
        for action in ("build", "publish"):
            r = self.client.post(f"/api/macos/projects/demo/{action}", headers=H, json={})
            self.assertEqual(r.status_code, 400, action)
            self.assertIn("Choose it again", r.json()["detail"])
        self.assertEqual(self.client.get("/api/jobs").json(), [])

        # published, then the installer goes away: metadata and assignments can still be published
        src.write_bytes(kept)
        with mock.patch.object(workflow, "build", side_effect=self.fake_build), \
                mock.patch.object(ctx.auth, "graph", return_value=graph), \
                mock.patch.object(content.time, "sleep", lambda s: None), \
                mock.patch.object(content.requests, "put", return_value=mock.Mock(ok=True)):
            job = self.client.post("/api/macos/projects/demo/publish", headers=H, json={}).json()
            self.assertTrue(ctx.jobs.get(job["id"]).wait(5))
            src.unlink()
            listed = demo()
            self.assertEqual(listed["status"], "nosource")
            self.assertIn("Publish still updates metadata and assignments", listed["message"])
            detail = self.client.get("/api/macos/projects/demo").json()
            self.assertEqual((detail["status"], detail["source"]["exists"]), ("nosource", False))
            self.assertEqual(self.client.post("/api/macos/projects/demo/build", headers=H).status_code, 400)
            self.assertEqual(self.client.post("/api/macos/projects/demo/publish", headers=H,
                                              json={"force_upload": True}).status_code, 400)
            graph.calls.clear()
            job = self.client.post("/api/macos/projects/demo/publish", headers=H, json={}).json()
            events = sse_events(self.client, f"/api/jobs/{job['id']}/events")
        status = events[-2][1]
        self.assertEqual((status["status"], status["result"]["uploaded"]), ("succeeded", False))
        self.assertEqual(len(status["result"]["warnings"]), 1)
        warned = [e for k, e in events if k == "log" and e.get("level") == "warning"]
        self.assertTrue(warned and warned[0]["message"].startswith("warning: installer not found"), events)
        self.assertEqual([c[0] for c in graph.calls], ["PATCH", "POST"])

    def test_one_job_per_project(self):
        import threading
        from macpackager import workflow
        gate = threading.Event()

        def slow_build(*a, **kw):
            gate.wait(5)
            return self.fake_build(*a, **kw)

        with mock.patch.object(workflow, "build", side_effect=slow_build):
            first = self.client.post("/api/macos/projects/demo/build", headers=H).json()
            r = self.client.post("/api/macos/projects/demo/build", headers=H)
            self.assertEqual(r.status_code, 409)
            listed = [i for i in self.client.get("/api/macos/projects").json() if i["name"] == "demo"][0]
            self.assertEqual(listed["active_job"]["id"], first["id"])
            gate.set()
            self.assertTrue(self.app.state.ctx.jobs.get(first["id"]).wait(5))

    # -- editing (M3) --------------------------------------------------------------------
    def detail(self):
        return self.client.get("/api/macos/projects/demo").json()

    def test_save_dry_run_and_write(self):
        d = self.detail()
        recipe = d["recipe"]
        recipe["intune"]["description"] = "changed"
        recipe["scripts"] = {"postinstall": "scripts/postinstall.sh"}
        body = {"recipe": recipe, "scripts": {"scripts/postinstall.sh": "#!/bin/sh\r\nexit 0"},
                "expected_sha": d["yaml_sha"]}
        r = self.client.put("/api/macos/projects/demo?dry_run=true", headers=H, json=body).json()
        self.assertTrue(r["valid"], r)
        self.assertTrue(r["changed"])
        self.assertEqual(r["warnings"], [])
        gone = {**body, "recipe": {**recipe, "source": "source/Gone.pkg"}}
        r2 = self.client.put("/api/macos/projects/demo?dry_run=true", headers=H, json=gone).json()
        self.assertTrue(r2["valid"])                      # saving is allowed; building is what needs the file
        self.assertIn("installer not found: source/Gone.pkg", r2["warnings"][0])
        files = {x["file"]: x for x in r["diffs"]}
        self.assertIn("+  description: changed", files["recipe.yaml"]["lines"])
        self.assertTrue(files["scripts/postinstall.sh"]["new"])
        script = self.projects / "demo" / "scripts" / "postinstall.sh"
        self.assertFalse(script.exists())                       # dry run leaves no trace

        saved = self.client.put("/api/macos/projects/demo", headers=H, json=body).json()
        self.assertEqual(saved["recipe"]["intune"]["description"], "changed")
        self.assertEqual(script.read_text(), "#!/bin/sh\nexit 0\n")
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        self.assertNotEqual(saved["yaml_sha"], d["yaml_sha"])

        # stale sha -> 409, nothing written
        body["recipe"]["intune"]["description"] = "again"
        r = self.client.put("/api/macos/projects/demo", headers=H, json=body)
        self.assertEqual(r.status_code, 409)
        self.assertIn("description: changed", (self.projects / "demo" / "recipe.yaml").read_text())

    def test_invalid_save_rolls_back_scripts(self):
        d = self.detail()
        recipe = d["recipe"]
        recipe["files"][0]["mode"] = "999"                       # invalid mode
        recipe["scripts"] = {"preinstall": "scripts/pre.sh"}
        body = {"recipe": recipe, "scripts": {"scripts/pre.sh": "#!/bin/sh\n",
                                              "scripts/intune-post.sh": "#!/bin/sh\necho changed\n"},
                "expected_sha": d["yaml_sha"]}
        r = self.client.put("/api/macos/projects/demo?dry_run=true", headers=H, json=body).json()
        self.assertFalse(r["valid"])
        self.assertIn("mode", r["error"])
        r = self.client.put("/api/macos/projects/demo", headers=H, json=body)
        self.assertEqual(r.status_code, 400)
        self.assertFalse((self.projects / "demo" / "scripts" / "pre.sh").exists())
        self.assertEqual((self.projects / "demo" / "scripts" / "intune-post.sh").read_text(), "#!/bin/sh\necho hi\n")
        self.assertEqual(self.detail()["yaml_sha"], d["yaml_sha"])

    def test_scripts_must_stay_in_scripts_folder(self):
        d = self.detail()
        for rel in ("../evil.sh", "files/x.sh", "/tmp/x.sh", "scripts/.hidden.sh"):
            r = self.client.put("/api/macos/projects/demo?dry_run=true", headers=H,
                                json={"recipe": d["recipe"], "scripts": {rel: "x"}})
            self.assertEqual(r.status_code, 400, rel)

    def test_uploads(self):
        def up(kind, name, data=b"data", **params):
            return self.client.post("/api/macos/projects/demo/upload", headers=H,
                                    params={"kind": kind, **params}, files={"file": (name, data)})

        r = up("file", "com.example.plist")
        self.assertEqual(r.json()["rel"], "files/com.example.plist")
        self.assertEqual(up("file", "com.example.plist").status_code, 409)
        self.assertTrue(up("file", "com.example.plist", b"new", overwrite="true").json()["replaced"])
        self.assertEqual((self.projects / "demo" / "files" / "com.example.plist").read_bytes(), b"new")
        self.assertEqual(up("icon", "logo.gif").status_code, 400)
        self.assertEqual(up("icon", "logo.png", b"\x89PNG").json()["rel"], "files/logo.png")
        self.assertEqual(up("source", "App.dmg").json()["rel"], "source/App.dmg")
        self.assertEqual(up("source", "App.zip").json()["rel"], "source/App.zip")
        self.assertEqual(up("source", "App.exe").status_code, 400)
        s = up("script", "post.sh", b"#!/bin/sh\n").json()
        self.assertEqual((self.projects / "demo" / s["rel"]).stat().st_mode & 0o777, 0o755)
        self.assertEqual(up("file", ".hidden").status_code, 400)
        self.assertEqual(up("file", "../../escape.txt").json()["rel"], "files/escape.txt")  # basename only
        self.assertEqual(up("bogus", "x").status_code, 400)
        self.assertEqual(self.client.post("/api/macos/projects/demo/upload", params={"kind": "file"},
                                          files={"file": ("x", b"x")}).status_code, 403)  # no CSRF header

        self.assertEqual(self.client.get("/api/macos/projects/demo/raw", params={"rel": "files/logo.png"}).status_code, 200)
        self.assertEqual(self.client.get("/api/macos/projects/demo/raw", params={"rel": "recipe.yaml"}).status_code, 404)
        f = self.client.get("/api/macos/projects/demo/file", params={"rel": "scripts/intune-post.sh"}).json()
        self.assertIn("echo hi", f["content"])
        self.assertEqual(self.client.get("/api/macos/projects/demo/file", params={"rel": "../broken/recipe.yaml"}).status_code, 400)

    # -- new-package wizard (M4) ----------------------------------------------------------
    def make_app(self, name="Super App", bundle_id="com.acme.superapp", version="4.5"):
        import plistlib
        app = self.tmp / "Downloads" / f"{name}.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "MacOS" / name).write_text("#!/bin/sh\n")
        with (app / "Contents" / "Info.plist").open("wb") as fh:
            plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version,
                           "CFBundleExecutable": name}, fh)
        return app

    def inspect(self, body):
        job = self.client.post("/api/macos/inspect", headers=H, json=body)
        self.assertEqual(job.status_code, 200, job.text)
        events = sse_events(self.client, f"/api/jobs/{job.json()['id']}/events")
        return events[-2][1]

    def test_wizard_with_path_source(self):
        app = self.make_app()
        status = self.inspect({"path": str(app)})
        self.assertEqual(status["status"], "succeeded", status)
        info = status["result"]
        self.assertEqual(info["prefix"], "com.example.pkg")  # derived from the demo projects' identifiers
        s = info["suggested"]
        self.assertEqual((s["name"], s["folder"], s["identifier"]), ("Super App", "superapp", "com.example.pkg.superapp"))
        self.assertFalse(info["uploaded"])

        body = {"folder": "superapp", "name": "Super App", "identifier": s["identifier"], "publisher": "Acme",
                "display_name": "Super App", "description": "", "version": "4.5",
                "source_path": info["source"], "incoming_id": info["incoming_id"]}
        d = self.client.post("/api/macos/projects", headers=H, json=body)
        self.assertEqual(d.status_code, 200, d.text)
        d = d.json()
        self.assertEqual((d["name"], d["status"], d["source"]["path"]), ("superapp", "new", str(app.resolve())))
        self.assertEqual(d["recipe"]["intune"]["publisher"], "Acme")
        self.assertFalse((self.projects / ".incoming" / info["incoming_id"]).exists())   # cleaned up
        # the wizard already looked inside the installer: the payload tree can show the app at once
        self.assertNotIn("contents", info)
        self.assertEqual(d["installer"], {"known": True, "kind": "app", "inner": "Super App.app", "items": [
            {"path": "/Applications/Super App.app", "bundle_id": "com.acme.superapp", "version": "4.5", "build": None}], "signer": None,
            "feed": None, "feed_looked": True})

        # a new download at the same path: unknown again, until it is inspected
        st = app.stat()
        os.utime(app, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        self.assertFalse(self.client.get("/api/macos/projects/superapp").json()["installer"]["known"])
        job = self.client.post("/api/macos/projects/superapp/inspect", headers=H).json()
        self.assertEqual((job["kind"], job["project"]), ("inspect", "superapp"))
        status = sse_events(self.client, f"/api/jobs/{job['id']}/events")[-2][1]
        self.assertEqual((status["status"], status["result"]["inner"]), ("succeeded", "Super App.app"))
        self.assertTrue(self.client.get("/api/macos/projects/superapp").json()["installer"]["known"])
        self.assertFalse(self.client.get("/api/macos/projects/demo").json()["installer"]["known"])
        self.assertIn("superapp", [p["name"] for p in self.client.get("/api/macos/projects").json()])
        self.assertNotIn(".incoming", [p["name"] for p in self.client.get("/api/macos/projects").json()])

        self.assertEqual(self.client.post("/api/macos/projects", headers=H, json=body).status_code, 409)
        # next inspect of the same app suggests a free folder name
        self.assertEqual(self.inspect({"path": str(app)})["result"]["suggested"]["folder"], "superapp-2")

    def test_wizard_copy_source(self):
        app = self.make_app("Copy Me", "com.acme.copyme")
        body = {"folder": "copyme", "name": "Copy Me", "identifier": "com.example.pkg.copyme",
                "source_path": str(app), "copy_source": True}
        d = self.client.post("/api/macos/projects", headers=H, json=body).json()
        self.assertEqual(d["recipe"]["source"], "source/Copy Me.app")
        self.assertTrue((self.projects / "copyme" / "source" / "Copy Me.app" / "Contents" / "Info.plist").is_file())
        self.assertTrue(app.exists())  # copied, not moved

    def test_wizard_with_upload(self):
        r = self.client.post("/api/macos/incoming", headers=H, files={"file": ("Vendor App.pkg", b"pkgdata")})
        self.assertEqual(r.status_code, 200, r.text)
        up = r.json()
        self.assertEqual(self.client.post("/api/macos/incoming", headers=H,
                                          files={"file": ("x.exe", b"z")}).status_code, 400)
        body = {"folder": "vendor", "name": "Vendor App", "identifier": "com.example.pkg.vendor",
                "incoming_id": up["id"]}
        d = self.client.post("/api/macos/projects", headers=H, json=body).json()
        self.assertEqual(d["recipe"]["source"], "source/Vendor App.pkg")
        self.assertEqual((self.projects / "vendor" / "source" / "Vendor App.pkg").read_bytes(), b"pkgdata")
        self.assertFalse((self.projects / ".incoming" / up["id"]).exists())

    def test_wizard_failures_leave_nothing_behind(self):
        r = self.client.post("/api/macos/incoming", headers=H, files={"file": ("A.pkg", b"pkg")})
        up = r.json()
        bad = {"folder": "bad", "name": "A", "identifier": "not valid", "incoming_id": up["id"]}
        self.assertEqual(self.client.post("/api/macos/projects", headers=H, json=bad).status_code, 400)
        self.assertFalse((self.projects / "bad").exists())
        self.assertTrue((self.projects / ".incoming" / up["id"] / "A.pkg").is_file())  # upload given back
        for body in ({"path": "/etc/hosts"}, {"path": str(self.tmp / "nope.dmg")}, {"incoming_id": "../x"}, {}):
            self.assertIn(self.client.post("/api/macos/inspect", headers=H, json=body).status_code, (400, 403, 404), body)
        self.assertEqual(self.client.post("/api/macos/projects", headers=H, json={
            "folder": ".hidden", "name": "x", "identifier": "com.x.y", "source_path": str(self.tmp)}).status_code, 400)
        failed = self.inspect({"path": str(self.make_app("Broken", "") )})
        self.assertEqual(failed["status"], "failed")

    def test_settings_identifier_prefix(self):
        s = self.client.get("/api/settings").json()
        self.assertEqual((s["identifier_prefix"], s["identifier_prefix_suggested"]), (None, "com.example.pkg"))
        self.assertEqual(self.client.put("/api/settings", headers=H, json={"identifier_prefix": "bad prefix!"}).status_code, 400)
        s = self.client.put("/api/settings", headers=H, json={"identifier_prefix": "com.contoso.pkg."}).json()
        self.assertEqual(s["identifier_prefix"], "com.contoso.pkg")
        self.assertEqual(s["signing"]["sign_by_default"], False)       # untouched when omitted
        app = self.make_app("Prefixed", "com.acme.prefixed")
        self.assertEqual(self.inspect({"path": str(app)})["result"]["suggested"]["identifier"], "com.contoso.pkg.prefixed")

    def test_publish_requires_auth_config(self):
        from macpackager.web.app import create_app

        def broken(**_callbacks):
            raise PackagingError("set MACPKG_TENANT_ID and MACPKG_CLIENT_ID (see README)")

        app = create_app(self.projects, TOKEN, provider_factory=broken)
        with TestClient(app, base_url=BASE) as c:
            c.cookies.set("macpkg_session", TOKEN)
            self.assertEqual(c.post("/api/macos/projects/demo/publish", headers=H, json={}).status_code, 503)
