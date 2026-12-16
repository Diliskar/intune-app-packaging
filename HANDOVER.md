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

Not yet verified:
- A **real package update** on an existing app: a new installer version, uploaded as a
  new content version to the same app. The code path exists (content first, then the
  metadata PATCH, with a 412 retry), but it has only been tested against a fake Graph client.
- Uploads over 1 GB that run long enough to need the upload link renewed (`renewUpload`).
- Re-wrapping a vendor pkg *with* added files on a live tenant (unit-tested only).
- Detection for a pkg without any `.app` (falls back to the pkg identifier).
- Signing with a real Developer ID Installer certificate. None was available; the
  logic is tested, the actual `productbuild --sign` call is not.
- `available` and `uninstall` assignment intents.

**Phase 1b (web UI) is in progress.** M0 (engine prerequisites) and M1 (backend skeleton) are done; next is M2 (project list + build/publish with live log). Plan, decisions and milestones: `PLAN.md` section 5.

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
uv run python -m unittest discover -s tests      # 47 tests, ~8 s, builds real pkgs
uv run macpackager ui
```

## Code map

| File | Role |
|---|---|
| `macpackager/sources.py` | Opens a dmg (mounts it), app or pkg (`pkgutil --expand`); reads bundle id/version from Info.plist or PackageInfo; extracts the icon |
| `macpackager/builder.py` | Staging root, extra files, pkg scripts, `pkgbuild` (non-relocatable, root:wheel) → `productbuild`; passthrough; strips quarantine; checks the signing identity |
| `macpackager/project.py` | `recipe.yaml` model and validation |
| `macpackager/config.py` | Global config; signing precedence (CLI > recipe > global default) |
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
| `macpackager/cli.py` | `inspect`, `init`, `build`, `publish`, `upload`, `apps`, `groups`, `ui`, `config` |
| `macpackager/web/app.py` | FastAPI app factory + security middleware (Host check, per-launch token → cookie, CSRF header) |
| `macpackager/web/jobs.py` | `JobManager`: one worker thread, per-job event buffer, `macpackager` log capture |
| `macpackager/web/auth.py` | `AuthService`: silent tokens for API calls, device code only inside jobs (`device_code` event) |
| `macpackager/web/api_common.py` | `/api/info`, `/api/auth/*`, `/api/groups`, `/api/jobs` (+ SSE), `/api/settings`, `/api/fs/browse` |
| `macpackager/web/server.py` | `macpackager ui`: binds 127.0.0.1, prints/opens the tokenised URL |
| `macpackager/web/static/` | `api.js` (fetch + SSE client), `app.css` (theme tokens, dark mode), placeholder `index.html` |
| `tests/` | `test_core` (real builds), `test_signing`, `test_publish` (fake Graph, workflow, groups), `test_recipe_io`, `test_events` (reporter, auth), `test_web` (API, security, jobs/SSE) |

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

**Next: M2**: vendor Alpine.js into `web/static/vendor/` (pinned version), `api_macos.py`
(`/api/macos/projects` list/detail, `build` and `publish` as jobs via `workflow.*` with
`auth.graph(interactive=True)`), the project list + read-only detail view and the live log
with progress bars.

Notes for the web layer:
- API requests must never trigger an interactive sign-in: use `ctx.auth.graph()` (silent,
  401 `not_signed_in`). Jobs use `graph(interactive=True)`; a device code then shows up as
  a `device_code` event in that job's stream.
- Starlette warns that `httpx` is deprecated for its TestClient (suggests `httpx2`). It
  still works; switching was left for the user to decide.

## Later (phase 2+)

Update flow for existing apps, including importing an existing `macOSPkgApp` from
Intune as a project; version history and rollback; notarisation; shellcheck and script
templates; categories; Windows. See `PLAN.md` section 7.
