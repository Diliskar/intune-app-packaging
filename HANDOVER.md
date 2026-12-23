# Handover — macpackager

Status after session 12 (2026-12-23; the paragraphs below are of session 6, what sessions 7
to 12 added is marked as such further down). Read this first, then `PLAN.md`
(design and roadmap, web UI in section 5, phase 2 in section 6) and `README.md` (setup and usage).

Session 1 built the engine and CLI (phase 1a). Session 2 built the local web UI
(phase 1b, milestones M0–M4). Session 3 moved the Intune connection from environment
variables into the config file and the Settings dialog, and added browser sign-in.
A follow-up on the same day added the projects folder setting (config file, CLI and
Settings), so the projects can live in a synced SharePoint/OneDrive folder.
Session 4 built M5 (polish): the group check before publishing, error states, and the
payload tree. Sessions 1–4 are on `main` and pushed. M5 is confirmed in the browser (headless
Chrome) and with two real publishes to the test tenant.
Session 5 started phase 2 with **Import from Intune** (engine, `macpackager import`, API and
page), merged into `main` and pushed. It is confirmed by unit tests, in headless Chrome against the
pretend Graph, and against the tenant: an import read-only, and **one real Publish of an
imported, unchanged project, which changed nothing in Intune** (TESTING.md section 12).
Session 6 built most of the rest of phase 2: the **Publish preview** (what a publish will
change, compared with Intune, in place of the confirm box), the guided **Update…** flow for
a new installer version, and the **upload history**. That is merged into `main` and pushed
(`2df6f51`). It is confirmed by unit tests, in headless Chrome against the pretend Graph, and
against the tenant: the preview read-only, and **one real update of Rectangle (2.0.5 → 2.0.6)
through Update… in the page** (TESTING.md section 13).
After that, on the user's decision, **a publish also takes away**: a recipe without
assignments removes the app's assignments, and an Intune script that left the recipe is
removed from the app. What Graph does with both was tried on a throwaway app first. That is
merged into `main` and pushed as well (`7601e55`).
**Everything of session 6 is on `main`.** Rollback is not built: the user decided on
2026-12-20 to decide it later, and brought up keeping the latest x versions in Intune as a
possible form of it (see "Next").
Session 8 (2026-12-21) built **installers from a download link** (`download.py`, the link
field in the wizard and in Update…, `init`/`update` with a link, who signed an installer), the
first of two steps the user asked for; the second is an **update tracker** (automatic checks,
updates approved by hand). Design and decisions: PLAN.md section 6a. It is **merged into
`main`** and pushed at the user's request. Confirmed by
unit tests, in headless Chrome against the pretend Graph, and with one real download
(TESTING.md section 15). Nothing of it was published to the tenant, and the user has not
looked at it in their own browser yet.
Session 9 (2026-12-21, the same day) built that second step and what it needed: the **update
tracker** (`tracker.py`: the app's own Sparkle feed, or its entry in the Homebrew cask catalogue,
found by a search; `macpackager check`; in the page a flag in the project list, a note with
**Get <version>…**, a *New versions* row in the Source card, a search dialog) and **`.zip`
installers**. It is **merged into `main` and pushed** at the user's request.
Confirmed by unit tests, in headless Chrome against the pretend Graph, and read-only against the
real sources (Rectangle's feed, formulae.brew.sh): TESTING.md section 16. Nothing was published
to the tenant, no project in `projects/` was changed, and the user has not looked at it in
their own browser yet.
Session 10 (2026-12-22) built **scope tags in recipes** (`intune.scopeTags`, optional) and
**Delete…** (a project's app deleted from Intune, the project kept). It is **merged into `main` and
pushed** (from `feature/scope-tags-and-delete`) at the user's request. Confirmed by unit tests,
in headless Chrome against the pretend Graph, and on a throwaway app in the tenant: tags set and
changed by id, then the app deleted with **Delete…** in the page (TESTING.md section 17).
Session 11 (2026-12-23) built **progress bars for the build** and **Cancel** for builds (user's
requests), merged into `main` (from `feature/build-progress-and-cancel`). Confirmed by unit tests, on the command line with
a 1.2 GB app, and in headless Chrome; not tried with a real publish to the tenant.
After that, on the user's request, **a search field above the project list** and **All apps** (the
projects as cards in the content area, with a search of its own) were added, merged
into `main` (from `feature/catalogue-and-search`). `catalogue` in `macos.js` counts as a `flow`, and stays set behind the
wizard and the import so that cancelling them leads back to it. The list API gained `publisher`
and `identifier` (API version 15). Confirmed by unit tests and in headless Chrome.
Session 12 (2026-12-23, the same day) built nothing. It evaluated **Update apps**: apps that update silently, only on
Macs that already have them. The user tried it by hand in another tenant, and it works: PLAN.md section 6c (how
Intune behaves, the design, what is decided), TESTING.md section 18 (the tests), `prototypes/update-apps/` (the
scripts that were used).
**Next: build stage 1 of Update apps (see "Next", first item).** After that the user's look at sessions 9 and
10, their own projects watched for real (item 0), and the remaining tenant checks.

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
- Session 3 (2026-12-20): the user confirmed that the new setup (Intune connection in
  Settings / config file) and sign-in work in the tenant. Not recorded in detail: whether
  the banner actions (**Use a code instead**, **Use the browser instead**, **Cancel**) and
  the read-only environment-variable fields were tried. Those are covered by unit tests
  and by a run against real MSAL with a made-up client id (timeout, cancel, result page).

- Session 4 (2026-12-20): M5 was **clicked through by Claude in headless Chrome**
  (`tests/browser/`: a small DevTools driver and a server with a pretend sign-in and Graph),
  with real mouse, drag and file-drop events and screenshots: wizard, payload tree, save,
  build, group check, publish, missing installer, server stopped/crashed/restarted, sign-in
  banner, Settings folder picker, light/dark, narrow window. The group lookups were run
  **read-only against the tenant** with the cached sign-in: `/groups/{id}` and
  `/groups/{id}/transitiveMembers?$select=id&$top=999` answer as `intune/groups.py` expects
  (one group there has a `membershipRule` without being dynamic, so `groupTypes` must stay
  part of the test). The user has not looked at M5 themselves yet (they could not test at
the time and asked Claude to).

- Session 4, real tenant: **Rectangle published from the web UI with Force upload** (real
  server and sign-in, driven in headless Chrome): group check, build, upload, content
  version 6, metadata, the same two assignments; confirmed in Intune afterwards. The upload
  path through `content._put` and the pre-flight are therefore confirmed live.

- Session 4, real tenant: **a new throwaway app created through the wizard and published**
  (appId saved, content version 1, assignment set), used to answer the device-group question
  (above), then deleted from Intune again together with its project folder.

- Session 5, **Import from Intune**: `macpackager import` was run read-only against the tenant
  for Rectangle and Google Chrome into a scratch folder: metadata, assignments, both Intune
  scripts and the icon came out, scripts and icon byte-identical to the files the app was
  published from. The page was clicked through in headless Chrome against the pretend Graph
  (which now holds three apps): list, filter, preview, import, the *Installer missing* state,
  Publish without the installer (metadata and assignments), then a new installer uploaded as
  a new content version of the same app. The user has not looked at it yet.

- Session 5, real tenant: **an imported project published unchanged** (with the user's go-ahead;
  CLI, Rectangle imported into a scratch folder outside the projects folder). Metadata and the
  two assignments were sent; the app and its assignments read before and after differ in
  `lastModifiedDateTime` only (33 properties, icon and scripts included). So the round trip
  holds against the real Graph, not just the fake one. `projects/rectangle` was not touched
  and still matches Intune (content version 6).

- Session 6, **Publish preview, Update…, upload history**: clicked through in headless Chrome
  against the pretend Graph (which now remembers what a publish sends): the preview for an
  imported app, after edits, for a new app, signed out and after the sign-in; Update… with a
  dropped newer pkg through to *Published*, and with an older one; the upload list; light,
  dark and a narrow window.

- Session 6, real tenant, **read-only**: the preview (`plan.publish_plan`, with a Graph client
  that refuses everything but reads) for `projects/rectangle`, `chrome` and `rectangle-test`.
  All three: metadata only, no changes in the app details (icon and scripts compare equal),
  every assignment unchanged with its group name, content version as on record.

- Session 6, real tenant, with the user's go-ahead: **Rectangle 2.0.5 → 2.0.6 through Update…**
  (real server and sign-in, driven in headless Chrome): the 2.0.6 dmg chosen on this Mac,
  *newer*, copied into the project, the preview (upload, 2.0.5 → 2.0.6, no detail changes,
  both assignments unchanged), **Upload and publish**, content version 7. Read back and
  compared with a snapshot from before: only the six properties of the package differ;
  scripts, icon and assignments are identical. `projects/rectangle` now points at
  `source/Rectangle2.0.6.dmg`; the 2.0.5 dmg is still next to it.

- Session 6, real tenant: **what Graph does with "no script" and "no assignments"**, on a
  throwaway app (2 KB package, an exclusion-only assignment, deleted again): `null` removes a
  script, an empty `/assign` removes all assignments, and an app without a package refuses
  both. Details in TESTING.md section 13.

- Session 9, **update tracker and zip**: with the real feed, a scratch project made from the
  Rectangle 2.0.5 dmg went from *2.0.6 available* through **Get 2.0.6…**, the comparison and two
  publishes (pretend Graph) to *up to date*, on the command line and in headless Chrome. The
  real catalogue was searched for Rectangle and Chrome (also read-only for `projects/rectangle`
  and `projects/chrome`: both found as the top match). A zip of the real Rectangle app built
  into a pkg whose app still passes `codesign --verify --deep --strict`.
  **Found on the way: the catalogue lists Chrome 159.0.8154.113, the test tenant has
  159.0.8154.108**, so a watched Chrome project shows an update at once.

Not yet verified:
- Session 9: an update found by a check, published to the real tenant; a real feed whose
  installer is a zip; Chrome through the catalogue with the enterprise pkg's link in the recipe.
- Session 6 against the real tenant: a preview that has something to show (a changed
  description, an assignment filter), and a publish from this tool that actually removes a
  script or the last assignment (the probe sent the same requests by hand). Whether
  Rectangle 2.0.6 arrived on the test Mac.
- Import: a Publish with a change (description) and a new installer on an imported app against
  the real tenant, and the import from the page against the real tenant (the page was driven
  against the pretend Graph only).
- Uploads over 1 GB that run long enough to need the upload link renewed (`renewUpload`).
- Re-wrapping a vendor pkg *with* added files on a live tenant (unit-tested only).
- Detection for a pkg without any `.app` (falls back to the pkg identifier).
- Signing with a real Developer ID Installer certificate. None was available; the
  logic is tested, the actual `productbuild --sign` call is not.
- An `available` app published from macpackager showing up in Company Portal for a user (that Intune
  accepts the assignment is confirmed; one made by hand in the portal shows up, session 12).
- Projects in a real synced OneDrive/SharePoint folder (OneDrive isn't installed on this Mac).

**Phase 1b (web UI): M0–M5 done. M0–M4 were confirmed by the user in the browser against
the test tenant; M5 by Claude in headless Chrome, including two publishes to the tenant.**
Plan, decisions and milestones: `PLAN.md` section 5.

## Environment

- macOS 26, **Python 3.14** from python.org (`/usr/local/bin/python3.14`, OpenSSL 3.5).
  The project requires Python >= 3.12. The old Xcode CLT Python 3.9 is no longer used.
- **uv** manages the environment: `.python-version` (3.14), `uv.lock` (committed), `.venv`
  created by `uv sync`. Add dependencies with `uv add <pkg>` (dev-only: `uv add --dev`).
  Dependencies: cryptography, msal, requests, PyYAML, ruamel.yaml, fastapi, uvicorn,
  python-multipart; dev group: httpx (FastAPI's TestClient).
- No Homebrew. macOS has no `timeout` command; to guard against hanging tests, use
  `faulthandler.dump_traceback_later`.
- Auth: tenant, client id and sign-in method are in the `intune:` section of the global
  config (set in the web UI's Settings or with `macpackager config intune`). The environment
  variables `MACPKG_TENANT_ID`, `MACPKG_CLIENT_ID` and `MACPKG_SIGN_IN` override the file;
  `MACPKG_CLIENT_SECRET` (app-only auth) is environment only and never written to disk.
  Sign-in is `browser` (default: auth code + PKCE via MSAL's loopback listener, needs the
  redirect URI `http://localhost` on the app registration) or `device_code`. The token cache
  is `~/.config/macpackager/msal_cache.json`. Publishing against the tenant is done by the user.
  Setup steps for a new Mac or tenant: README, "Setup".
- The global config (signing, identifier prefix, projects folder, Intune connection) is
  `~/.config/macpackager/config.yaml`; it can be overridden with the `MACPKG_CONFIG`
  environment variable.
- Projects folder of the web UI: `--projects-dir` > `MACPKG_PROJECTS_DIR` > `projects_dir`
  in the config (Settings, or `macpackager config projects-dir`) > `./projects`. The user
  plans to keep it in a synced SharePoint/OneDrive folder until there is a hosted version.
- Git: `main`, remote `origin` = github.com/Diliskar/intune-app-packaging.
  `projects/` (real app recipes with tenant group and app IDs) is git-ignored on
  purpose. Local projects: `projects/rectangle`, `projects/chrome`.

```sh
uv sync
uv run python -m unittest discover -s tests      # 323 tests, ~70 s, builds real pkgs
uv run macpackager ui
```

## Code map

| File | Role |
|---|---|
| `macpackager/sources.py` | Opens a dmg (mounts it), app, pkg (`pkgutil --expand`) or zip (`_check_zip`, `unpack_zip` with ditto, `_find_installer_in_folder`); reads bundle id/version from Info.plist or PackageInfo; extracts the icon; `describe_contents()` (what the installer puts on the Mac, for the payload tree); `read_signer()` (who signed the app or pkg: name and team id, `signer` in the contents); `read_feed_url()` (the app's Sparkle feed, `SUFeedURL`, `feed` in the contents) |
| `macpackager/download.py` | An installer from a link: `check_url` (https only), `fetch` (download into a folder, redirects checked one by one, name and type from the server or the file's own bytes, sha256) → `Download`/`record()`, `probe` (what the link serves now, no download), `unchanged` (against the record of the last download); `.zip` is accepted like `.dmg` and `.pkg`; `_open(headers=)` for a conditional request |
| `macpackager/tracker.py` | Watching for new versions: `fetch_feed`/`parse_appcast`/`newest` (a Sparkle feed → `Found`), `parse_cask`/`fetch_cask` (one entry of the Homebrew cask catalogue), `load_catalogue` (the whole catalogue, slimmed, kept in `~/.config/macpackager/cache/casks.json`, at most once a day, ETag) + `search_terms`/`search_casks` (find the app's entry), `check(project)` (ask the recipe's source, keep the answer in the state file; never raises for a source that can't be read), `due`, `status(project)` (that answer against what the project has now: unchecked / error / available / staged / current / unknown, `get_url`, notes), `summary` (one line for the CLI) |
| `macpackager/builder.py` | Staging root, extra files, pkg scripts, `pkgbuild` (non-relocatable, root:wheel) → `productbuild`; passthrough; strips quarantine; checks the signing identity |
| `macpackager/steps.py` | The slow steps of a build with their progress (`ditto`, `pkgbuild`, `assemble`, `copy_file`), `compression_ratio` (estimate from samples), `deliver` (the finished package into `dist/`) |
| `macpackager/util.py` | `run()` (every command: cancellable, reports the bytes written), `CancelToken`/`check_cancelled`/`no_longer_cancellable`, `bytes_written` (libproc) |
| `macpackager/project.py` | `recipe.yaml` model and validation; `updates:` → `Project.updates` (`UpdateSource(kind, ref)`: `sparkle` + feed address, or `cask` + token; one source at a time); `intune.scopeTags` → `IntuneSettings.scope_tags` |
| `macpackager/config.py` | Global config (signing, `identifier_prefix`, `intune`); signing precedence (CLI > recipe > global default); `resolve_intune()` (environment > file); `resolve_projects_dir()` (flag > environment > file > `./projects`) |
| `macpackager/scaffold.py` | New projects: `inspect_installer` (detect + suggest), `create_project` (commented template, YAML-safe), `suggested_prefix` |
| `macpackager/state.py` | `<project>/.macpackager-state.json`: fingerprint of the package inputs, used to skip unchanged uploads; `save_contents`/`load_contents` (installer contents, tied to the installer file's name, size and mtime); `save_import`/`import_warnings` (a project made from an app in Intune); `upload_entry`/`history_with`/`upload_history` (every upload: version, content version, pkg, sha256, detection info); `bundle_id` of the package in Intune; `signer` of the installer it was built from; `save_download`/`load_download` (the record of the installer's last download); `save_update_check`/`load_update_check` (the answer of the last update check); every change goes through one lock and replaces the file in one step (`_LOCK`, `_write`); `forget_app` (after a delete) |
| `macpackager/plan.py` | The publish preview: `publish_plan(project, graph)` → `PublishPlan` (create / upload / metadata and why, `metadata_changes`, `assignment_changes`, errors, warnings), `render()` for the CLI. Reads only. Mirrors `workflow.publish_project` |
| `macpackager/update.py` | Update…: `compare_versions`, `check_update` (a new installer against the package in Intune → `UpdateCheck` with warnings), `apply_update` (the installer into `source/` or by reference, `source:`/`version:`/`download: url:` in the recipe, contents cache, download record, optional removal of the old installer); the check also compares the signer and, for a download, the checksum with the last one and with the one the catalogue lists; `current_package` (what a new version is compared with: Intune, else the installer), `found_by_check` (is this download the link an update check found?), `feed`/`feed_watched` in the comparison, `apply_update(watch_feed=)` |
| `macpackager/importer.py` | Import from Intune: `load_app`/`read_app` (Graph app → `AppSnapshot`: what a recipe holds, and `warnings` for what it can't), `parse_assignment` (one Graph assignment in recipe terms; also used by the preview), `suggest`, `create_project` (recipe linked to the app, Intune scripts, icon, state) |
| `macpackager/progress.py` | Progress bar pinned below the logs (`echo()`, `BarAwareHandler`) |
| `macpackager/intune/auth.py` | MSAL `TokenProvider`: browser (loopback) or device code sign-in, both cancellable; client credentials; `from_config()` |
| `macpackager/intune/graph.py` | Graph client (beta): waits out 429/5xx (`max_wait`), repeats GET/PATCH after a network error, `GraphUnavailable` |
| `macpackager/intune/groups.py` | `check_assignments()`: looks the assignment groups up (exists, unique, users or devices) and judges them; `problems()` |
| `macpackager/intune/scopetags.py` | `check_scope_tags()`: names to ids, existence; `list_scope_tags`; works with ids alone when the permission to read tags is missing |
| `macpackager/intune/encrypt.py` | Intune encryption, ProfileVersion1 |
| `macpackager/events.py` | `Reporter`: log lines, warnings (`warn`), byte progress tasks, stages. `CliReporter` (terminal bars), `EventReporter` (structured events for SSE) |
| `macpackager/workflow.py` | `build_project()`, `publish_project()`: group check → fingerprint check → build → publish → state → appId write-back; `uploaded_before()`, `missing_installer()`. Used by CLI and web; `delete_from_intune()` (app deleted, project unlinked and kept) |
| `macpackager/recipe_io.py` | Writes `recipe.yaml` with ruamel round-trip (comments kept), validates before replacing; `save_recipe`, `render_recipe`, `set_app_id`, `set_update_source`, `clear_app_id` |
| `macpackager/intune/content.py` | Platform-neutral: content version + encrypt + blob upload + commit, `assign`, `search_groups`, `group_names`, `portal_url` |
| `macpackager/intune/macos.py` | `macOSPkgApp`: metadata/detection bodies, `publish()`, `update_metadata()`, `list_pkg_apps()`, `get_app()` (one app with its assignments; `AppUnavailable` if the id names no macOS PKG app), `find_app()` (id or unique name), `scope_tags_body()`, `delete_app()` |
| `macpackager/cli.py` | `inspect`, `init`, `build`, `publish` (`--dry-run`: the preview as text), `update` (without an installer: what the update source offers, else the recipe's link), `check` (look for new versions, one project or all), `upload`, `apps`, `import`, `groups`, `ui`, `config show|signing|prefix|intune` |
| `macpackager/web/app.py` | FastAPI app factory + security middleware (Host check, per-launch token → cookie, CSRF header) |
| `macpackager/web/jobs.py` | `JobManager`: one worker thread, per-job event buffer, `macpackager` log capture |
| `macpackager/web/auth.py` | `AuthService`: silent tokens for API calls, interactive sign-in only inside jobs (`browser_signin` / `device_code` / `signin_end` events), `cancel_signin()`, `reset()` when the Intune settings change |
| `macpackager/web/api_macos.py` | `/api/macos/projects` list/detail/icon/scripts, `build` + `publish` jobs (one per project), `/projects/{n}/intune` live app state, `/apps`; M3: `PUT /projects/{n}` (`?dry_run=true` → diffs + validation; scripts saved with the recipe, rolled back on error; `expected_sha` guards hand edits), `upload?kind=file|script|icon|source`, `file?rel=`, `raw?rel=`; M4: `POST /incoming` (upload without project), `POST /inspect` (job), `GET /incoming/{id}/icon`, `POST /projects` (create); M5: `installer` in the detail, `POST /projects/{n}/inspect` (job), status `nosource`, `warnings` in the dry run; phase 2: `GET /apps` (tenant's PKG apps with the linked project), `GET /apps/{id}` (import preview), `POST /import`, `import_warnings` in the detail; session 6: `GET /projects/{n}/plan` (the publish preview), `POST /projects/{n}/update` (`?dry_run=true` → the comparison), `uploads` in the detail; session 8: `POST /inspect` with `url` (download into `.incoming/<id>/`, then inspect, one job), `download` in the detail and in the comparison, `signer` in `installer`; session 9: `update` in the list and `updates` in the detail (`tracker.status`), `POST /updates/check` (every project that is due; `?force=true`), `POST /projects/{n}/check`, `PUT /projects/{n}/updates` (`sparkle` or `cask`, or neither: stop), `GET /projects/{n}/casks?q=` (the catalogue search), `feed` in the inspection and `feed`/`feed_looked` in `installer`, `watch_feed` in `POST /projects` and `POST …/update`, `keeps_link` in the comparison, `.zip` in uploads; session 10: `POST /projects/{n}/delete` (job), `scope_tags` in the import preview, `roleScopeTagIds` in the live state |
| `macpackager/web/api_common.py` | `/api/info`, `/api/auth/*`, `/api/groups`, `/api/groups/check`, `/api/jobs` (+ SSE), `/api/settings`, `/api/fs/browse`, `/api/scope-tags` |
| `macpackager/web/server.py` | `macpackager ui`: binds 127.0.0.1, prints/opens the tokenised URL |
| `macpackager/web/static/` | `index.html` (Alpine templates), `app.js` (shell; conn/auth/console/toast/picker/settings stores), `platform/macos.js` (list, detail, edit mode, payload tree, group check, wizard, import view, publish preview, update flow, new versions and the catalogue search), `platform/macos-recipe.js` (pure: draft ↔ recipe conversion, payload tree model), `api.js` (fetch + SSE + XHR upload, `api.hooks`), `app.css`, `vendor/` (Alpine 3.14.9, provenance in its README) |
| `tests/browser/` | Not unit tests: `cdp.py` (headless Chrome driver) and `serve_fake.py` (UI server with pretend sign-in and Graph, including three apps to import; it keeps what a publish sends) for clicking through the page; README there |
| `tests/` | `test_core` (real builds, installer contents), `test_signing`, `test_publish` (fake Graph, workflow, group check, Graph client retries, missing installer), `test_recipe_io`, `test_events` (reporter, auth), `test_web` (API, security, jobs/SSE, save/upload), `test_scaffold` (suggestions, templating, CLI init), `test_import` (Graph app → project, the round trip back to Graph, publish of an imported project, CLI, API), `test_plan` (the preview against a pretend Intune, and that preview and publish agree), `test_update` (version comparison, a new installer by reference/copy/move, API with real pkgs, CLI), `test_download` (links, downloads from a web server on this Mac, the signer, a link through recipe, state, Update…, API and CLI), `test_tracker` (a feed and a catalogue served from this Mac: reading them, the recipe block, what an answer means as the project changes, the catalogue copy and the search, CLI and API), `test_zip` (what a zip may hold, what is refused, a build from a zip, links, API), `test_web_js` (jsc: draft↔recipe round trip, payload tree, the macOS view and the stores on a fake network, Alpine expression + JS syntax, balanced tags), `test_scope_delete` (scope tags from recipe to Graph, delete, API and page) |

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
- **Apple's packaging tools report no progress, and their temporary files can't be watched**
  (unlinked, or in a folder that can't be listed; `TMPDIR` is ignored). A build step is followed
  by the bytes its process has written (`util.bytes_written`), against an estimate of the total.
- **A stopped `pkgbuild` leaves its half-compressed payload** in the system's temporary folder,
  gigabytes for a big app: `util._stop` looks up that folder before it ends the process.
  Commands run in their own process group, so that a Ctrl+C in the terminal goes that way too.
- **Mounting and unmounting a disk image are not cancelled half-way** (`interruptible=False`).
- **A publish can be cancelled only until `no_longer_cancellable()`**, right before the first
  change in Intune. New steps that change something there belong after it.
- **`/assign` replaces all assignments.** The recipe is the source of truth, also when its list
  is empty (below).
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
  AllDevices VirtualGroup"); available apps go to users. A real device *group* is different:
  Intune accepts it at `/assign` without any error (tried in session 4 with an assigned and a
  dynamic device group) and the app is then offered to nobody. The group check's warning is
  the only place the user learns of it; don't turn it into an error on Intune's account.
- **The group check runs before anything else in a publish** (`workflow.check_assignments`,
  right after the sign-in): an unresolvable group must stop it before the app is created,
  also on the metadata-only path, so the PATCH doesn't go out with assignments that can't
  follow. Users-or-devices is a snapshot of up to 999 members, so it only ever warns. A
  lookup that fails (403, throttled) is "unchecked", never a verdict.
- **A POST is not repeated after a network error** (`graph.RETRY_AFTER_NETWORK_ERROR`): the
  request may have arrived, and a second "create app" makes a duplicate. GET and PATCH are.
- **Upload URLs stay out of messages.** The Azure URL carries the upload signature, and
  `requests` puts the URL into its exception texts: use `graph.network_reason(exc)`.
- **A missing installer doesn't block metadata.** With an upload on record for the recipe's
  appId (`workflow.uploaded_before`), Publish updates metadata and assignments and warns;
  Build, a first publish and Force upload stop with `missing_installer()`. Project status
  `nosource`.
- **Installer contents are a cache, not a fact** (`state.load_contents`): valid only while the
  installer file's name, size and mtime are the ones it was made for. Writing it must not
  touch `updated` in the state file (that is "last upload" in the UI).
- **An imported project is the missing-installer case, on purpose.** `state.save_import` records
  the app's package as uploaded (`app_id`, `content_version`), without `fingerprint` and
  without `updated`. So: no installer → Publish sends metadata and assignments
  (`workflow.uploaded_before`); installer put in place → `needs_upload` is true and Publish
  uploads a new content version to the same app. Don't write a fingerprint at import: nothing
  built here is known to match the package in Intune.
- **Publishing an imported project unchanged must change nothing in Intune.**
  `test_publishing_unchanged_sends_what_intune_has` sends an app through `importer` and back
  through `metadata_body`/`assignment_body`. Scripts and icon are written byte for byte.
  A field added to `metadata_body` needs its counterpart in `importer.read_app`.
- **What a recipe can't hold is a warning, never a silent drop** (assignment filters, other
  intents and targets, other icon types): `/assign` replaces everything. The warnings live in
  the state file (`imported.warnings`) and are repeated in the Publish confirmation and the
  job log until something was published from the project (`state.import_warnings`).
- **`largeIcon` is null in a list answer** (`GET mobileApps?$filter=…`), also for apps that
  have an icon. Scripts and icon need the single `GET mobileApps/{id}`.
- **Strings are quoted when YAML 1.1 would read them as something else** (`recipe_io._convert`,
  `scaffold.yaml_scalar`): ruamel writes YAML 1.2, where `yes`, `on` or `12:30` are plain
  strings; `load_project` reads with PyYAML, where they are true and 750. Found by the import
  round trip; an owner or notes field of "yes" typed in the editor had the same problem.
- **The preview follows `publish_project` decision by decision** (`plan._decide`): the order of
  the checks (installer missing, no appId, force, fingerprint) is the same in both. A change
  to one needs its counterpart in the other; `test_upload_after_the_installer_was_put_in_place`
  runs a real publish after each preview to hold them together.
- **A publish also takes away** (user's decision, 2026-12-20; before that it left both alone).
  A recipe without assignments removes the app's: `content.assign` reads the app's assignments
  and sends an empty list only if there are any, with a warning in the log that says how
  many went (preview: mode `clear`, rows `remove`, and a warning). An Intune script the
  recipe doesn't have is sent as `null` by `metadata_body`, which removes it (preview: row
  `removed`). Use `null`, not an empty `scriptContent`: that leaves an empty script object.
  A new app has nothing to remove: `macos.publish` leaves null scripts out of the create
  and skips the empty assign (`existing=False`).
- **The command line asks before a publish takes away** (session 7): `cli._confirm_removals`
  reads the app (`plan.removals`: scripts the recipe lacks, all assignments when it has none)
  before `publish` and `upload`, lists them and asks; without a terminal it refuses unless
  `--yes`. The page needs none of this: it shows the preview before every publish. Assignments
  replaced by others are not asked about (that was always how `/assign` works).
- **An imported app whose assignments could not be taken over loses them all at the first
  publish.** The import warning says so and the preview shows them as removed; before the
  change above such a recipe left them alone. Keep that warning loud.
- **Intune refuses PATCH and `/assign` for an app without a committed package** ("PublishingState
  is not 'Published'"). The tool never gets there: a new app is uploaded before it is assigned,
  an update uploads before it patches, and the metadata-only path needs an upload on record.
- **`plan._read_live` catches only `AppUnavailable` and Graph errors.** `NotSignedIn` is a
  `PackagingError` too and must pass through, or an expired session would be reported as "the
  app is gone". The plan endpoint turns it into a plan without the comparison (`signed_in:
  false`), and the page then asks the auth store whether the session ended.
- **Update… changes the recipe, never the state.** The state keeps saying what is in Intune
  (`version`, `bundle_id`, `content_version`) until an upload; that is what `check_update`
  compares with and what the preview shows as "1.0 → 1.1".
- **An inspected installer that was chosen by path is remembered on the server**
  (`.incoming/<id>/source-path`): `POST …/update` takes only the `incoming_id`, so the
  comparison and the update can't be about two different files.
- **`kept` in the upload history is name and size only**; the checksum is recorded for the day
  a kept package is uploaded again and has to be compared then.
- **A redirect is checked before it is followed** (`download._open` follows them by hand).
  With `allow_redirects=True` requests had already sent the request to the plain-http address
  by the time the check ran; a test counts the requests.
- **Where a download ended up is kept without its query string** (`download._bare`): release
  assets and CDNs redirect to signed, short-lived addresses. Kept whole, the signature would
  sit in the state file and on the page, and the same file would look like another one at
  every check. The link as the user gave it (`url`, in the recipe) stays whole.
- **A download counts as an upload from then on** (`info["uploaded"]`): the file is in
  `.incoming/<id>/` and is moved into the project's `source/`. `download.json` next to it is
  what tells the two apart; its link goes into the recipe, its record into the state file.
- **The download record is like the contents cache:** writing it must not touch `updated`
  ("last upload"). A new installer chosen as a file leaves the recipe's link alone.
- **The signer is a warning, never a refusal** (user, 2026-12-21). It is compared with the
  signer recorded with the last upload (`state.signer`), else with the project's own
  installer. No record (uploads before session 8, an import): nothing is said.
  `read_signer` only reads; `None` means unsigned, ad hoc, or unknown.
- **`describe_contents` now has a `signer` key.** Two tests compare the whole dict.
- **A check never changes the recipe and never publishes** (user, 2026-12-21). `tracker.check`
  writes one key of the state file (`update_check`) and nothing else; what it found goes through
  Update… and the publish preview. Don't add a path that takes an update without the comparison.
- **The answer of a check is read against the project as it is now** (`tracker.status`), not
  against what it was at the check: the record holds what the source offered, the state is
  worked out on every read. *staged* (the newer version is the project's installer, not
  published) must not show the note or the flag again.
- **A record belongs to the source it was asked of** (`kind` + `ref`): after the recipe names
  another one, the old answer is not shown. A failed check keeps the version found before and
  says that it is from before (`error` next to `found`).
- **A link found by a check is not the recipe's link** (`update.found_by_check`): it is good for
  one version. It is recorded with the download (state), but `download: url:` stays what the
  user gave. Before this, **Get** wrote a versioned link into the recipe, which **Update…** then
  offered again for the next version.
- **For the catalogue, the recipe's own download link wins** (`status.get_url`, `get_from:
  recipe`): the catalogue's link is a volunteer's pointer (often the consumer dmg, or the Apple
  silicon build), the recipe's is the user's choice. The catalogue's checksum is only compared
  when its own link was fetched.
- **The catalogue's main link is the Apple silicon installer**; the Intel one is under
  `variations` (keys without `arm64_`). Seen in the real catalogue for about 1,600 entries
  (Slack, Zoom). Only pointed out in a note, not handled.
- **Feed and catalogue texts are untrusted**: a feed that defines XML entities is refused, sizes
  are capped (`FEED_MAX`, `CATALOGUE_MAX`), links from them pass `check_url` (https) before they
  are kept or shown as a link, and the page writes them with `x-text` only.
- **The page asks the server to look, the server decides what is due** (`tracker.due`, four
  hours): `checkUpdates()` runs on load and on focus (at most every 30 minutes),
  `recheckUpdates()` after a new project, a save or an update. A failed look is silent.
- **State files are written by more than one thread now** (a publish job, a check in the
  background): every change takes `state._LOCK` and replaces the file in one step. A new writer
  has to do the same, or a check can put back what a publish just changed.
- **A zip is checked before it is unpacked** (`sources._check_zip`: entry names, password, size)
  and unpacked with `ditto -x -k`, never with Python's zipfile: an app needs its symlinks,
  executable bits and extended attributes, or its code signature breaks.
- **`describe_contents` now has a `feed` key** (next to `signer`); contents kept before session 9
  don't, which is what `feed_looked` in the API tells apart from "looked, none".
- **Scope tags are the exception to "a publish also takes away"**: a recipe without `scopeTags`
  sends none and the app keeps its own. They decide who may see the app, so dropping them
  silently could hide it from its admins.
- **`DeviceManagementRBAC.Read.All` is optional and must not go into `auth.DELEGATED_SCOPES`**:
  asking for a scope nobody consented to would break every existing sign-in. Entra puts all
  consented scopes of Graph into the token, so granting it (and signing in again) should be
  enough; that is untried. The test tenant answers 403 without it (2026-12-22).
- **Intune accepts a scope tag id that doesn't exist** (987654, on a throwaway app, 2026-12-22):
  so an id that could not be looked up is a warning in the preview and the job log. Keep it.
- **`roleScopeTagIds` is empty in a list answer**, like `largeIcon`: the test tenant lists `[]`
  for an app whose single GET says `["0"]`. No tag and `["0"]` (Default) count as the same.
- **Delete sends the app id the user was shown**; the job refuses when the recipe names another
  one by then, or when the id is not a macOS PKG app. A 404 counts as deleted (somebody else
  did it, or the answer to an earlier try got lost) and only unlinks the project. That is also
  what a sign-in to the wrong tenant looks like, so the dialog says it. `state.forget_app`
  keeps the upload history, installer contents, download and update check.
- **Progress output:** while a bar is active, all output must go through
  `progress.echo()`. The UI will need the same events, for example streamed as
  server-sent events.
- **The client secret is never written to disk.** `MACPKG_CLIENT_SECRET` is environment
  only; `save_config` has no field for it and a test checks the file.
- **Environment beats the config file** for tenant, client id and sign-in method
  (`config.resolve_intune`). The Settings dialog shows such a field read-only and sends the
  stored value back unchanged, so saving never copies an environment value into the file.
- **The projects folder is never created or moved by a setting.** `normalize_projects_dir`
  refuses a folder that does not exist, so a typo or a synced folder whose client is not
  running can't turn into a new empty folder; an unchanged stored value is not checked
  again, so the other settings can still be saved while the folder is unavailable. A folder
  given with `--projects-dir` or `MACPKG_PROJECTS_DIR` wins for that run and is never
  replaced by Settings (`WebContext.projects_source`).
- **Browser sign-in can't be interrupted inside MSAL** (`acquire_token_interactive` blocks
  until the redirect or the timeout). `TokenProvider._browser_flow` runs it on a helper
  thread and waits on a cancel event; after a cancel the abandoned loopback listener just
  times out (5 min). Don't call it directly on the job worker: one stuck sign-in would
  block every build and publish.
- **Always pass `prompt="select_account"`** for browser sign-in. Without it the browser's
  current Microsoft session is used silently, which is often not the admin account.
- **The token cache can hold accounts of another tenant or app registration** (shared file,
  environment overrides). `TokenProvider._silent` tries every account instead of the first,
  and a tenant or client id change in Settings signs out.
- **A 401 from the UI server is one of two things**, told apart by `code`: `session_locked`
  (the server was restarted; the page's token is from the earlier run) and `not_signed_in`
  (Microsoft). `api.js` reports them through `api.hooks`; a locked answer must not count
  as "the server is back" (it did once, see the test).
- **A job stream that ends without `end`** is followed up (`console._streamLost`): the job is
  asked for; unknown to the server = status `lost`, so the page never waits forever.
- **Tests must stay off the real `~/.config/macpackager`.** `TokenProvider` resolves
  `CACHE_PATH` at call time so tests can patch it; web tests use `clean_env()` to drop the
  developer's own `MACPKG_*` variables. To try the UI by hand without touching the real
  token cache or opening browser tabs, start it with `HOME=<tmp dir>
  MACPKG_CONFIG=<tmp>/config.yaml BROWSER=/usr/bin/true .venv/bin/macpackager ui --no-browser`.

## Start of the next session

1. Sessions 1–10 are on `main`, pushed to `origin` (session 9 from `feature/update-tracker`,
   session 10 from `feature/scope-tags-and-delete`; both are fully merged and can be deleted, like
   the branches below). Each piece of work used a short-lived
   feature branch, merged into `main` and pushed at the user's request (session 6: two
   branches, both merged the same day). Check `git status` and `git log main..` first. The
   local branches `feature/web-ui`, `feature/m5-polish`, `feature/import-from-intune`,
   `feature/phase2-update`, `feature/publish-removes` and `feature/cli-confirm-removal`
   (session 7) and `feature/download-source` (session 8) are fully merged and can be deleted.
2. `uv sync`, then `uv run python -m unittest discover -s tests` (323 tests, ~70 s; the
   `HTTP Request:` lines in between are httpx's log, not failures).
3. The user starts the UI with `uv run macpackager ui`. **After backend changes the
   server must be restarted** (static files reload, Python doesn't); bump `API_VERSION`
   (`web/api_common.py`) and `EXPECTED_API_VERSION` (`web/static/app.js`) together when
   endpoints change, so an outdated server shows a restart banner.
4. **The page can be tested in a real browser:** Chrome is installed, and `tests/browser/`
   drives it headless (README there). Do that for every change to `index.html` or the
   stores: in session 4 it found five things no other test could (below). Since session 7
   the Claude in Chrome extension's tools work in the CLI session too (the user's own Chrome,
   real sign-in; click by element reference, the window's size changes between screenshots);
   the headless route doesn't need them. Still no Node. Logic is checked with the jsc tests
   (`tests/test_web_js.py`) and the API with `curl`. The jsc tests can run the real
   `api.js`, `app.js` stores and `macosView()` on stubs (`SHELL_STUBS`, `NETWORK_STUBS`):
   write the logic so it can be called that way, and keep templates thin.

## Web UI: what exists (phase 1b, M0–M4, plus session 3)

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
  tokens (401 `not_signed_in`), interactive sign-in only inside jobs (events on the job stream).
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
- **Intune connection and sign-in (session 3, API_VERSION 6):**
  - Config: `intune: {tenant_id, client_id, sign_in}` in `config.yaml`; `macpackager config
    intune`; `config show` lists the effective values and their source.
  - Settings dialog: "Intune connection" block. `PUT /api/settings` with `intune` validates,
    saves and calls `AuthService.reset()`, so the next request builds a new provider (no
    restart). `GET /api/settings` returns the stored values plus `env` (overrides) and
    `app_only`.
  - Sign-in: `POST /api/auth/signin` takes an optional `{method}`; asking for a method
    replaces a sign-in that is still waiting. `POST /api/auth/cancel` ends a waiting sign-in
    (also one that a publish job started). Job events: `browser_signin`, `device_code`,
    `signin_end`; the page shows one banner for either method.
  - The method switch in the banner is only offered for sign-in jobs. For a publish job whose
    token expired, only **Cancel** is shown, because switching would fail that job.

- **Projects folder setting (after session 3, API_VERSION 7):** `projects_dir` in
  `config.yaml`. `WebContext.projects_source` says where the folder in use came from;
  for `config`/`default`, `PUT /api/settings` swaps `ctx.projects_dir` at once (refused
  while a non-sign-in job is active; the folder must exist and, from the web, be inside the
  browse roots). The page gets a `projects-dir-changed` bus event, reloads `/api/info` and
  the project list, and drops the open project/wizard (after a confirm if there are unsaved
  edits, via `settings.unsavedGuards`). The file picker has an `accept: "folder"` mode; its
  modal sits after the Settings modal in `index.html` on purpose (stacking and Escape order).
  Unit-tested (API, and the store in jsc) and tried over HTTP against a running server;
  **not** clicked through in a browser and **not** tried with a real synced folder.

- **M5 (session 4, API_VERSION 8), confirmed in headless Chrome and the tenant (see Status):**
  - *Group check.* `intune/groups.py`; `POST /api/groups/check` (silent token). The view
    (`macos.js`: `checkRows`, `assignSig`, `runGroupCheck`) checks the assignments on screen,
    debounced, not while a group field has the focus, and only shows results while the
    list is still the one they were made for. `publish()` runs it first: errors refuse,
    warnings go into the confirmation; signed out, the job's own check covers it.
    `PublishResult.warnings` → a toast after the job.
  - *Error states.* `conn` store (offline banner with polling, locked banner), `server-back`
    bus event (reload info, sign-in, lists; resync the job console), `reconnecting…` and
    `lost` in the Activity panel, `auth.expired()`, sign-in banner with the waiting job's
    name and a countdown (`console.signinReason` / `signinLeft`), Graph and blob retries
    reported as warnings in the job log, missing installer (above).
  - *Payload tree.* Model in `macos-recipe.js` (`macosPayloadTree`, `macosPayloadRows`): a
    view of the flat `files:` list, rebuilt on every change; rows are drawn by one `x-for`
    (no recursion in templates). Selection (`payloadSel`) decides where new files go
    (`payloadTarget`). Folders made in the UI (`payloadFolders`) are not part of the recipe.
    The same model draws the read-only Payload card (`payloadView`).

- **Import from Intune (session 5, API_VERSION 9):**
  - *Engine.* `importer.py`: `load_app` reads the app, its assignments and the group names;
    `read_app` turns that into an `AppSnapshot` (pure, no network); `create_project` writes the
    folder (template recipe, then the Intune keys merged in with `recipe_io`, the template's
    commented examples for the keys now set removed, a first comment line with the origin).
    Nothing existing is overwritten; a failed import removes what it wrote.
  - *CLI.* `macpackager import <app id or exact name> <project-dir> [--name --identifier --prefix]`.
  - *API.* `GET /api/macos/apps`, `GET /api/macos/apps/{id}` (preview: values, assignments with
    group names, warnings, icon as a data URL, suggested name/folder/identifier),
    `POST /api/macos/import`. All three use the silent token (401 `not_signed_in`), are
    synchronous (a handful of Graph reads) and change nothing in Intune. One project per app:
    an app whose id is in some recipe is refused with 409.
  - *Page.* `importer` state in `macos.js` next to `wizard`; the getter `flow` (wizard or
    import has the content area) replaced the `!wizard` conditions in the templates. Steps
    `apps` (list, filter, **Open <project>** for apps that are projects) and `app` (preview and
    form). `showCreated()` is shared with the wizard. The read view shows the import note
    while `detail.import_warnings` is not empty, and *Imported* in the Builds card.
  - *Status texts.* `project_status` words `nosource` and `changed` differently for an imported
    project that has not uploaded anything yet (`state.imported` and no `fingerprint`).

- **Publish preview, Update…, upload history (session 6, API_VERSION 10):**
  - *Preview.* `publish()` in `macos.js` gets the plan and opens the dialog (`planView`);
    `confirmPublish()` starts the job with the options the plan was made for. The getters
    `planHeadline`, `planButton`, `planAssignHead`, `planChange`, `planNotes` hold the words.
    The group check on the cards (`runGroupCheck`) is unchanged; the preview's own check
    comes with the plan. `planSignIn()` + `onAuthChanged()` reopen it after a sign-in.
  - *Update….* `updater` state next to `wizard` and `importer` (all three make `flow` true).
    The steps that choose, upload and inspect an installer are shared with the wizard:
    `flowChoose/flowPickUpload/flowDrop/flowUpload/flowInspect(key)` work on `this[key]`
    (`"wizard"` or `"updater"`), `flowDetected` hands over to `wizardDetected` or
    `updateDetected`. `updateApply()` ends by calling `publish()`.
  - *Upload list.* `detail.uploads` in the Builds card (`state.upload_history`).

- **Installer from a download link (session 8, API_VERSION 11):**
  - *Page.* The link field (`.link-row`) under Choose/Upload in both source steps; `flowUrl(key)`
    checks the link's shape and calls `flowInspect(key, { url })`, so the download is the first
    part of the inspect job (progress in Activity) and everything after it is the upload's
    path. `updater.url` starts with `detail.download.url`. `linkHost`, `signerText` hold the
    words. *Signed by* and *Downloaded from* in the wizard's details and in the comparison,
    *Signed by* and *Download link* in the Source card.
  - *Tried in headless Chrome* at 1440, 1250 and 760 px with a web server on this Mac
    (`python -m http.server` in a folder with the two Rectangle dmgs): http is accepted from
    127.0.0.1 only, which is what makes that possible.

- **Scope tags and Delete… (session 10, API_VERSION 13):**
  - *Scope tags.* `scopeTags` state (`loadScopeTags`, once per sign-in), the field in the Intune
    tab (`addTag` keeps the id of a known name, `removeTag`), `tagLabel` for every place that
    shows a tag; a row in the Publish preview when they change.
  - *Delete….* `askDelete()` reads the live app and opens the dialog (`deleteView`; `gone` for a
    404), `confirmDelete()` starts the `delete` job with the app id that was shown.

- **New versions and zip (session 9, API_VERSION 12):**
  - *List.* `p.update` (state, version) → the line `↑ 2.0.7 available` under the project's name.
  - *Note.* `trackAvailable` (only for state *available*): what was found, where, the notes, and
    **Get <version>…** = `startUpdate(get_url)`, which opens Update… and starts the download
    at once. Plain **Update…** has the found link in the field instead of the recipe's.
  - *Source card.* The row *New versions*: watched (`trackLine`, **Check now**, **Stop
    watching**) or not (`feedHint`: **Watch it** for a feed the installer names, **Look for the
    app's update feed** when the kept contents predate session 9, **Search the catalogue…**).
  - *Catalogue search.* `caskSearch` state and a modal: the server's matches for the app, a
    field that narrows them (`caskSearchInput`, debounced), **Watch this** (`pickCask`).
  - *Wizard and Update….* **Watch for new versions** (ticked when the installer names a feed);
    in Update… ticked only when the recipe watches nothing (`updateFeedOffer`).
  - *Edit, Source tab.* The field *Update feed* (`draft.updates_sparkle`); a recipe watched
    through the catalogue keeps its `cask:` unless a feed is entered.
  - *Tried in headless Chrome* at 1440, 1250 and 760 px, dark and light, with the real feed and
    the real catalogue (TESTING.md section 16).

Found in the user's Chrome (session 7, 2026-12-21), fixed:
- In a window of about 1190 to 1320px the two cards of the import preview (also the wizard's,
  Update…'s and the payload editor's) did not fit between the project list and Activity: the
  right card ran under the Activity panel and **Import** was cut off. The switch to one column
  went by the window's width (`@media (max-width: 900px)`); it now goes by the content area's
  (`@container content (max-width: 700px)` at the end of `app.css`; `.content` is the
  container). Headless Chrome had been run at 1440 and at a narrow width, never in between.

Found only in the browser (session 4), all fixed:
- A template expression that reads both `detail`/`recipe` and `draft` threw on Save: Save
  replaces `detail` first, which re-runs the expression before `x-if` removes the editor,
  with `draft` already null. Such expressions go into a null-safe getter (`installerSwapped`).
- Chrome kept running a cached `app.js` for minutes after it changed (no `Cache-Control` on
  `/static/`). The page and its scripts are now `no-cache`; before that, "static files
  reload" was only true by luck.
- Stacked toasts at the bottom covered the Save button of the Settings dialog, so a failed
  Save hid the button behind its own error. Toasts are at the top now.
- After a publish that had to sign in again, the top bar still said "Not signed in".
- A restarted server made `loadProjects` toast "session locked" under the banner saying so.

Alpine pitfalls hit in this session (keep in mind):
- `Alpine.raw()` in computed state hides reads, so it never updates (test guards it).
- Boolean attributes are only removed for false/null/undefined: `x || list.length` (0) or
  `a || b` ("") keeps `disabled`/`open` set (test guards `:disabled`, `:open`, ...).
- Push an object into a reactive array, then mutate `arr[arr.length - 1]` (the reactive
  copy), never the plain object you pushed; remove items by id. Not covered by a test.

## Next

- **Build stage 1 of Update apps** (the user, 2026-12-23: a new session builds it). Read PLAN.md section 6c
  first: the facts there come from the agent's log and differ from Microsoft's docs in places. In short:
  an optional second Intune app per project with the same package, `required`, and a generated Intune
  pre-install script that only lets it update an older copy.
  - Settle first, with the user: the recipe key and where the switch sits in the page (6c, "Proposed, not
    decided").
  - The hard part is not the script but that one project has two apps from then on: state, preview,
    publish, Delete… and import all assume one (list in 6c).
  - `prototypes/update-apps/` is reference, not shipped code: `update_only.sh` (the check), `recon.sh`
    and `read_recon.py` (stage 2). They are zsh and Python; the generated script should be `/bin/sh`.
  - Not part of it: stage 2 (groups that fill themselves). It needs the user's answers on where it runs
    and on the permissions.
  - The user tests in another tenant than the configured one, deploys there by hand, and wants recipes
    and scripts in full in the chat.
- **Session 10, open:** the user's own look; the permission `DeviceManagementRBAC.Read.All`, if
  they want names (untried, TESTING.md section 17). Not built: a delete on
  the command line, and deleting the project folder along with the app (the user asked for a
  button for published apps; the folder is left alone).

0. **Session 9 with the user.** Built on their answers of 2026-12-21: the feed is found in the
   app and offered, not searched for; the catalogue is searched and the user picks the entry;
   checks run while the page is open, until there is a hosted version; zip is in.
   - Their own look at it (TESTING.md section 16, the open boxes): the note, the *New versions*
     row, the search dialog, the options in the wizard and in Update….
   - Their projects watched for real. `projects/rectangle`: **Look for the app's update feed**,
     then **Watch it** (up to date at 2.0.6 as of 2026-12-21). `projects/chrome`: **Search the
     catalogue…** finds `google-chrome`; the catalogue's link is the consumer dmg, the project
     uses the enterprise pkg, so the pkg's link belongs into the recipe first (Update… with the
     link, or `download: url:` by hand), then **Get** fetches the pkg. Chrome 159.0.8154.113
     against 159.0.8154.108 in the tenant is a real update to try it with; ask before
     publishing.
   - Also still left of session 8: the user's own look at the link field and the signer rows,
     and the two open boxes in TESTING.md section 15.
   - *Open, ask when it comes up:* checks while the page is closed (a launchd job calling
     `macpackager check`) and a notification outside the page: the user said "while the page is
     open for now, until the hosted version". Whether a found update may ever be published
     without the click (so far: never).
   - *Not built, candidates:* the feed's EdDSA signature checked against `SUPublicEDKey` of the
     version in the project (`Found.signature` is kept for it); a catalogue search on the
     command line (a recipe can name `updates: cask: <token>` by hand); the catalogue offered
     in the wizard (today: in the Source card, once the project exists); a choice between the
     Apple silicon and the Intel installer of a catalogue entry; "skip this version"; release
     notes shown in the page (the feed's `<description>` is HTML and is not read).
1. Let the user look at M5, Import from Intune and session 6 once: the payload tree, the
   toasts at the top, the import view, the publish preview and the Update… screen are matters
   of taste as much as of function. One thing seen in session 6: two stacked toasts reach
   down over the project's buttons (Edit, Update…, Build, Publish) for a few seconds.
2. Session 6 against the tenant, what is left (TESTING.md section 13): a look at the test Mac
   for Rectangle 2.0.6, and the preview for an app with an assignment filter. The removals
   through the tool itself were done in session 7 on a throwaway app (the script with the
   command line, the last assignment in the page), which was deleted again.
3. Import against the real tenant, what is left (TESTING.md section 12): a new installer on an
   imported app. The import from the page and a Publish with a changed description from the
   page were done in session 7. **That publish changed the description of Rectangle in the
   test tenant; `projects/rectangle` still has the old one**, so its preview shows the
   description as a change and its next publish puts the old text back. Ask before
   publishing; note that the API refuses an app
   that already belongs to a project: start the server on a scratch folder
   (`macpackager ui --projects-dir <scratch>`), as in session 7, or import with the CLI into
   a folder outside the projects folder, as in session 5.
4. Done in session 7 (2026-12-21): a recipe that names an existing app and has no assignments
   yet (an appId typed by hand, an import where none fit) un-deploys that app at its first
   publish. The page shows that in the preview; the CLI now asks first (`--yes` to skip).
   Checked read-only against the tenant with a copy of the Rectangle recipe.
5. **Rollback: to be decided later** (user, 2026-12-20). Don't build it before the user has
   said how it should work. What is on the table (PLAN.md section 6):
   - The user's idea: always keep the latest x versions in Intune. What "keep" should mean
     was not spelled out; ask. A fact that bears on it, read from the tenant on 2026-12-20:
     Intune keeps every content version of an app (Rectangle lists 1 to 7, each with its
     committed file; only `committedContentVersion` says which one is served). So the older
     packages are already there, and nothing prunes them.
   - Two ways a rollback could work: upload a kept package from `dist/` again (the upload
     history has what that needs), or point `committedContentVersion` back at an earlier
     content version and patch the detection info to match. The second needs no upload and
     no local file, but whether Intune accepts it is untried.
   - Open either way: what a Mac that already has the newer version does with the older
     package (TESTING.md section 14). And for "keep x": whether old content versions can be
     deleted at all (untried).
6. Open checks, none blocking: projects in a real synced OneDrive/SharePoint folder (OneDrive
   is not installed on this Mac, so it needs the user's other machine), and the list in
   TESTING.md section 14.

Testing against the tenant without the user: the cached sign-in works silently
(`TokenProvider.from_config().silent()`), read-only Graph calls need nothing else. For a
publish, ask first; use a throwaway app with a name that says so, and delete it afterwards
(`DELETE /deviceAppManagement/mobileApps/{id}`).

Not built from the M5 list, on purpose:
- *New plist…* in the payload tree (a plist editor): phase 3.
- A full inventory of a vendor pkg's payload in the tree: it would mean reading the pkg's
  Bom on every inspection; the declared bundles are shown instead.

Loose ends:
- Wording: a pkg that is passed through is called a "vendor pkg" whose "vendor signature" is kept
  (`cli._print_build`, the Payload card), also when it is unsigned (seen with the throwaway
  package of session 7).
- The import list tells two apps of the same name apart by version only (the tenant has two
  "Rectangle"). Review changes shows the template's commented example lines as removed when
  the last assignment goes.
- Preview: the icon is only compared when the recipe names one (`intune.icon`); the icon a
  build extracts from the app is not known before the build. An icon the recipe doesn't name
  is not removed from the app (unlike scripts and assignments). Categories and
  the featured flag are neither sent by a publish nor shown. The upload path sends the same
  metadata as the metadata path plus the detection info, which the preview shows as the
  version change only.
- Update…: `compare_versions` goes by the numbers in the version strings; `1.0` against
  `1.0-beta` is "not comparable". A `.app` can only be chosen on this Mac, not uploaded (as in
  the wizard). Old installers pile up in `source/` unless their deletion is ticked.
- Download link: an abandoned download stays in `.incoming/` until the housekeeping removes it
  (24 h), as an abandoned upload does. `macpackager update` downloads into a `.download-*`
  folder inside the project and removes it afterwards. The page offers the recipe's link at
  Update… but does not ask the server first whether it serves something new (the command line
  does, with `probe`); that belongs to the tracker. A failed download is reported twice in
  the page (in the wizard and as a toast), like a failed inspection. A link with a token in
  its query string is saved in the recipe as given.
- Update tracker: a feed entry without `sparkle:shortVersionString` is compared by its
  `sparkle:version`, which for some apps is a build count and not the version people see (then
  the answer is "unknown" or wrong; the user sees both numbers). A beta that a vendor puts on
  the feed's default channel is offered like any version. Feeds that set `SUFeedURL` while the
  app runs, and apps inside a pkg, are not found (the catalogue is for those). Catalogue
  entries with `version: latest` can't be watched. The search needs the app's file name or
  bundle id to be sure; for a project without them (an import without installer and without an
  upload on record) it goes by the name alone. The catalogue copy is per Mac
  (`~/.config/macpackager/cache/`), not in the projects folder.
- Zip: a zip inside a zip is not opened; `.tar.gz`, `.7z` and the like are refused. The archive
  is unpacked again for every inspection and build (seconds for an app of some hundred MB).
- Upload history: capped at 50 entries; projects imported or published before session 6 start
  with an empty list. `dist/` is never cleaned up.
- Import: the same installer that is already in Intune, put into an imported project, is
  uploaded again by the next Publish (no fingerprint to compare with; harmless, one more
  content version). Assignment filters are not supported by recipes, on purpose (2026-12-23): the
  portal offers none for PKG apps. The same goes for the `uninstall` intent (refused), and for
  uninstall on device removal, iCloud backup and automatic updates (no Graph settings type for
  `macOSPkgApp`; those belong to LOB/VPP apps).
  Imported recipes hold group ids without the names (the page shows the names live).
  `macOSDmgApp` and `macOSLobApp` are not listed and can't be imported. The user has such
  apps, and decided on 2026-12-20 that this is fine: all apps are migrated once (as new PKG
  apps made with this tool), so no import path for those types is needed.
- Projects in a synced folder (see README): `dist/` and `.incoming/` sync along with the
  rest. If that turns out to be too much data, the candidates are keeping build output and
  wizard uploads outside the projects folder, or defaulting the wizard to "copy into the
  project" when the folder is synced. Whether OneDrive syncs the dot-file
  `.macpackager-state.json` is unchecked.
- Sign-in: a waiting browser sign-in holds the single job worker for up to 5 minutes unless
  cancelled (device code did the same for 15). A cancelled browser sign-in leaves its
  loopback listener open until that timeout. MSAL logs the full authorize URL at INFO to
  the terminal; harmless (no secret in it), but noisy.
- The group check asks Graph twice per group on every change of the assignment list
  (debounced). Fine for a handful of groups; if it gets slow, cache per group id for a minute.
- `publish` resolves a group name twice (check, then `/assign`). Harmless, one extra call.
- Starlette warns that `httpx` is deprecated for its TestClient (suggests `httpx2`). It
  still works; the user decided to keep `httpx` for now.
- Test tenant cleanup: the wizard-created `rectangle-test` app (`3469b2e9-…`) and
  `projects/rectangle-test` from session 2 are still there (left alone in session 4).
  Rectangle itself is on 2.0.6, content version 7 (session 6), with the description of
  session 7. The throwaway apps of sessions 4, 6 and 7 were deleted again.

## Later (phase 2+)

Checks while the page is closed and the feed's signature (see "Next", item 0); rollback to an earlier upload (to be decided, see "Next"); notarisation; shellcheck and script templates; categories;
batch "update all"; Windows. See `PLAN.md` sections 6 and 7.
