# Handover — macpackager

Status at the end of session 2 (2026-12-16). Read this first, then `PLAN.md`
(design and roadmap, web UI in section 5) and `README.md` (usage).

Session 1 built the engine and CLI (phase 1a). Session 2 built the local web UI
(phase 1b, milestones M0–M4) on the branch `feature/web-ui`; M5 (polish) is next.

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

**Phase 1b (web UI): M0–M4 done and confirmed in the browser against the test tenant; M5
(polish) is open.** Plan, decisions and milestones: `PLAN.md` section 5.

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
- **Persist the appId the moment the app exists.** Creating the app, uploading and
  assigning are separate Graph calls; if a later one fails, the recipe must still know
  the app (`macos.publish(on_created=..., on_uploaded=...)`), or the next publish makes
  a duplicate.
- **`available` can't target allDevices** (Intune: "Available Intent does not support the
  AllDevices VirtualGroup"); available apps go to users. Device groups fail the same way.
- **Progress output:** while a bar is active, all output must go through
  `progress.echo()`. The UI will need the same events, for example streamed as
  server-sent events.

## Start of the next session

1. `git checkout feature/web-ui`: all of session 2 is there. **Not pushed, no PR yet**
   (`git log --oneline main..feature/web-ui`); ask the user whether to push and open a PR.
2. `uv sync`, then `uv run python -m unittest discover -s tests` (76 tests, ~9 s).
3. The user starts the UI with `uv run macpackager ui`. **After backend changes the
   server must be restarted** (static files reload, Python doesn't); bump `API_VERSION`
   (`web/api_common.py`) and `EXPECTED_API_VERSION` (`web/static/app.js`) together when
   endpoints change, so an outdated server shows a restart banner.
4. No browser automation is available to Claude here: frontend changes are checked with
   the jsc tests (`tests/test_web_js.py`) and then by the user in the browser.

## Web UI: what exists (phase 1b, M0–M4)

Decisions (PLAN.md section 5): Alpine.js 3.14.9 vendored (no Node, no build step),
FastAPI, localhost only, single user, macOS | Windows tabs (Windows = placeholder).

- **Engine prerequisites (M0):** `events.Reporter` (log, progress, stages) used by CLI and
  web; `workflow.build_project` / `publish_project` hold the publish logic for both;
  `recipe_io` writes recipes with comments kept and validates before replacing;
  device-code callback + `status()`/`sign_out()`; group search; `intune/content.py`
  (platform-neutral upload/assign, reusable for Win32) and `intune/macos.py`.
- **Backend (M1):** `macpackager ui`; security = Host allow-list + per-launch token →
  HttpOnly SameSite=Strict cookie + `X-Macpackager` header/Origin check on writes; one
  worker thread for jobs, SSE with replay (`Last-Event-ID`); API calls only use silent
  tokens (401 `not_signed_in`), device-code sign-in only inside jobs (`device_code` event).
- **Project list + view + Build/Publish (M2):** status new/published/changed/problem from
  the package fingerprint (cached by size+mtime), six read-only sections, live Intune
  state, job console with stages, progress bars and device-code banner.
- **Editing (M3):** six tabs; file picker (home + /Volumes) or uploads; payload drag &
  drop; script editor; group search; "Review & save" shows diffs + validation; scripts
  and recipe are saved together (rolled back on error); `expected_sha` protects hand edits.
  `platform/macos-recipe.js` converts draft ↔ recipe so unchanged edits are byte-identical.
- **New-package wizard (M4):** choose/drop an installer → inspect job → suggested name,
  folder, identifier (prefix setting, else derived from existing projects) → project
  created from the commented template → continues in edit mode. Settings dialog (gear).
- **Publish robustness (after M4):** the appId and upload state are saved as soon as the
  app is created / the package is committed, so a failing later step (e.g. `/assign`)
  can't cause a duplicate app; `available` + `allDevices` is rejected by recipe validation.

Alpine pitfalls hit in this session (keep in mind):
- `Alpine.raw()` in computed state hides reads, so it never updates (test guards it).
- Boolean attributes are only removed for false/null/undefined: `x || list.length` (0) or
  `a || b` ("") keeps `disabled`/`open` set (test guards `:disabled`, `:open`, ...).
- Push an object into a reactive array, then mutate `arr[arr.length - 1]` (the reactive
  copy), never the plain object you pushed; remove items by id. Not covered by a test.

## Next: M5 (polish)

1. **Payload as a target-filesystem tree** (PLAN.md section 5 mockup): the app from the
   installer plus added files in their folders, drop files onto a folder, side panel for
   dest/mode. Today it's a flat table.
2. **Verify assignment groups live before publishing.** Intune rejects `available` for
   device groups (allDevices is already caught by recipe validation). Look up each
   group via Graph (`/groups/{id}?$select=id,displayName,groupTypes,membershipRule`; a
   device group is usually a dynamic group with a `device.` rule, so `groupTypes` alone
   isn't enough. Consider the members' object types or a naming hint, and treat it as a
   warning, not a hard error). Show it inline in the assignment editor (when signed in)
   and as a pre-flight warning in Publish, *before* the app is created or the package
   uploaded. Also warn about group names that resolve to 0 or >1 groups
   (`content.resolve_group`) at the same point. Since 28a31a9 a failed `/assign` is
   harmless, so this is about clearer, earlier feedback.
3. **Error states:** missing installer path, sign-in expired during a job, Graph
   throttling, lost connection to the server (SSE reconnects, but the UI doesn't say so).
4. **Docs:** keep README/TESTING in sync with whatever M5 changes.

Loose ends:
- Starlette warns that `httpx` is deprecated for its TestClient (suggests `httpx2`). It
  still works; the user decided to keep `httpx` for now.
- Test tenant cleanup: the wizard-created `rectangle-test` app (`3469b2e9-…`) and
  `projects/rectangle-test`. Rectangle itself is on 2.0.5 (the user can switch the
  source back to 2.0.6 and publish).

## Later (phase 2+)

Update flow for existing apps, including importing an existing `macOSPkgApp` from
Intune as a project; version history and rollback; notarisation; shellcheck and script
templates; categories; Windows. See `PLAN.md` section 7.
