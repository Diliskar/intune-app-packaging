"""macpackager UI with a pretend Microsoft sign-in and a pretend Graph, for clicking through the page.

usage: serve_fake.py <projects dir> <port> <token>      (run with HOME set to a scratch folder)

- Signed in as admin@contoso.example until the file $HOME/expire appears; an interactive
  sign-in (banner in the page) waits until $HOME/signin-done appears.
- Groups "Mac - Devices", "Mac - Users", "Mac - Everything", "Mac - Empty",
  "Mac - Dynamic devices", "Mac - Pilot users" exist; publishing "works" without a tenant.
- Intune holds three apps for "Import from Intune": Firefox (icon, both scripts, three
  assignments, one of them with a filter), Slack (bare) and Zoom (never uploaded). What a
  publish sends is kept for as long as the server runs, so the Publish preview has something
  to compare with. An app id that starts with "dead" is an app that was deleted in Intune.
- Scope tags: Default, Berlin, Zürich; NO_TAGS=1 refuses to list them, as without the permission.
- SLOW=<seconds> per uploaded block (to catch a publish in the act), SOURCE=config to make
  the projects folder follow Settings.
"""
import sys, time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import uvicorn
from macpackager.intune import content
from macpackager.intune.graph import GraphError
from macpackager.web.app import create_app

G = {n: f"{i}0000000-0000-0000-0000-000000000000" for i, n in enumerate(
    ["Mac - Devices", "Mac - Users", "Mac - Everything", "Mac - Empty", "Mac - Dynamic devices", "Mac - Pilot users"], 1)}
MEMBERS = {"Mac - Devices": ["device"] * 14, "Mac - Users": ["user"] * 12, "Mac - Everything": ["user"] * 3 + ["device"] * 5,
           "Mac - Empty": [], "Mac - Pilot users": ["user"]}
NAMES = {v: k for k, v in G.items()}


import base64, os, struct, threading, zlib


def _png(rgb, size=64):
    """A one-colour PNG, so an imported icon is something to look at."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(rgb) * size for _ in range(size))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _b64(data): return base64.b64encode(data).decode()
def _target(kind, group=None, filter_type="none"):
    return {"@odata.type": f"#microsoft.graph.{kind}", "groupId": G.get(group),
            "deviceAndAppManagementAssignmentFilterId": "f-1" if filter_type != "none" else None,
            "deviceAndAppManagementAssignmentFilterType": filter_type}
def _app(n, name, publisher, bundle, version, **over):
    return {"@odata.type": "#microsoft.graph.macOSPkgApp", "id": f"{n}{n}{n}{n}{n}{n}{n}{n}-aaaa-bbbb-cccc-dddddddddddd",
            "displayName": name, "publisher": publisher, "description": f"{name} for all Macs.\nManaged by IT.",
            "primaryBundleId": bundle, "primaryBundleVersion": version, "fileName": f"{name}-{version}.pkg",
            "committedContentVersion": "3", "publishingState": "published", "ignoreVersionDetection": False,
            "lastModifiedDateTime": "2026-12-18T09:30:00Z", "isAssigned": True, "largeIcon": None,
            "preInstallScript": None, "postInstallScript": None, "informationUrl": None, "privacyInformationUrl": None,
            "roleScopeTagIds": ["0"], "owner": "", "developer": "", "notes": "",
            "minimumSupportedOperatingSystem": {"v12_0": False, "v13_0": True, "v14_0": False}, "assignments": [], **over}
APPS = {a["id"]: a for a in (
    _app("b", "Firefox", "Mozilla", "org.mozilla.firefox", "134.0.2", owner="IT Workplace",
         informationUrl="https://www.mozilla.org/firefox/", roleScopeTagIds=["2"],
         largeIcon={"type": "image/png", "value": _b64(_png((230, 96, 0)))},
         preInstallScript={"scriptContent": _b64(b"#!/bin/zsh\npkill -x firefox || true\nexit 0\n")},
         postInstallScript={"scriptContent": _b64(b"#!/bin/zsh\necho installed\nexit 0\n")},
         assignments=[{"intent": "required", "target": _target("groupAssignmentTarget", "Mac - Devices", "include")},
                      {"intent": "available", "target": _target("allLicensedUsersAssignmentTarget")},
                      {"intent": "required", "target": _target("exclusionGroupAssignmentTarget", "Mac - Pilot users")}]),
    _app("c", "Slack", "Slack Technologies", "com.tinyspeck.slackmacgap", "4.41.105"),
    _app("d", "Zoom", "Zoom Video Communications", "us.zoom.xos", "6.3.0", committedContentVersion=None,
         publishingState="notPublished", fileName=None, isAssigned=False))}
from macpackager.util import PackagingError
HOME = Path(os.environ["HOME"])


class Provider:
    """Signed in until the file ~/expire appears; an interactive sign-in waits for ~/signin-done."""
    signed_in, sign_in = True, "browser"
    def __init__(self, **cb): self.cb = cb; self._cancel = threading.Event()
    def _flags(self):
        if (HOME / "expire").exists():
            Provider.signed_in = False
            (HOME / "expire").unlink()
    def __call__(self, method=None):
        self._flags()
        if Provider.signed_in: return "token"
        self._cancel.clear()
        if (method or self.sign_in) == "browser": self.cb["on_browser"]({"timeout": 300, "redirect_uri": "http://localhost"})
        else: self.cb["on_device_code"]({"user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin", "message": "x", "expires_in": 900})
        try:
            while not (HOME / "signin-done").exists():
                if self._cancel.wait(0.1): raise PackagingError("sign-in cancelled")
        finally:
            self.cb["on_interactive_end"]()
        (HOME / "signin-done").unlink()
        Provider.signed_in = True
        return "token"
    def status(self):
        self._flags()
        return {"signed_in": self.signed_in, "mode": "delegated", "account": "admin@contoso.example" if self.signed_in else None, "tenant": "contoso"}
    def silent(self):
        self._flags()
        return "token" if self.signed_in else None
    def sign_out(self): Provider.signed_in = False
    def cancel_interactive(self): self._cancel.set()


class Graph:
    token_provider = staticmethod(lambda: "token")
    committed, deleted = False, set()
    def _err(self, status):
        return GraphError(SimpleNamespace(status_code=status, json=lambda: {"error": {"code": "Request_ResourceNotFound", "message": "not found"}},
                                          request=SimpleNamespace(method="GET"), url="x", text=""))
    def _group(self, name):
        dyn = name == "Mac - Dynamic devices"
        return {"id": G[name], "displayName": name, "description": None, "groupTypes": ["DynamicMembership"] if dyn else [],
                "membershipRule": '(device.deviceOSType -eq "MacMDM")' if dyn else None}
    def get(self, path, headers=None):
        if "/files/" in path:
            return {"uploadState": "commitFileSuccess" if Graph.committed else "azureStorageUriRequestSuccess", "azureStorageUri": "https://blob/x?sas=1"}
        if "transitiveMembers" in path:
            return {"value": [{"@odata.type": f"#microsoft.graph.{t}", "id": str(i)} for i, t in enumerate(MEMBERS[NAMES[path.split('/')[2]]])]}
        if path.startswith("/groups?$search="):
            q = path.split("displayName%3A")[1].split("%22")[0].replace("%20", " ").lower()
            return {"value": [self._group(n) for n in G if any(w.lower().startswith(q) for w in n.replace("-", " ").split()) or n.lower().startswith(q)]}
        if path.startswith("/groups?$filter="):
            name = path.split("eq '")[1].split("'")[0].replace("%20", " ").replace("%2D", "-")
            return {"value": [self._group(n) for n in G if n == name]}
        if path.startswith("/groups/"):
            gid = path.split("/")[2].split("?")[0]
            if gid not in NAMES: raise self._err(404)
            return self._group(NAMES[gid])
        app_id = path.rsplit("/", 1)[-1]
        if app_id.startswith("dead") or app_id in Graph.deleted: raise self._err(404)          # an app that was deleted in Intune
        return {k: v for k, v in self._app(app_id).items() if k != "assignments"}
    def _app(self, app_id):
        """The app with that id. One this run does not know (a project from an earlier run) is made up."""
        if app_id not in APPS:
            APPS[app_id] = {**_app("0", "Demo", "Example", "com.example.demo", "1.0"), "id": app_id}
        return APPS[app_id]
    def get_all(self, path):
        if path.endswith("/assignments"): return list(self._app(path.split("/")[-2])["assignments"])
        if path.endswith("/roleScopeTags"):
            if os.environ.get("NO_TAGS"): raise self._err(403)
            return [{"id": "0", "displayName": "Default"}, {"id": "2", "displayName": "Berlin"}, {"id": "3", "displayName": "Zürich"}]
        time.sleep(float(os.environ.get("SLOW_LIST", "0")))
        return [{**a, "largeIcon": None} for a in APPS.values()]       # as Graph does in a list
    # What a publish sends is kept, so the next preview compares with it.
    def post(self, path, body):
        if path.endswith("/getByIds"): return {"value": [{"id": i, "displayName": NAMES[i]} for i in body["ids"] if i in NAMES]}
        if path.endswith("/files"): Graph.committed = False; return {"id": "f1"}
        if path.endswith("/commit"): Graph.committed = True
        if path.endswith("/contentVersions"):
            return {"id": str(int(self._app(path.split("/")[-3]).get("committedContentVersion") or 0) + 1)}
        if path.endswith("/deviceAppManagement/mobileApps"):
            app_id = f"{len(APPS):08d}-bbbb-cccc-dddd-eeeeeeeeeeee"
            APPS[app_id] = {**_app("0", "New", "", "", "", committedContentVersion=None), **body, "id": app_id}
            return {"id": app_id}
        if path.endswith("/assign"):
            self._app(path.split("/")[-2])["assignments"] = [
                {"intent": a["intent"], "target": {**a["target"], "deviceAndAppManagementAssignmentFilterId": None,
                                                   "deviceAndAppManagementAssignmentFilterType": "none"}}
                for a in body["mobileAppAssignments"]]
        return None
    def delete(self, path):
        app_id = path.rsplit("/", 1)[-1]
        APPS.pop(app_id, None); Graph.deleted.add(app_id)
    def patch(self, path, body):
        self._app(path.rsplit("/", 1)[-1]).update({**body, "lastModifiedDateTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})


def slow_put(*a, **k):
    time.sleep(float(__import__("os").environ.get("SLOW", "0.4")))
    return SimpleNamespace(ok=True, status_code=201, text="")

content.requests = SimpleNamespace(put=slow_put, RequestException=content.requests.RequestException)
real_sleep = time.sleep
content.time = SimpleNamespace(sleep=lambda s: real_sleep(min(s, 0.2)), time=time.time)

projects, port, token = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
app = create_app(projects, token, provider_factory=lambda **cb: Provider(**cb), projects_source=os.environ.get("SOURCE", "flag"))
app.state.config_path = projects.parent / "config.yaml"
auth = app.state.ctx.auth
def graph(interactive=False):
    g = Graph()
    if interactive:
        g.token_provider = auth.provider          # signs in inside the job when needed, like the real client
    else:
        auth.silent_token()                       # 401 not_signed_in for page requests without a session
    return g
auth.graph = graph
print(f"http://127.0.0.1:{port}/?token={token}", flush=True)
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
