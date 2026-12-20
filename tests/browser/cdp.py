"""Tiny Chrome DevTools Protocol driver for clicking through the macpackager page in headless Chrome.

Not part of the unit tests: a tool for checking the page in a real browser (see README.md here).
Real input events (mouse, keyboard, file drops, drags), screenshots, and the page's console.
Needs the `websockets` package: uv run --with websockets python your_script.py
"""
import base64, json, os, time, urllib.request
from websockets.sync.client import connect

PORT = int(os.environ.get("CDP_PORT", "9333"))
SHOTS = os.environ.get("SHOTS", ".")      # folder for screenshots


class Page:
    def __init__(self, port=PORT):
        tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
        tab = [t for t in tabs if t["type"] == "page"][0]
        self.ws = connect(tab["webSocketDebuggerUrl"], max_size=None)
        self.n = 0
        self.dialogs = []          # (type, message) seen
        self.accept = True         # answer for confirm()
        self.prompt_text = ""
        self.console = []
        self.dragged = None
        self.choose_files, self.chooser_seen = [], 0
        for m in ("Page.enable", "Runtime.enable", "Log.enable", "DOM.enable"):
            self.send(m)
        self.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        self.pump(0.3)
        self.console.clear()        # entries replayed from before this script connected

    def _event(self, msg):
        m = msg.get("method")
        if m == "Page.javascriptDialogOpening":
            p = msg["params"]
            self.dialogs.append((p["type"], p["message"]))
            self.n += 1
            self.ws.send(json.dumps({"id": self.n, "method": "Page.handleJavaScriptDialog",
                                     "params": {"accept": self.accept, "promptText": self.prompt_text}}))
        elif m == "Runtime.consoleAPICalled":
            p = msg["params"]
            self.console.append((p["type"], " ".join(str(a.get("value", a.get("description", ""))) for a in p["args"])))
        elif m == "Runtime.exceptionThrown":
            d = msg["params"]["exceptionDetails"]
            self.console.append(("exception", d.get("text", "") + " " + str(d.get("exception", {}).get("description", ""))))
        elif m == "Log.entryAdded":
            e = msg["params"]["entry"]
            self.console.append((e["level"], e["text"] + " " + e.get("url", "")))
        elif m == "Page.fileChooserOpened":
            self.n += 1
            self.ws.send(json.dumps({"id": self.n, "method": "DOM.setFileInputFiles",
                                     "params": {"files": self.choose_files, "backendNodeId": msg["params"]["backendNodeId"]}}))
            self.chooser_seen += 1
        elif m == "Input.dragIntercepted":
            self.dragged = msg["params"]["data"]

    def send(self, method, params=None, timeout=30):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            msg = json.loads(self.ws.recv(timeout=timeout))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self._event(msg)
        raise TimeoutError(method)

    def pump(self, seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            try:
                self._event(json.loads(self.ws.recv(timeout=max(end - time.time(), 0.01))))
            except TimeoutError:
                break

    def js(self, expr, timeout=30):
        r = self.send("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True}, timeout)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"]["text"])
        return r["result"].get("value")

    def goto(self, url):
        self.send("Page.navigate", {"url": url})
        self.wait("document.readyState === 'complete'")
        self.pump(0.5)

    def wait(self, expr, timeout=15, what=None):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(f"!!({expr})"):
                return True
            self.pump(0.15)
        raise TimeoutError(what or expr)

    def shot(self, name, full=False):
        r = self.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": full})
        path = os.path.join(SHOTS, f"{name}.png")
        open(path, "wb").write(base64.b64decode(r["data"]))
        return path

    # -- finding things ---------------------------------------------------------
    FIND = """
    (() => {
      const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
      const sel = %s, text = %s, nth = %d;
      let els = [...document.querySelectorAll(sel)].filter(visible);
      if (text !== null) els = els.filter((el) => (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').includes(text));
      // innermost matches only
      if (text !== null) els = els.filter((el) => !els.some((o) => o !== el && el.contains(o)));
      const el = els[nth];
      if (!el) return null;
      el.scrollIntoView({ block: 'center', inline: 'nearest' });
      const r = el.getBoundingClientRect();
      return { x: r.x + r.width / 2, y: r.y + r.height / 2, n: els.length, w: r.width, h: r.height, left: r.x, top: r.y };
    })()"""

    def find(self, sel, text=None, nth=0):
        return self.js(self.FIND % (json.dumps(sel), json.dumps(text), nth))

    def need(self, sel, text=None, nth=0):
        p = self.find(sel, text, nth)
        if not p:
            raise AssertionError(f"not found/visible: {sel} {text!r}")
        return p

    def mouse(self, kind, x, y, **kw):
        self.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": kw.pop("button", "left"),
                                               "buttons": kw.pop("buttons", 1), "clickCount": kw.pop("clickCount", 1), **kw})

    def click(self, sel, text=None, nth=0):
        p = self.need(sel, text, nth)
        self.mouse("mouseMoved", p["x"], p["y"], buttons=0, clickCount=0)
        self.mouse("mousePressed", p["x"], p["y"])
        self.mouse("mouseReleased", p["x"], p["y"], buttons=0)
        self.pump(0.25)
        return p

    def type(self, sel, value, text=None, nth=0, clear=True):
        self.click(sel, text, nth)
        if clear:
            self.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 4, "commands": ["selectAll"]})
            self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 4})
            self.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        self.send("Input.insertText", {"text": value})
        self.pump(0.2)

    def key(self, key, code=None, vk=None):
        p = {"key": key, "code": code or key}
        if vk:
            p["windowsVirtualKeyCode"] = vk
        self.send("Input.dispatchKeyEvent", {"type": "keyDown", **p})
        self.send("Input.dispatchKeyEvent", {"type": "keyUp", **p})
        self.pump(0.2)

    # -- drag and drop ------------------------------------------------------------
    def drop_files(self, paths, sel, text=None, nth=0):
        """Files dragged in from the Finder and dropped on an element."""
        p = self.need(sel, text, nth)
        data = {"items": [], "files": paths, "dragOperationsMask": 1}
        for kind in ("dragEnter", "dragOver", "drop"):
            self.send("Input.dispatchDragEvent", {"type": kind, "x": p["x"], "y": p["y"], "data": data})
            self.pump(0.15)

    def drag(self, from_sel, from_text, to_sel, to_text, shot=None):
        """A real mouse drag of a draggable element onto another element."""
        a = self.need(from_sel, from_text)
        self.send("Input.setInterceptDrags", {"enabled": True})
        self.dragged = None
        self.mouse("mouseMoved", a["x"], a["y"], buttons=0, clickCount=0)
        self.mouse("mousePressed", a["x"], a["y"])
        for i in range(1, 6):
            self.mouse("mouseMoved", a["x"] + 4 * i, a["y"] + 3 * i, clickCount=0)
        self.pump(0.3)
        if not self.dragged:
            self.mouse("mouseReleased", a["x"], a["y"], buttons=0)
            self.send("Input.setInterceptDrags", {"enabled": False})
            raise AssertionError("the element did not start a drag")
        b = self.need(to_sel, to_text)
        for kind in ("dragEnter", "dragOver", "dragOver"):
            self.send("Input.dispatchDragEvent", {"type": kind, "x": b["x"], "y": b["y"], "data": self.dragged})
            self.pump(0.1)
        if shot:
            self.shot(shot)
        self.send("Input.dispatchDragEvent", {"type": "drop", "x": b["x"], "y": b["y"], "data": self.dragged})
        self.mouse("mouseReleased", b["x"], b["y"], buttons=0)
        self.send("Input.setInterceptDrags", {"enabled": False})
        self.pump(0.3)

    def errors(self):
        return [c for c in self.console if c[0] in ("error", "exception", "warning")]

    def tree(self, root=".editor .tree"):
        return self.js("[...document.querySelectorAll(%s + ' .tree-row')].map(r => ' '.repeat(Math.max(0, (parseInt(r.style.paddingLeft || 0) - 8) / 9)) + (r.classList.contains('selected') ? '>' : '') + r.innerText.replace(/\\n/g, ' ')).join('\\n')" % json.dumps(root))

    def dismiss_toasts(self):
        """Click every toast away. Two stacked toasts reach down over the project's buttons,
        and a click there then hits the toast, not the button."""
        self.js("document.querySelectorAll('.toast').forEach((t) => t.click())")
        self.pump(0.2)

    def toasts(self):
        return self.js("[...document.querySelectorAll('.toast')].map(t => t.className.replace('toast', '').trim() + ': ' + t.innerText)")
