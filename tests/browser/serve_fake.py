"""macpackager UI with a pretend Microsoft sign-in and a pretend Graph, for clicking through the page.

usage: serve_fake.py <projects dir> <port> <token>      (run with HOME set to a scratch folder)

- Signed in as admin@contoso.example until the file $HOME/expire appears; an interactive
  sign-in (banner in the page) waits until $HOME/signin-done appears.
- Groups "Mac - Devices", "Mac - Users", "Mac - Everything", "Mac - Empty",
  "Mac - Dynamic devices", "Mac - Pilot users" exist; publishing "works" without a tenant.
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


import os, threading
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
    committed = False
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
        return {"id": path.rsplit("/", 1)[-1], "displayName": "Demo", "primaryBundleVersion": "1.0", "publishingState": "published",
                "fileName": "Demo.pkg", "lastModifiedDateTime": "2026-12-20T18:00:00Z"}
    def post(self, path, body):
        if path.endswith("/getByIds"): return {"value": [{"id": i, "displayName": NAMES[i]} for i in body["ids"] if i in NAMES]}
        if path.endswith("/files"): Graph.committed = False; return {"id": "f1"}
        if path.endswith("/commit"): Graph.committed = True
        if path.endswith("/contentVersions"): return {"id": "1"}
        if path.endswith("/deviceAppManagement/mobileApps"): return {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}
        return None
    def patch(self, path, body): return None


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
