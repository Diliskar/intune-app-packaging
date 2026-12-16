"""Web UI backend (M1): security, auth flow, jobs + SSE, settings, file browser."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from macpackager.util import PackagingError, log  # noqa: E402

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


@unittest.skipIf(TestClient is None, "web extras not installed (pip install -e '.[web,dev]')")
class WebTest(unittest.TestCase):
    def setUp(self):
        from macpackager.web.app import create_app
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.providers = []

        def factory(on_device_code):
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
        c = TestClient(self.app, base_url=BASE)
        return c

    # -- security ------------------------------------------------------------------
    def test_session_cookie_required(self):
        c = self.fresh_client()
        self.assertEqual(c.get("/api/info").status_code, 401)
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

    def test_info(self):
        info = self.client.get("/api/info").json()
        self.assertEqual([p["id"] for p in info["platforms"]], ["macos", "windows"])
        self.assertFalse(info["platforms"][1]["enabled"])

    # -- auth -------------------------------------------------------------------------
    def test_signin_flow_emits_device_code(self):
        st = self.client.get("/api/auth/status").json()
        self.assertEqual((st["configured"], st["signed_in"]), (True, False))
        r = self.client.get("/api/groups?q=mac")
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

        self.assertFalse(self.client.post("/api/auth/signout", headers=H).json()["signed_in"])

    def test_auth_not_configured(self):
        from macpackager.web.app import create_app

        def broken(on_device_code):
            raise PackagingError("set MACPKG_TENANT_ID and MACPKG_CLIENT_ID (see README)")

        app = create_app(self.tmp, TOKEN, provider_factory=broken)
        with TestClient(app, base_url=BASE) as c:
            c.cookies.set("macpkg_session", TOKEN)
            st = c.get("/api/auth/status").json()
            self.assertFalse(st["configured"])
            self.assertIn("MACPKG_TENANT_ID", st["error"])
            r = c.post("/api/auth/signin", headers=H)
            self.assertEqual((r.status_code, r.json()["code"]), (503, "auth_not_configured"))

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
