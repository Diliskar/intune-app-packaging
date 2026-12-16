# Handover — macpackager

Status at the end of session 1 (2026-12-16). Read this first, then `PLAN.md`
(design and roadmap) and `README.md` (usage).

## What this is

A tool that replaces the JAMF Pro packaging and upload workflow for macOS apps in Intune:
start from a `.dmg`/`.pkg`/`.app`, add files and scripts Composer-style, build a `.pkg`,
then create or update a **macOS app (PKG)** (`macOSPkgApp`) in Intune with assignments.
macOS only for now; Windows may follow later.

## Status

**Phase 1a (engine + CLI) is done and verified against the test tenant.**

Confirmed live in the test tenant:
- Rectangle (DMG → pkg with an added `/Library/Preferences` plist): create, upload,
  icon (JPG), Intune pre/post scripts, required assignment, install on a test device.
- Metadata-only update of an existing app (description change, no re-upload).
- Google Chrome enterprise pkg (267 MB): vendor pkg passed through byte-identical with
  Google's signature intact, multi-block upload, install on a device.
- Progress bars for encrypting and uploading.
- From the web UI (M2, 2026-12-16): Build, metadata-only Publish, and **Force upload** on
  Rectangle, i.e. a new content version on an existing app (content first, then the
  metadata PATCH), with live log, stages and progress bars. Dark mode checked.
- From the web UI (M3, 2026-12-16): editing + Publish of the description, a new pkg
  postinstall script, assignments changed via group search, payload upload (drag & drop),
  and a **new installer version** on the existing Rectangle app (source switched to
  2.0.5 via upload → new content version + detection info). Rectangle is on 2.0.5 in the
  test tenant now.
- From the web UI (M4, 2026-12-16): new-package wizard (Choose… and .pkg drag & drop
  upload, prefix derived as com.z4f4c.pkg), build and publish of the wizard-created
  `projects/rectangle-test` (app `3469b2e9-…` in the test tenant; delete it when done).
  The first publish hit "Available intent does not support the AllDevices VirtualGroup"
  at /assign, which exposed the lost-appId bug fixed in 28a31a9; after the fix it published.

Not yet verified:
- Uploads over 1 GB that run long enough to need the upload link renewed (`renewUpload`).
- Re-wrapping a vendor pkg *with* added files on a live tenant (unit-tested only).
- Detection for a pkg without any `.app` (falls back to the pkg identifier).
- Signing with a real Developer ID Installer certificate. None was available; the
  logic is tested, the actual `productbuild --sign` call is not.
- `available` and `uninstall` assignment intents.

**Phase 1b (web UI) is in progress.** M0 (engine), M1 (backend skeleton), M2 (project list, project view, Build/Publish with live log), M3 (editing) and M4 (new-package wizard) are done; next is M5 (polish). Plan, decisions and milestones: `PLAN.md` section 5.

## Environment

- macOS 26, **Python 3.14** from python.org (`/usr/local/bin/python3.14`, OpenSSL 3.5).
  The project requires Python >= 3.12. The old Xcode CLT Python 3.9 is no longer used.
- **uv** manages the environment: `.python-version` (3.14), `uv.lock` (committed), `.venv`
  created by `uv sync`. Add dependencies with `uv add <pkg>` (dev-only: `uv add --dev`).
  Dependencies: cryptography, msal, requests, PyYAML, ruamel.yaml, fastapi, uvicorn,
  python-multipart; dev group: httpx (FastAPI's TestClient).
- No Homebrew. macOS has no `timeout` command; to guard against hanging tests, use
  `faulthandler.dump_traceback_later`.
- Auth: environment variables `MACPKG_TENANT_ID` and `MACPKG_CLIENT_ID` (plus an optional
  `MACPKG_CLIENT_SECRET`), set in the user's shell, not stored anywhere in the repo.
  Device-code sign-in; the token cache is `~/.config/macpackager/msal_cache.json`.
  Publishing against the tenant is done by the user.
- The global config (signing) is `~/.config/macpackager/config.yaml`; it can be
  overridden with the `MACPKG_CONFIG` environment variable.
- Git: `main`, remote `origin` = github.com/Diliskar/intune-app-packaging.
  `projects/` (real app recipes with tenant group and app IDs) is git-ignored on
  purpose. Local projects: `projects/rectangle`, `projects/chrome`.

```sh
uv sync
uv run python -m unittest discover -s tests      # 74 tests, ~9 s, builds real pkgs
uv run macpackager ui
```

## Code map

| File | Role |
|---|---|
| `macpackager/sources.py` | Opens a dmg (mounts it), app or pkg (`pkgutil --expand`); reads bundle id/version from Info.plist or PackageInfo; extracts the icon |
| `macpackager/builder.py` | Staging root, extra files, pkg scripts, `pkgbuild` (non-relocatable, root:wheel) → `productbuild`; passthrough; strips quarantine; checks the signing identity |
| `macpackager/project.py` | `recipe.yaml` model and validation |
| `macpackager/config.py` | Global config (signing, `identifier_prefix`); signing precedence (CLI > recipe > global default); `projects_dir()` |
| `macpackager/scaffold.py` | New projects: `inspect_installer` (detect + suggest), `create_project` (commented template, YAML-safe), `suggested_prefix` |
| `macpackager/state.py` | `<project>/.macpackager-state.json`: fingerprint of the package inputs, used to skip unchanged uploads |
| `macpackager/progress.py` | Progress bar pinned below the logs (`echo()`, `BarAwareHandler`) |
| `macpackager/intune/auth.py` | MSAL device code / client credentials |
| `macpackager/intune/graph.py` | Graph client (beta), retries on 429/5xx |
| `macpackager/intune/encrypt.py` | Intune encryption, ProfileVersion1 |
| `macpackager/events.py` | `Reporter`: log lines, byte progress tasks, stages. `CliReporter` (terminal bars), `EventReporter` (structured events for SSE) |
| `macpackager/workflow.py` | `build_project()`, `publish_project()`: fingerprint check → build → publish → state → appId write-back. Used by CLI and web |
| `macpackager/recipe_io.py` | Writes `recipe.yaml` with ruamel round-trip (comments kept), validates before replacing; `save_recipe`, `render_recipe`, `set_app_id` |
| `macpackager/intune/content.py` | Platform-neutral: content version + encrypt + blob upload + commit, `assign`, `search_groups`, `group_names`, `portal_url` |
| `macpackager/intune/macos.py` | `macOSPkgApp`: metadata/detection bodies, `publish()`, `update_metadata()`, `list_pkg_apps()` |
| `macpackager/cli.py` | `inspect`, `init`, `build`, `publish`, `upload`, `apps`, `groups`, `ui`, `config show|signing|prefix` |
| `macpackager/web/app.py` | FastAPI app factory + security middleware (Host check, per-launch token → cookie, CSRF header) |
| `macpackager/web/jobs.py` | `JobManager`: one worker thread, per-job event buffer, `macpackager` log capture |
| `macpackager/web/auth.py` | `AuthService`: silent tokens for API calls, device code only inside jobs (`device_code` event) |
| `macpackager/web/api_macos.py` | `/api/macos/projects` list/detail/icon/scripts, `build` + `publish` jobs (one per project), `/projects/{n}/intune` live app state, `/apps`; M3: `PUT /projects/{n}` (`?dry_run=true` → diffs + validation; scripts saved with the recipe, rolled back on error; `expected_sha` guards hand edits), `upload?kind=file|script|icon|source`, `file?rel=`, `raw?rel=`; M4: `POST /incoming` (upload without project), `POST /inspect` (job), `GET /incoming/{id}/icon`, `POST /projects` (create) |
| `macpackager/web/api_common.py` | `/api/info`, `/api/auth/*`, `/api/groups`, `/api/jobs` (+ SSE), `/api/settings`, `/api/fs/browse` |
| `macpackager/web/server.py` | `macpackager ui`: binds 127.0.0.1, prints/opens the tokenised URL |
| `macpackager/web/static/` | `index.html` (Alpine templates), `app.js` (shell, auth/console/toast stores), `platform/macos.js` (list, detail, edit mode), `platform/macos-recipe.js` (pure draft ↔ recipe conversion), `api.js` (fetch + SSE + XHR upload), `app.css`, `vendor/` (Alpine 3.14.9, provenance in its README) |
| `tests/` | `test_core` (real builds), `test_signing`, `test_publish` (fake Graph, workflow, groups), `test_recipe_io`, `test_events` (reporter, auth), `test_web` (API, security, jobs/SSE, save/upload), `test_scaffold` (suggestions, templating, CLI init), `test_web_js` (jsc: draft↔recipe round trip, Alpine expression + JS syntax) |

**The engine is UI-agnostic on purpose.** All logic lives in the modules above. The
CLI is a thin layer, and the web UI should be one too: call `load_project`, `build`,
`publish` and `update_metadata` with a `progress` callback, and don't put packaging
logic in the API layer.

## Behaviour that needs to be kept (learned the hard way)

- **Intune returns 412 ConditionNotMet** when a content version is created right after
  a metadata PATCH. On updates, upload the content first and PATCH metadata afterwards;
  412s on `contentVersions` are retried every 15 s.
- **Don't re-upload when only metadata changed.** `publish` compares the input
  fingerprint and PATCHes metadata only; `--force-upload` overrides that.
- **Strip `com.apple.quarantine`** from staged files. Apps from downloaded DMGs carry
  it, and it would cause a Gatekeeper prompt on every Mac.
- **`BundleIsRelocatable = false`**, and intermediate folders are forced to 755 so a
  restrictive umask can't break `/Applications` or `/Library`.
- **Vendor pkg with no added files or scripts → passthrough, never re-signed.**
- **`/assign` replaces all assignments.** The recipe is the source of truth.
- **The recipe template uses `files:` and `assignments:` without `[]`.** With `[]`,
  uncommenting the example entries produced invalid YAML. A UI writing recipes should
  keep the format valid.
- **File `mode` must be a quoted string** (`"0644"`), because unquoted YAML octal is ambiguous.
- **Icons:** PNG or JPG; the MIME type is set from the file extension.
- **Progress output:** while a bar is active, all output must go through
  `progress.echo()`. The UI will need the same events, for example streamed as
  server-sent events.

## Next session: web UI (phase 1b)

Decisions are settled and recorded in `PLAN.md` section 5 (Alpine.js without a build step,
FastAPI, localhost only, project list + wizard, path picker + upload, macOS | Windows tabs).

**M0 done (engine prerequisites):** `events.Reporter` replaces direct progress bars;
`TokenProvider(on_device_code=...)` plus `status()`/`sign_out()`; `recipe_io` writes recipes
with comments kept and validates first; `appId` is written back after the first publish;
group search (`content.search_groups`, `macpackager groups`); `upload.py` split into
`intune/content.py` (shared with Windows later) and `intune/macos.py`; publish logic moved
from the CLI into `workflow.publish_project`.

**M1 done (backend skeleton):** `macpackager ui [--port] [--projects-dir] [--no-browser]`;
security middleware; job runner with SSE replay (`Last-Event-ID`); auth/groups/settings/fs
endpoints; placeholder page with the macOS | Windows tabs, sign-in (device code shown in
the page) and a jobs/log panel. Not yet tried against the tenant from the browser.

**M2 done:** project list (status new/published/changed/error from the fingerprint, cached
by size+mtime via `state.package_fingerprint_cached`), read-only project view with the six
wizard sections, script viewer, recipe YAML, live Intune state + group names when signed in,
Build/Publish (signing override, force upload, confirm dialog mentioning that assignments
are replaced), job console with stages, progress bars (rate/ETA), device-code banner, and
resume of a running job after reload. Checked: API against the real projects, JS +
Alpine expression syntax via JavaScriptCore (`jsc`); confirmed by the user in the browser
(light/dark, build, publish, force upload).

**M3 done (editing):** Edit turns the project view into six tabs (Source, Payload,
Scripts, Intune, Assignments, Signing). Source/icon/payload by path (server-side file
picker, home + /Volumes) or upload (XHR with progress; 409 → "replace?"); payload drag &
drop; script editor (new from template / upload / edit, scripts/ folder only); group search
combobox (signed in) or free text; signing per project. "Review & save" shows unified diffs
of recipe.yaml and scripts plus validation; Save writes scripts + recipe together.
Checked: tests (incl. byte-identical round trip of the real recipes through the JS
conversion) and by the user in the browser against the test tenant (see Status).

Alpine pitfalls hit in M3 (keep in mind for M4+):
- `Alpine.raw()` in computed state hides reads, so it never updates (test guards it).
- Boolean attributes are only removed for false/null/undefined: `x || list.length` (0) or
  `a || b` ("") keeps `disabled`/`open` set (test guards `:disabled`, `:open`, ...).
- Push an object into a reactive array, then mutate `arr[arr.length - 1]` (the reactive
  copy), never the plain object you pushed; remove items by id. Not covered by a test.

**M4 done (new-package wizard):** "+ New package" → choose an installer (path picker) or
drop/upload a .dmg/.pkg (into `<projects>/.incoming/<id>/`, cleaned after 24 h) → inspect job
(`scaffold.inspect_installer`: mounts/expands, extracts the icon) → details form (name,
folder, identifier from the prefix, display name, publisher, description, copy source) →
`POST /api/macos/projects` creates the folder with the commented template
(`scaffold.create_project`; YAML-safe values), moves an upload into `source/`, puts the icon
in `dist/` → opens the project in edit mode on the Payload tab. Global **Settings** dialog
(gear): identifier prefix (`config.yaml identifier_prefix`, else derived from existing
projects, else com.example.pkg) + signing defaults. CLI: `init` uses the same code and the
configured prefix; new `macpackager config prefix <prefix>`.
Checked: tests; live inspect + create against the real Rectangle DMG (0.3 s, icon, unmounted)
and the Chrome pkg (0.5 s) in a scratch projects dir; confirmed by the user in the browser.

**Next: M5 (polish):**
- Payload as a target-filesystem tree (PLAN.md section 5).
- **Verify assignment groups live before publishing.** Intune rejects `available` for
  device groups (and allDevices, which recipe validation already catches). Look up each
  group's type via Graph (`/groups/{id}?$select=id,displayName,groupTypes,membershipRule`;
  a device group is usually a dynamic group with a `device.` rule, so it can't be told
  apart from `groupTypes` alone. Consider the members' object types or a naming hint, and
  treat it as a warning, not a hard error). Show it inline in the assignment editor (when
  signed in) and as a pre-flight warning in Publish, *before* the app is created or the
  package uploaded. Also warn about group names that resolve to 0 or >1 groups
  (`content.resolve_group`) at the same point instead of failing at `/assign`.
  Since 28a31a9 a failed `/assign` is harmless (appId + upload state are saved; the next
  Publish only sends metadata and assignments), so this is about clearer, earlier feedback.
- Error states, docs.

Notes for the web layer:
- Static files are re-read on every request, Python only on restart. When an update adds
  or changes endpoints, bump `API_VERSION` (api_common.py) and `EXPECTED_API_VERSION`
  (app.js) together: an outdated server then shows a "restart" banner. Tell the user
  to restart `macpackager ui` after backend changes.
- API requests must never trigger an interactive sign-in: use `ctx.auth.graph()` (silent,
  401 `not_signed_in`). Jobs use `graph(interactive=True)`; a device code then shows up as
  a `device_code` event in that job's stream.
- Starlette warns that `httpx` is deprecated for its TestClient (suggests `httpx2`). It
  still works; switching was left for the user to decide.

## Later (phase 2+)

Update flow for existing apps, including importing an existing `macOSPkgApp` from
Intune as a project; version history and rollback; notarisation; shellcheck and script
templates; categories; Windows. See `PLAN.md` section 7.
