"""Reporter/events and the auth helpers used by the web UI."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.events import (CallbackReporter, EventReporter, Reporter, as_reporter)  # noqa: E402
from macpackager.intune import auth  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402


class EventsTest(unittest.TestCase):
    def test_event_reporter_emits_structured_events(self):
        events = []
        r = EventReporter(events.append, min_interval=3600)  # throttle everything except start/end
        r.log("hello")
        r.stage("build", "start")
        with r.task("encrypting", 100) as t:
            for _ in range(10):
                t.advance(10)
        kinds = [(e.kind, e.stage, e.done) for e in events]
        self.assertEqual(kinds[0], ("log", None, None))
        self.assertEqual(kinds[1], ("stage", "build", None))
        self.assertEqual(kinds[2], ("progress", "encrypting", 0))      # start
        self.assertEqual(kinds[-1], ("progress", "encrypting", 100))   # end, always sent
        self.assertEqual(len(events), 4)                               # intermediate ones throttled
        self.assertEqual(events[-1].to_dict()["total"], 100)
        self.assertNotIn("message", {k for k, v in events[2].to_dict().items() if v is None})

    def test_task_completes_on_clean_exit_only(self):
        events = []
        r = EventReporter(events.append)
        with r.task("x", 50):
            pass
        self.assertEqual(events[-1].done, 50)
        events.clear()
        with self.assertRaises(ValueError):
            with r.task("x", 50) as t:
                t.advance(10)
                raise ValueError
        self.assertEqual(events[-1].done, 10)

    def test_as_reporter_accepts_legacy_callables(self):
        lines = []
        r = as_reporter(lines.append)
        self.assertIsInstance(r, CallbackReporter)
        r.log("a")
        r("b")
        r.stage("build", "start")  # ignored for plain callbacks
        self.assertEqual(lines, ["a", "b"])
        base = Reporter()
        self.assertIs(as_reporter(base), base)


class FakeMsalApp:
    """silent: True/False for every account, or the set of usernames with a usable refresh token."""

    def __init__(self, accounts, silent):
        self.accounts, self.silent = list(accounts), silent
        self.interactive_calls = []
        self.browser_gate = None          # threading.Event: browser sign-in waits for it
        self.browser_error = None

    def get_accounts(self):
        return self.accounts

    def acquire_token_silent(self, scopes, account):
        ok = self.silent if isinstance(self.silent, bool) else account["username"] in self.silent
        return {"access_token": f"t-{account['username']}"} if ok else None

    def remove_account(self, account):
        self.accounts.remove(account)

    def initiate_device_flow(self, scopes):
        return {"user_code": "ABC123", "verification_uri": "https://microsoft.com/devicelogin",
                "message": "go sign in", "expires_at": time.time() + 900}

    def acquire_token_by_device_flow(self, flow, exit_condition=None):
        self.interactive_calls.append("device_code")
        if exit_condition and exit_condition(flow):
            return {"error": "authorization_pending"}
        return {"access_token": "fresh"}

    def acquire_token_interactive(self, scopes, **kwargs):
        self.interactive_calls.append("browser")
        self.browser_kwargs = kwargs
        if self.browser_gate is not None:
            self.browser_gate.wait(5)
        if self.browser_error is not None:
            raise self.browser_error
        return {"access_token": "from-browser"}


class AuthTest(unittest.TestCase):
    def provider(self, accounts, silent, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        kw.setdefault("on_browser", lambda info: None)
        with mock.patch.object(auth.msal, "PublicClientApplication"):  # avoids network discovery
            p = auth.TokenProvider("contoso", "client", cache_path=Path(tmp.name) / "cache.json", **kw)
        p.app = FakeMsalApp(accounts, silent)
        return p

    def test_status(self):
        acct = {"username": "admin@contoso.com"}
        self.assertEqual(self.provider([acct], True).status(),
                         {"signed_in": True, "mode": "delegated", "account": "admin@contoso.com",
                          "tenant": "contoso"})
        self.assertFalse(self.provider([acct], False).status()["signed_in"])  # refresh token expired
        self.assertEqual(self.provider([], True).status()["account"], None)

    def test_account_of_another_tenant_in_the_cache_is_skipped(self):
        stale, current = {"username": "admin@fabrikam.com"}, {"username": "admin@contoso.com"}
        p = self.provider([stale, current], {"admin@contoso.com"})
        self.assertEqual(p.status()["account"], "admin@contoso.com")
        self.assertEqual(p.silent(), "t-admin@contoso.com")
        self.assertEqual(p(), "t-admin@contoso.com")
        self.assertEqual(p.app.interactive_calls, [])

    def test_sign_out(self):
        p = self.provider([{"username": "a"}], True)
        p.sign_out()
        self.assertEqual(p.app.get_accounts(), [])

    def test_browser_sign_in_is_the_default(self):
        shown, ended = [], []
        p = self.provider([], False, on_browser=shown.append, on_interactive_end=lambda: ended.append(1))
        self.assertEqual(p(), "from-browser")
        self.assertEqual(p.app.interactive_calls, ["browser"])
        self.assertEqual(shown, [{"timeout": auth.BROWSER_TIMEOUT, "redirect_uri": "http://localhost"}])
        self.assertEqual(ended, [1])
        self.assertEqual(p.app.browser_kwargs["prompt"], "select_account")   # never a silent SSO pick
        self.assertEqual(p.app.browser_kwargs["timeout"], auth.BROWSER_TIMEOUT)

    def test_device_code_goes_to_callback(self):
        flows = []
        p = self.provider([], False, on_device_code=flows.append, sign_in="device_code")
        self.assertEqual(p(), "fresh")
        self.assertEqual(flows[0]["user_code"], "ABC123")
        self.assertEqual(p.app.interactive_calls, ["device_code"])

    def test_method_can_be_chosen_per_sign_in(self):
        flows = []
        p = self.provider([], False, on_device_code=flows.append)        # configured: browser
        self.assertEqual(p("device_code"), "fresh")
        self.assertEqual(len(flows), 1)
        p = self.provider([], False, sign_in="device_code")
        self.assertEqual(p("browser"), "from-browser")
        with self.assertRaises(PackagingError):
            p("carrier-pigeon")

    def test_default_callback_prints_to_stderr(self):
        p = self.provider([], False, sign_in="device_code")
        with mock.patch("sys.stderr") as err:
            p()
        self.assertIn("go sign in", "".join(c.args[0] for c in err.write.call_args_list))
        p = self.provider([], False, on_browser=None)
        with mock.patch("sys.stderr") as err:
            p()
        self.assertIn("http://localhost", "".join(c.args[0] for c in err.write.call_args_list))

    def test_browser_sign_in_can_be_cancelled(self):
        ended = []
        p = self.provider([], False, on_interactive_end=lambda: ended.append(1))
        p.app.browser_gate = threading.Event()
        self.addCleanup(p.app.browser_gate.set)
        threading.Timer(0.1, p.cancel_interactive).start()
        began = time.monotonic()
        with self.assertRaises(auth.SignInCancelled):
            p()
        self.assertLess(time.monotonic() - began, 3)      # did not wait for the browser
        self.assertEqual(ended, [1])
        # a cancel does not stick: the next sign-in works
        p.app.browser_gate.set()
        self.assertEqual(p(), "from-browser")

    def test_device_code_sign_in_can_be_cancelled(self):
        p = self.provider([], False, sign_in="device_code", on_device_code=lambda flow: p.cancel_interactive())
        with self.assertRaises(auth.SignInCancelled):
            p()

    def test_browser_errors(self):
        class BrowserInteractionTimeoutError(RuntimeError):
            pass

        p = self.provider([], False)
        p.app.browser_error = BrowserInteractionTimeoutError("User did not complete the flow in time")
        with self.assertRaisesRegex(PackagingError, "AADSTS50011.*http://localhost"):
            p()
        p.app.browser_error = OSError("no loopback")
        with self.assertRaisesRegex(PackagingError, "browser sign-in failed: no loopback"):
            p()

    def test_from_config_reads_file_then_environment(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        client = "11111111-2222-3333-4444-555555555555"

        def make(env):
            with mock.patch.dict("os.environ", env, clear=True), \
                    mock.patch.object(auth.msal, "PublicClientApplication"), \
                    mock.patch.object(auth.msal, "ConfidentialClientApplication"), \
                    mock.patch.object(auth, "CACHE_PATH", Path(tmp.name) / "cache.json"):
                return auth.TokenProvider.from_config(path)

        with self.assertRaisesRegex(PackagingError, "tenant and client id not set"):
            make({})
        path.write_text(f"intune:\n  tenant_id: contoso.onmicrosoft.com\n  client_id: {client}\n")
        p = make({})
        self.assertEqual((p.tenant, p.client_id, p.sign_in, p.confidential),
                         ("contoso.onmicrosoft.com", client, "browser", False))
        p = make({"MACPKG_TENANT_ID": "fabrikam.com", "MACPKG_SIGN_IN": "device_code"})
        self.assertEqual((p.tenant, p.client_id, p.sign_in), ("fabrikam.com", client, "device_code"))
        self.assertTrue(make({"MACPKG_CLIENT_SECRET": "s3cret"}).confidential)
        with self.assertRaisesRegex(PackagingError, "MACPKG_SIGN_IN must be"):
            make({"MACPKG_SIGN_IN": "popup"})
        path.write_text("intune:\n  tenant_id: contoso.onmicrosoft.com\n")
        with self.assertRaisesRegex(PackagingError, "Intune client id not set"):
            make({})


if __name__ == "__main__":
    unittest.main()
