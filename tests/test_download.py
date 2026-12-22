"""An installer from a link (download.py), who signed it (sources.read_signer), and the way
through the project: recipe and state, Update…, the API and the CLI. The links lead to a
small web server on this Mac."""
import hashlib
import io
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import cli, sources  # noqa: E402
from macpackager.download import (check_url, fetch, file_name, host_of, probe, unchanged)  # noqa: E402
from macpackager.project import load_project  # noqa: E402
from macpackager.recipe_io import read_recipe, save_recipe  # noqa: E402
from macpackager.state import load_contents, load_download, load_state, save_state  # noqa: E402
from macpackager.update import apply_update, check_update  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

try:        # `unittest discover -s tests` and `unittest tests.test_download` name the modules differently
    from test_update import APP, BUNDLE, contents, make_pkg
    from test_web import H, WebBase, make_project, sse_events
except ImportError:
    from tests.test_update import APP, BUNDLE, contents, make_pkg
    from tests.test_web import H, WebBase, make_project, sse_events

GOOGLE = {"team_id": "EQHXZ8M8AV", "name": "Google LLC"}


class Site:
    """A web server on 127.0.0.1. routes: path -> dict(body, status, headers, location, short)."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, send_body):
                site.requests.append((self.command, self.path))
                route = site.routes.get(self.path.split("?")[0])
                if route is None:
                    self.send_error(404)
                    return
                if route.get("no_head") and self.command == "HEAD":
                    self.send_error(405)
                    return
                if route.get("location"):
                    self.send_response(302)
                    self.send_header("Location", route["location"])
                    self.end_headers()
                    return
                body = route.get("body", b"")
                self.send_response(route.get("status", 200))
                self.send_header("Content-Length", str(len(body)))
                for key, value in (route.get("headers") or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if send_body:
                    self.wfile.write(body[:route["short"]] if route.get("short") else body)

            def do_GET(self):
                self._answer(True)

            def do_HEAD(self):
                self._answer(False)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class SiteCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.site = Site()
        self.addCleanup(self.site.close)
        self._dl = tempfile.TemporaryDirectory()
        self.addCleanup(self._dl.cleanup)
        self.scratch = Path(self._dl.name).resolve()

    def serve_pkg(self, path, version="2.0.6", **route):
        pkg = make_pkg(self.scratch / "made" / version, version)
        body = pkg.read_bytes()
        self.site.routes[path] = {"body": body, "headers": {"ETag": f'"{version}"', "Content-Type": "application/octet-stream"},
                                  **route}
        return body


class LinkTest(unittest.TestCase):
    def test_only_https(self):
        self.assertEqual(check_url("  https://example.com/App.dmg \n"), "https://example.com/App.dmg")
        self.assertEqual(check_url("http://127.0.0.1:8000/App.dmg"), "http://127.0.0.1:8000/App.dmg")
        for bad in ("", "example.com/App.dmg", "ftp://example.com/App.dmg", "http://example.com/App.dmg",
                    "file:///Users/x/App.dmg", "https://", "https://exa mple.com/a.dmg",
                    "https://user:secret@example.com/App.dmg"):
            with self.subTest(url=bad), self.assertRaises(PackagingError):
                check_url(bad)
        self.assertEqual(host_of("https://dl.example.com:8443/a/b.pkg?x=1"), "dl.example.com")

    def test_file_name(self):
        def response(url, disposition=None):
            return mock.Mock(url=url, headers={"Content-Disposition": disposition} if disposition else {})

        for url, disposition, expected in (
                ("https://e.com/dl/Super%20App-2.0.dmg", None, "Super App-2.0.dmg"),
                ("https://e.com/download?os=mac", 'attachment; filename="App 3.pkg"', "App 3.pkg"),
                ("https://e.com/download", "attachment; filename*=UTF-8''Caf%C3%A9.dmg", "Café.dmg"),
                ("https://e.com/latest", "attachment; filename=../../etc/evil.pkg", "evil.pkg"),
                ("https://e.com/latest", 'attachment; filename=".hidden.pkg"', "hidden.pkg"),
                ("https://cdn.e.com/files/App.dmg", 'inline; filename="download"', "App.dmg"),   # the name that is an installer
                ("https://e.com/start", None, "start"),
                ("https://e.com/", None, "download")):
            with self.subTest(url=url, disposition=disposition):
                name = file_name(response(url, disposition), url)
                self.assertEqual(name, expected)
                self.assertNotIn("/", name)

    def test_unchanged(self):
        record = {"etag": '"a"', "last_modified": "Mon, 01 Dec 2026 10:00:00 GMT", "size": 10, "final_url": "https://e.com/1.dmg"}
        self.assertIs(unchanged({"etag": '"a"', "size": 10}, record), True)
        self.assertIs(unchanged({"etag": '"b"', "size": 10}, record), False)
        self.assertIs(unchanged({"etag": '"a"', "size": 11}, record), False)          # the size beats the tag
        self.assertIs(unchanged({"last_modified": "Mon, 01 Dec 2026 10:00:00 GMT"}, record), True)
        self.assertIs(unchanged({"last_modified": "Tue, 02 Dec 2026 10:00:00 GMT"}, record), False)
        self.assertIs(unchanged({"final_url": "https://e.com/2.dmg"}, record), False)   # "latest" leads elsewhere now
        self.assertIsNone(unchanged({"final_url": "https://e.com/1.dmg"}, record))      # the server says nothing
        self.assertIsNone(unchanged({"etag": '"a"'}, None))


class FetchTest(SiteCase):
    def test_a_pkg_with_its_record(self):
        body = self.serve_pkg("/dl/Super%20App.pkg", headers={"ETag": '"v6"', "Last-Modified": "Mon, 01 Dec 2026 10:00:00 GMT"})
        lines = []
        got = fetch(f"{self.site.url}/dl/Super%20App.pkg", self.scratch / "in", lines.append)
        self.assertEqual((got.name, got.size, got.sha256), ("Super App.pkg", len(body), hashlib.sha256(body).hexdigest()))
        self.assertEqual(got.path.read_bytes(), body)
        self.assertEqual((got.etag, got.last_modified), ('"v6"', "Mon, 01 Dec 2026 10:00:00 GMT"))
        self.assertEqual(sorted(p.name for p in (self.scratch / "in").iterdir()), ["Super App.pkg"])
        self.assertNotIn("path", got.record())
        self.assertEqual(got.record()["url"], f"{self.site.url}/dl/Super%20App.pkg")
        self.assertTrue(any("downloading Super App.pkg from 127.0.0.1" in line for line in lines), lines)

    def test_a_link_without_a_file_name(self):
        self.serve_pkg("/files/real.bin")
        self.site.routes["/latest"] = {"location": "/files/real.bin?sig=SECRET&se=2026"}
        got = fetch(f"{self.site.url}/latest?os=mac", self.scratch / "in")
        self.assertEqual(got.name, "real.pkg")                                  # told by its first bytes
        # Where it led is kept without the query string: a signed address is not for keeping.
        self.assertEqual(got.final_url, f"{self.site.url}/files/real.bin")
        self.assertEqual(got.url, f"{self.site.url}/latest?os=mac")             # the link as given stays whole
        self.assertNotIn("SECRET", str(got.record()))
        self.assertEqual(probe(f"{self.site.url}/latest")["final_url"], f"{self.site.url}/files/real.bin")
        self.serve_pkg("/get", headers={"Content-Disposition": 'attachment; filename="Named.pkg"'})
        self.assertEqual(fetch(f"{self.site.url}/get", self.scratch / "in").name, "Named.pkg")
        dmg = b"\0" * 1000 + b"koly" + b"\0" * 508
        self.site.routes["/image"] = {"body": dmg}
        self.assertEqual(fetch(f"{self.site.url}/image", self.scratch / "in").name, "image.dmg")

    def test_what_is_not_an_installer(self):
        self.site.routes.update({
            "/page": {"body": b"<!DOCTYPE html><html>Download starts soon</html>", "headers": {"Content-Type": "text/html"}},
            "/App.dmg": {"body": b"<html>Please sign in</html>", "headers": {"Content-Type": "text/html; charset=utf-8"}},
            "/App.pkg": {"body": b"not a package at all"},
            "/notes.txt": {"body": b"release notes"},
            "/empty.pkg": {"body": b""},
            "/half.pkg": {"body": b"xar!" + b"\0" * 5000, "short": 1000},
            "/away": {"location": "http://example.invalid/App.pkg"},
        })
        for path, words in (("/page", "web page"), ("/App.dmg", "web page"),
                            ("/App.pkg", "not an installer package"), ("/notes.txt", "neither a .dmg, a .pkg nor a .zip"),
                            ("/empty.pkg", "empty file"), ("/half.pkg", "broke off"), ("/gone.pkg", "answered 404"),
                            ("/away", "redirects to a link that is not accepted")):
            with self.subTest(path=path):
                with self.assertRaises(PackagingError) as ctx:
                    fetch(self.site.url + path, self.scratch / "bad")
                self.assertIn(words, str(ctx.exception))
        self.assertEqual(list((self.scratch / "bad").iterdir()), [])            # nothing left behind
        # The redirect off https is refused before anything is sent to where it points.
        with mock.patch("requests.request", wraps=__import__("requests").request) as asked:
            with self.assertRaises(PackagingError):
                fetch(self.site.url + "/away", self.scratch / "bad")
        self.assertEqual([c.args[1] for c in asked.call_args_list], [self.site.url + "/away"])

    def test_messages_keep_the_query_string_out(self):
        with self.assertRaises(PackagingError) as ctx:
            fetch("http://127.0.0.1:9/App.pkg?token=SECRET", self.scratch / "bad")
        self.assertIn("could not reach 127.0.0.1", str(ctx.exception))
        self.assertNotIn("SECRET", str(ctx.exception))

    def test_probe(self):
        body = self.serve_pkg("/files/App-2.pkg", headers={"ETag": '"v2"'})
        self.site.routes["/latest"] = {"location": "/files/App-2.pkg"}
        now = probe(f"{self.site.url}/latest")
        self.assertEqual(now, {"final_url": f"{self.site.url}/files/App-2.pkg", "etag": '"v2"', "last_modified": None,
                               "size": len(body), "name": "App-2.pkg"})
        self.assertEqual([m for m, _ in self.site.requests], ["HEAD", "HEAD"])
        record = fetch(f"{self.site.url}/latest", self.scratch / "in").record()
        self.assertIs(unchanged(probe(f"{self.site.url}/latest"), record), True)
        self.serve_pkg("/files/App-3.pkg", version="3.0", headers={"ETag": '"v3"'})
        self.site.routes["/latest"] = {"location": "/files/App-3.pkg"}
        self.assertIs(unchanged(probe(f"{self.site.url}/latest"), record), False)
        self.site.routes["/files/App-3.pkg"]["no_head"] = True                  # a server that only answers GET
        self.assertEqual(probe(f"{self.site.url}/latest")["etag"], '"v3"')
        with self.assertRaises(PackagingError):
            probe(f"{self.site.url}/nothing")


class SignerTest(unittest.TestCase):
    def test_from_the_tools_output(self):
        pkgutil = ('Package "GoogleChrome.pkg":\n   Status: signed by a developer certificate issued by Apple for distribution\n'
                   '   Notarization: trusted by the Apple notary service\n   Certificate Chain:\n'
                   '    1. Developer ID Installer: Google LLC (EQHXZ8M8AV)\n       Expires: 2027-02-01 22:12:15 +0000\n'
                   '    2. Developer ID Certification Authority\n    3. Apple Root CA\n')
        codesign = ('Executable=/x/Rectangle.app/Contents/MacOS/Rectangle\nIdentifier=com.knollsoft.Rectangle\n'
                    'Authority=Developer ID Application: Ryan Hanson (XSYZ3E4B7D)\n'
                    'Authority=Developer ID Certification Authority\nAuthority=Apple Root CA\nTeamIdentifier=XSYZ3E4B7D\n')
        adhoc = 'Identifier=demo\nSignature=adhoc\nTeamIdentifier=not set\n'

        def tool(stdout=b"", stderr=b""):
            return mock.patch.object(sources.subprocess, "run", return_value=mock.Mock(stdout=stdout, stderr=stderr))

        with tool(stdout=pkgutil.encode()):
            self.assertEqual(sources.read_signer(Path("/x/GoogleChrome.pkg")), GOOGLE)
        with tool(stderr=codesign.encode()):
            self.assertEqual(sources.read_signer(Path("/x/Rectangle.app")), {"team_id": "XSYZ3E4B7D", "name": "Ryan Hanson"})
        with tool(stderr=adhoc.encode()):
            self.assertIsNone(sources.read_signer(Path("/x/Demo.app")))
        with tool(stdout=b'Package "x.pkg":\n   Status: no signature\n'):
            self.assertIsNone(sources.read_signer(Path("/x/x.pkg")))
        with mock.patch.object(sources.subprocess, "run", side_effect=OSError("no such tool")):
            self.assertIsNone(sources.read_signer(Path("/x/x.pkg")))

    def test_an_unsigned_pkg_for_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = make_pkg(Path(tmp), "1.0")
            self.assertIsNone(sources.read_signer(pkg))
            (Path(tmp) / "work").mkdir()
            with sources.open_source(pkg, Path(tmp) / "work") as src:
                self.assertIsNone(sources.describe_contents(src)["signer"])


class ProjectTest(SiteCase):
    def setUp(self):
        super().setUp()
        self.dir = make_project(self.scratch / "projects", "demo", app_id=APP)

    def project(self, **state):
        project = load_project(self.dir)
        if state:
            save_state(project, **state)
        return project

    def test_the_link_in_the_recipe(self):
        self.assertIsNone(self.project().download_url)
        recipe = read_recipe(self.dir)
        save_recipe(self.dir, {**recipe, "download": {"url": "https://example.com/App.dmg"}})
        self.assertEqual(self.project().download_url, "https://example.com/App.dmg")
        text = (self.dir / "recipe.yaml").read_text()
        self.assertIn("source: src.pkg\ndownload:\n  url: https://example.com/App.dmg\nidentifier:", text)
        for bad in ("download: https://example.com/App.dmg", "download:\n  url: http://example.com/App.dmg",
                    "download:\n  url: 5"):
            (self.dir / "recipe.yaml").write_text(text.replace("download:\n  url: https://example.com/App.dmg", bad))
            with self.subTest(bad=bad), self.assertRaises(PackagingError):
                load_project(self.dir)

    def test_update_from_a_link(self):
        self.serve_pkg("/dl/SuperApp.pkg")
        project = self.project(app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        updated_before = load_state(project)["updated"]
        url = f"{self.site.url}/dl/SuperApp.pkg"
        got = fetch(url, self.scratch / "in")
        check = check_update(project, contents("2.0.6"), got.name, download=got.record())
        self.assertEqual((check.relation, check.warnings), ("newer", []))
        project = apply_update(project, got.path, move=True, contents=contents("2.0.6"), download=got.record())
        self.assertEqual((project.source, project.download_url), (self.dir / "source" / "SuperApp.pkg", url))
        self.assertFalse(got.path.exists())
        record = load_download(project)
        self.assertEqual((record["sha256"], record["etag"], record["url"]), (got.sha256, '"2.0.6"', url))
        self.assertEqual(load_state(project)["updated"], updated_before)        # "last upload" is not this
        self.assertEqual(load_contents(project)["items"][0]["version"], "2.0.6")

        # The link still serves that file: said first, and by the checksum, not by the version.
        again = fetch(url, self.scratch / "in")
        check = check_update(project, contents("2.0.6"), again.name, download=again.record())
        self.assertIn("the link serves the same file as at the last download", check.warnings[0])
        # A new file under the same name replaces the one in source/.
        body = self.serve_pkg("/dl/SuperApp.pkg", version="2.0.7")
        newer = fetch(url, self.scratch / "in")
        check = check_update(project, contents("2.0.7"), newer.name, download=newer.record())
        self.assertFalse(any("same file" in w for w in check.warnings), check.warnings)
        project = apply_update(project, newer.path, move=True, contents=contents("2.0.7"), download=newer.record())
        self.assertEqual(project.source.read_bytes(), body)
        self.assertEqual(load_download(project)["etag"], '"2.0.7"')
        self.assertEqual((self.dir / "recipe.yaml").read_text().count("download:"), 1)

    def test_a_file_from_this_mac_keeps_the_link(self):
        recipe = read_recipe(self.dir)
        save_recipe(self.dir, {**recipe, "download": {"url": "https://example.com/latest"}})
        new = make_pkg(self.scratch / "Downloads", "2.0.6")
        project = apply_update(self.project(), new, contents=contents("2.0.6"))
        self.assertEqual((project.source, project.download_url), (new, "https://example.com/latest"))

    def test_signed_by_someone_else(self):
        other = {"team_id": "ABCDE12345", "name": "Somebody Else"}
        project = self.project(app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6", signer=GOOGLE)
        for new_signer, expected in ((GOOGLE, None), (other, "signed by Somebody Else (ABCDE12345), the one so far by "
                                                           "Google LLC (EQHXZ8M8AV)"),
                                     (None, "signed by nobody (unsigned), the one so far by Google LLC (EQHXZ8M8AV)")):
            with self.subTest(signer=new_signer):
                check = check_update(project, {**contents("2.0.6"), "signer": new_signer}, "new.pkg")
                self.assertEqual((check.new_signer, check.current_signer), (new_signer, GOOGLE))
                found = [w for w in check.warnings if "signed by" in w]
                self.assertEqual(len(found), 1 if expected else 0, check.warnings)
                if expected:
                    self.assertIn(expected, found[0])
        # Nothing on record about the installer so far (uploaded before this was kept): nothing to compare.
        project = self.project(signer=None)
        check = check_update(project, {**contents("2.0.6"), "signer": other}, "new.pkg")
        self.assertEqual((check.current_signer, [w for w in check.warnings if "signed by" in w]), (None, []))

    def run_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(cli.logging, "basicConfig"), redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_cli_update(self):
        self.project(app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")
        code, text = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 1)                                               # no link in the recipe, none given
        self.serve_pkg("/dl/SuperApp.pkg")
        url = f"{self.site.url}/dl/SuperApp.pkg"
        code, text = self.run_cli("update", str(self.dir), url)
        self.assertEqual(code, 0, text)
        self.assertIn(f"new:        2.0.6 ({BUNDLE}), newer", text)
        self.assertIn("signed by:  nobody (unsigned)", text)
        project = load_project(self.dir)
        self.assertEqual((project.source, project.download_url), (self.dir / "source" / "SuperApp.pkg", url))
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".download-")], [])

        # Without a link the recipe's is used; the server says that nothing changed, so nothing is downloaded.
        before = len([r for r in self.site.requests if r[0] == "GET"])
        code, text = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 0, text)
        self.assertIn("unchanged:  127.0.0.1 still serves the file downloaded on", text)
        self.assertEqual(len([r for r in self.site.requests if r[0] == "GET"]), before)
        # A server that can't say: downloaded, and the checksum settles it.
        self.site.routes["/dl/SuperApp.pkg"]["headers"] = {}
        save_state(project, download={**load_download(project), "etag": None})
        code, text = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 0, text)
        self.assertIn("nothing to do: the project already has this file", text)
        # A new version behind the same link.
        body = self.serve_pkg("/dl/SuperApp.pkg", version="2.0.7")
        code, text = self.run_cli("update", str(self.dir))
        self.assertEqual(code, 0, text)
        self.assertIn("2.0.7", text)
        self.assertEqual(load_project(self.dir).source.read_bytes(), body)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".download-")], [])

    def test_cli_init(self):
        self.serve_pkg("/dl/SuperApp-2.0.6.pkg")
        url = f"{self.site.url}/dl/SuperApp-2.0.6.pkg"
        target = self.scratch / "projects" / "superapp"
        code, text = self.run_cli("init", url, str(target), "--prefix", "com.acme.pkg")
        self.assertEqual(code, 0, text)
        project = load_project(target)
        self.assertEqual((project.name, project.source, project.download_url, project.identifier),
                         ("Super App", target / "source" / "SuperApp-2.0.6.pkg", url, "com.acme.pkg.superapp"))
        self.assertIn(f"\ndownload:", (target / "recipe.yaml").read_text())
        self.assertEqual(load_download(project)["name"], "SuperApp-2.0.6.pkg")
        self.assertEqual(load_contents(project)["items"][0]["version"], "2.0.6")
        # A link that serves no installer leaves no project behind.
        self.site.routes["/page"] = {"body": b"<html></html>", "headers": {"Content-Type": "text/html"}}
        code, text = self.run_cli("init", f"{self.site.url}/page", str(self.scratch / "projects" / "nothing"))
        self.assertEqual(code, 1)
        self.assertFalse((self.scratch / "projects" / "nothing" / "recipe.yaml").exists())


class DownloadApiTest(SiteCase, WebBase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.dir = make_project(self.projects, "demo", app_id=APP)
        save_state(load_project(self.dir), app_id=APP, version="2.0.5", bundle_id=BUNDLE, content_version="6")

    def inspect(self, body, expect="succeeded"):
        job = self.client.post("/api/macos/inspect", headers=H, json=body)
        self.assertEqual(job.status_code, 200, job.text)
        events = sse_events(self.client, f"/api/jobs/{job.json()['id']}/events")
        status = events[-2][1]
        self.assertEqual(status["status"], expect, status)
        return status.get("result") or status, job.json(), events

    def test_wizard_from_a_link(self):
        body = self.serve_pkg("/dl/SuperApp-2.0.6.pkg")
        url = f"{self.site.url}/dl/SuperApp-2.0.6.pkg"
        info, job, events = self.inspect({"url": url})
        self.assertEqual(job["title"], "Download from 127.0.0.1")
        self.assertTrue(any(k == "progress" and e.get("stage") == "downloading" for k, e in events), events)
        self.assertEqual((info["uploaded"], info["apps"][0]["version"], info["signer"]), (True, "2.0.6", None))
        self.assertEqual((info["download"]["url"], info["download"]["size"]), (url, len(body)))
        self.assertNotIn("path", info["download"])
        r = self.client.post("/api/macos/projects", headers=H, json={
            "folder": "superapp", "name": "Super App", "identifier": "com.acme.pkg.superapp",
            "incoming_id": info["incoming_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["recipe"]["source"], d["recipe"]["download"]), ("source/SuperApp-2.0.6.pkg", {"url": url}))
        self.assertEqual((d["download"]["url"], d["download"]["host"], d["download"]["last"]["sha256"]),
                         (url, "127.0.0.1", hashlib.sha256(body).hexdigest()))
        self.assertEqual((self.projects / "superapp" / "source" / "SuperApp-2.0.6.pkg").read_bytes(), body)
        self.assertFalse((self.projects / ".incoming" / info["incoming_id"]).exists())
        self.assertIsNone(self.client.get("/api/macos/projects/demo").json()["download"])     # a project without a link

    def test_update_from_a_link(self):
        self.serve_pkg("/latest")
        url = f"{self.site.url}/latest"
        info, _, _ = self.inspect({"url": url})
        update = f"/api/macos/projects/demo/update"
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((check["relation"], check["uploaded"], check["download"]["url"], check["installer"]),
                         ("newer", True, url, "latest.pkg"))
        self.assertEqual((check["new_signer"], check["current_signer"]), (None, None))
        d = self.client.post(update, headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertEqual((d["recipe"]["source"], d["recipe"]["download"], d["status"]),
                         ("source/latest.pkg", {"url": url}, "changed"))
        self.assertEqual(d["download"]["last"]["etag"], '"2.0.6"')
        # The same link again, still the same file.
        info, _, _ = self.inspect({"url": url})
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]}).json()
        self.assertIn("same file as at the last download", check["warnings"][0])
        self.assertTrue(check["replaces"])

    def test_first_installer_of_a_handwritten_recipe(self):
        body = self.serve_pkg("/latest")
        url = f"{self.site.url}/latest"
        d = self.projects / "byhand"
        d.mkdir()
        (d / "recipe.yaml").write_text(f"name: By Hand\nsource: source/ByHand.pkg\nidentifier: com.acme.pkg.byhand\n"
                                       f"download:\n  url: {url}\nintune:\n  publisher: Acme\n")
        before = self.client.get("/api/macos/projects/byhand").json()
        self.assertEqual((before["error"], before["app_id"], before["source"]["exists"], before["download"]["url"]),
                         (None, None, False, url))
        self.assertIn("Update… downloads it from the recipe's link", before["message"])
        info, _, _ = self.inspect({"url": url})
        update = "/api/macos/projects/byhand/update"
        check = self.client.post(update + "?dry_run=true", headers=H, json={"incoming_id": info["incoming_id"]})
        self.assertEqual((check.status_code, check.json()["current_from"]), (200, None), check.text)
        r = self.client.post(update, headers=H, json={"incoming_id": info["incoming_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["status"], r.json()["recipe"]["source"]), ("new", "source/latest.pkg"))
        self.assertEqual((d / "source" / "latest.pkg").read_bytes(), body)

    def test_refusals(self):
        for bad in ("http://example.com/App.dmg", "ftp://example.com/App.dmg", "App.dmg"):
            r = self.client.post("/api/macos/inspect", headers=H, json={"url": bad})
            self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.client.post("/api/macos/inspect", json={"url": f"{self.site.url}/x.pkg"}).status_code, 403)
        self.site.routes["/page"] = {"body": b"<html></html>", "headers": {"Content-Type": "text/html"}}
        status, _, _ = self.inspect({"url": f"{self.site.url}/page"}, expect="failed")
        self.assertIn("web page", status["error"])
        incoming = self.projects / ".incoming"
        self.assertEqual([p.name for p in incoming.iterdir()] if incoming.is_dir() else [], [])   # nothing kept


if __name__ == "__main__":
    unittest.main()
