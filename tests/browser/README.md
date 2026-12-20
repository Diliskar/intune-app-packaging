# Clicking through the page in headless Chrome

The unit tests cover the page's logic in JavaScriptCore (`tests/test_web_js.py`). What they
can't show is the page in a browser: layout, real drag and drop, Alpine's own timing. These
two helpers do that without a tenant and without touching your own browser profile. They
are tools, not part of `unittest discover`.

```sh
S=$(mktemp -d)                      # scratch home: config, projects, test installers
mkdir -p "$S/home/projects" "$S/home/Downloads"
HOME="$S/home" MACPKG_CONFIG="$S/home/config.yaml" \
  .venv/bin/python tests/browser/serve_fake.py "$S/home/projects" 8801 tok1 &
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new \
  --remote-debugging-port=9333 --user-data-dir="$S/profile" --no-first-run \
  --window-size=1440,900 about:blank &
```

Then drive it from a script (`uv run --with websockets python script.py`, with
`tests/browser` on `sys.path`):

```python
from cdp import Page
p = Page()
p.goto("http://127.0.0.1:8801/?token=tok1")
p.click("button", "+ New package")                       # real mouse events, by visible text
p.drop_files(["/path/a.plist"], ".tree-row", "LaunchAgents")   # as if dragged in from the Finder
p.drag(".tree-row", "a.plist", ".tree-row", "LaunchDaemons")   # a real mouse drag
print(p.tree(), p.toasts(), p.errors())                  # what the page shows; console errors
p.shot("payload")                                        # PNG in $SHOTS (default: current folder)
```

`confirm()`/`prompt()` dialogs are answered automatically (`p.accept`, `p.prompt_text`) and
recorded in `p.dialogs`. A file chooser gets `p.choose_files`.

Things learned the first time (session 4):
- `tbody > tr:nth-child(n)` counts the `<template x-for>` as a child: the first row is 2.
- Hidden `x-show` elements are in the DOM: test for visibility, not existence.
- Toasts sit at the top and stack downwards: the second one covers the project's buttons
  (Edit, Update…, Build, Publish) until it goes away. Read them with `p.toasts()`, then
  `p.dismiss_toasts()` before the next click up there.
- Stop the server with `kill -9` to simulate a crash: a plain `kill` (like Ctrl+C) lets a
  running job and its event stream finish first.
