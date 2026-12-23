"""Progress of a build and cancelling it (real packages, no network)."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from macpackager import steps, util, workflow  # noqa: E402
from macpackager.events import EventReporter, Reporter  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.util import Cancelled, CancelToken, PackagingError, cancellable, run  # noqa: E402
from test_core import make_app  # noqa: E402


class RunTest(unittest.TestCase):
    def test_result_and_failure(self):
        self.assertEqual(run(["/bin/cat"], input=b"hello").stdout, b"hello")
        self.assertEqual(run(["/bin/sh", "-c", "exit 3"], check=False).returncode, 3)
        with self.assertRaisesRegex(PackagingError, r"failed \(1\): nope"):
            run(["/bin/sh", "-c", "echo nope >&2; exit 1"])

    def test_cancel_stops_the_command(self):
        token = CancelToken()
        threading.Timer(0.2, token.cancel).start()
        start = time.monotonic()
        with cancellable(token), self.assertRaises(Cancelled):
            run(["/bin/sleep", "20"])
        self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(util._running)
        with cancellable(token):
            with self.assertRaises(Cancelled):                  # nothing new is started
                run(["/usr/bin/true"])
            run(["/usr/bin/true"], interruptible=False)         # but cleaning up still works
        run(["/usr/bin/true"])                                  # and other work isn't concerned

    def test_token(self):
        closed = []
        token = CancelToken(lambda: closed.append(1))
        token.close()
        token.close()
        self.assertEqual((token.cancel(), token.cancelled, closed), (False, False, [1]))
        token = CancelToken()
        token.cancel()
        self.assertRaises(Cancelled, token.close)


class BuildTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.app = make_app(self.tmp / "src")
        (self.app / "Contents" / "Resources").mkdir(exist_ok=True)
        (self.app / "Contents" / "Resources" / "data.bin").write_bytes(os.urandom(60_000_000))
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        self.recipe(self.app)
        self.work = self.tmp / "work"
        self.work.mkdir()
        for patch in (mock.patch.object(util, "POLL", 0.02), mock.patch.object(tempfile, "tempdir", str(self.work))):
            patch.start()
            self.addCleanup(patch.stop)
        self.events = []

    def recipe(self, source):
        (self.proj / "recipe.yaml").write_text(f"name: Demo\nsource: {source}\nidentifier: com.example.pkg.demo\n")

    def bars(self):
        found = {}
        for e in self.events:
            if e.kind == "progress":
                found.setdefault(e.stage, []).append(e.done / e.total)
        return found

    def test_progress(self):
        result = workflow.build_project(load_project(self.proj), EventReporter(self.events.append, min_interval=0))
        bars = self.bars()
        self.assertEqual(list(bars), ["copying", "compressing", "assembling"])
        for label, seen in bars.items():
            self.assertEqual((seen[0], seen[-1], seen), (0, 1, sorted(seen)), label)
        self.assertGreater(len([p for p in bars["compressing"] if 0 < p < 1]), 3, bars["compressing"])

        # a vendor pkg that is passed through is only unpacked (to look inside) and copied
        self.events.clear()
        self.recipe(result.pkg_path)
        workflow.build_project(load_project(self.proj), EventReporter(self.events.append), out_dir=self.tmp / "out2")
        self.assertEqual(list(self.bars()), ["unpacking", "copying"])

    def test_cancel_while_compressing(self):
        dist = self.proj / "dist"
        dist.mkdir()
        (dist / "Demo-1.2.3.pkg").write_text("the package of the last build")
        token, temp_dirs, found = CancelToken(), util._temp_dirs, []

        def sink(event):
            self.events.append(event)
            if event.stage == "compressing" and event.done:
                token.cancel()

        def remember(pid):
            found.extend(temp_dirs(pid))
            return set(found)

        with mock.patch.object(util, "_temp_dirs", remember), cancellable(token), self.assertRaises(Cancelled):
            workflow.build_project(load_project(self.proj), EventReporter(sink, min_interval=0))
        self.assertEqual([p.name for p in dist.iterdir()], ["Demo-1.2.3.pkg"])
        self.assertEqual((dist / "Demo-1.2.3.pkg").read_text(), "the package of the last build")
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertTrue(found)                                  # pkgbuild's own temporary folder ...
        self.assertFalse([p for p in found if p.exists()])      # ... which it would leave behind
        self.assertEqual([(e.stage, e.status) for e in self.events if e.kind == "stage"],
                         [("build", "start"), ("build", "cancelled")])

    def test_cancel_with_a_mounted_image(self):
        dmg = self.tmp / "Demo.dmg"
        subprocess.run(["/usr/bin/hdiutil", "create", "-quiet", "-srcfolder", str(self.app.parent), str(dmg)], check=True)
        self.recipe(dmg)
        token = CancelToken()

        def sink(event):
            if event.stage == "copying":
                token.cancel()

        with cancellable(token), self.assertRaises(Cancelled):
            workflow.build_project(load_project(self.proj), EventReporter(sink, min_interval=0))
        self.assertEqual(list(self.work.iterdir()), [])         # the mount point is gone as well
        self.assertNotIn(str(self.work), subprocess.run(["/sbin/mount"], capture_output=True, text=True).stdout)


class StepsTest(unittest.TestCase):
    def test_compression_ratio(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").write_bytes(os.urandom(3_000_000))
            (Path(tmp) / "b").write_bytes(b"0" * 3_000_000)
            (Path(tmp) / "link").symlink_to("a")
            files = steps._files(Path(tmp))
            self.assertEqual(steps.tree_size(Path(tmp)), 6_000_000)
            self.assertAlmostEqual(steps.compression_ratio(files), 0.5, delta=0.05)
        self.assertEqual(steps.compression_ratio([]), 1.0)

    def test_deliver_to_another_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            built, dest = Path(tmp) / "new.pkg", Path(tmp) / "out" / "Demo.pkg"
            dest.parent.mkdir()
            built.write_text("new")
            dest.write_text("old")
            real = os.replace

            class Elsewhere:
                st_dev = -1
            stat = Path.stat
            token = CancelToken()
            with mock.patch.object(Path, "stat", lambda p, **kw: Elsewhere if p == dest.parent else stat(p, **kw)):
                with mock.patch.object(steps.shutil, "copystat", lambda *a: token.cancel()), cancellable(token), \
                        mock.patch.object(steps.os, "replace", side_effect=lambda *a: util.check_cancelled()):
                    self.assertRaises(Cancelled, steps.deliver, built, dest, Reporter())
                self.assertEqual((dest.read_text(), len(list(dest.parent.iterdir()))), ("old", 1))
                self.assertIs(os.replace, real)
                steps.deliver(built, dest, Reporter())
            self.assertEqual((dest.read_text(), len(list(dest.parent.iterdir()))), ("new", 1))


if __name__ == "__main__":
    unittest.main()
