"""Reporter/events and the auth helpers used by the web UI."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager.events import (CallbackReporter, EventReporter, Reporter, as_reporter)  # noqa: E402
from macpackager.intune import auth  # noqa: E402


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
    def __init__(self, accounts, silent):
        self.accounts, self.silent = list(accounts), silent

    def get_accounts(self):
        return self.accounts

    def acquire_token_silent(self, scopes, account):
        return {"access_token": "t"} if self.silent else None

    def remove_account(self, account):
        self.accounts.remove(account)

    def initiate_device_flow(self, scopes):
        return {"user_code": "ABC123", "verification_uri": "https://microsoft.com/devicelogin",
                "message": "go sign in"}

    def acquire_token_by_device_flow(self, flow):
        return {"access_token": "fresh"}


class AuthTest(unittest.TestCase):
    def provider(self, accounts, silent, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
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

    def test_sign_out(self):
        p = self.provider([{"username": "a"}], True)
        p.sign_out()
        self.assertEqual(p.app.get_accounts(), [])

    def test_device_code_goes_to_callback(self):
        flows = []
        p = self.provider([], False, on_device_code=flows.append)
        self.assertEqual(p(), "fresh")
        self.assertEqual(flows[0]["user_code"], "ABC123")

    def test_default_callback_prints_to_stderr(self):
        p = self.provider([], False)
        with mock.patch("sys.stderr") as err:
            p()
        self.assertIn("go sign in", "".join(c.args[0] for c in err.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
