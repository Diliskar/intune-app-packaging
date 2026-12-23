# macOS App Packaging & Intune Publishing — Plan

## 1. Goal

Replace the JAMF Pro "upload a package, done" experience with a tool that lets a
Mac admin:

1. start from a vendor installer (`.dmg`, `.pkg` or `.app`),
2. add any files (plists, config profiles, scripts, licence files…) Composer-style,
3. build a deployable package,
4. create the app in Intune, upload it and set assignments without opening the portal,
5. *(phase 2)* pick an existing Intune app and push a new version of it.

macOS only for now; Windows (Win32/.intunewin) is a possible later addition.

## 2. Key decisions

### Output format: always `.pkg`

| | PKG | DMG |
|---|---|---|
| Arbitrary files at arbitrary paths | ✅ | ❌ (Intune only copies the `.app` to /Applications) |
| Pre/postinstall scripts inside the package | ✅ | ❌ |
| Intune pre/post scripts (agent-run) | ✅ macOS PKG app type | ✅ |
| Combine a vendor pkg + own files | ✅ (distribution archive) | ❌ |
| Install receipts (`pkgutil --pkgs`) | ✅ | ❌ |

A DMG can only install an app, so it can't do what Composer does. **The tool always
produces a flat distribution `.pkg`**, whatever the input was.

### Intune app type: "macOS app (PKG)" (`macOSPkgApp`)

| Type | Graph type | Notes |
|---|---|---|
| **macOS app (PKG)** | `macOSPkgApp` | Unsigned pkgs allowed, Intune pre/post install scripts, detection by bundle id/version. **Use this.** |
| macOS LOB app | `macOSLobApp` | Needs a signed distribution pkg, no scripts. The old route. |
| macOS app (DMG) | `macOSDmgApp` | App-only, see above. |

Signing with the organisation's *Developer ID Installer* certificate is optional. A
global setting (`macpackager config signing --default on`) signs every package by default,
and each project can opt in or out (`signing.enabled` in the recipe; `--sign`/`--no-sign`
per build). Vendor pkgs that are passed through are never re-signed. In the UI this becomes
a global setting plus a per-package "Sign package" toggle on the Review step.

### Stack: Python engine + CLI now, local web UI next

```
┌──────────────────────────────┐
│  Web UI (browser, localhost) │   phase 1b: wizard + project list
└──────────────┬───────────────┘
               │ REST + server-sent events (build/upload progress)
┌──────────────▼───────────────┐
│  API (FastAPI)               │   thin layer, no packaging logic
└──────────────┬───────────────┘
┌──────────────▼───────────────────────────────────────────────┐
│  Engine (macpackager)                         ← PoC is here   │
│  sources.py   inspect dmg/app/pkg, bundle ids, versions, icon │
│  builder.py   staging root, files, scripts, pkgbuild/product… │
│  project.py   recipe.yaml model                               │
│  intune/      auth (MSAL) · graph · encrypt · upload · assign │
└──────────────┬───────────────────────────────┬───────────────┘
               │ pkgbuild/productbuild/pkgutil │ Microsoft Graph (beta)
               ▼ hdiutil/ditto/sips            ▼
          macOS tooling                    Intune tenant
```

Why this split:
- **All logic lives in the engine.** The CLI and the UI both call it, so anything you
  can click you can also script (CI, scheduled runs).
- A **local web UI** is quicker to build than SwiftUI. It can later run as a small
  internal service, and the UI and Graph layers carry over if Windows support is added.
  If a native Mac app is wanted later, the engine can be bundled behind a SwiftUI shell.
- It only needs tools that ship with macOS plus a handful of Python packages (managed with uv).

### Projects are folders ("recipes")

Each app is a folder that you can keep in git:

```
projects/firefox/
├── recipe.yaml        source, identifier, files, scripts, Intune metadata, assignments, appId
├── files/             things to drop into the package
├── scripts/           pkg pre/postinstall and/or Intune pre/post scripts
└── dist/              build output (git-ignored)
```

Storing `appId` in the recipe after the first publish is what makes **updates** simple
later: swap the source file, build, publish → new content version on the same app.

## 3. Packaging logic

| Input | What's built |
|---|---|
| `.app` / `.dmg` containing an `.app` | Component pkg: the `.app` goes to `/Applications` with bundle relocation **off**, plus your files and scripts. This is wrapped in a distribution pkg. |
| `.pkg` / `.dmg` containing a `.pkg`, **no changes** | Vendor pkg passed through byte-for-byte, so the vendor signature is kept. |
| `.pkg`, **with changes** | The vendor pkg is expanded and its components re-flattened. Your component (files and scripts) is added **after** them, and everything is wrapped in a new distribution. The vendor signature is lost, which `macOSPkgApp` accepts. Vendor `Distribution` install checks are dropped too. |

Some details that matter:
- `BundleIsRelocatable = false`. Without it, Installer "follows" a stray copy of the
  app (for example in ~/Downloads) and updates that copy instead.
- Ownership `root:wheel` (`--ownership recommended`). Intermediate folders are forced
  to 755 so a restrictive umask can't break `/Applications` or `/Library` permissions.
- Detection info (`primaryBundleId`, `includedApps`) is read from the app's
  Info.plist or from the pkg's `PackageInfo`, so there's no manual typing.
- The app icon is pulled from the `.icns` and converted to PNG for Company Portal.

Two kinds of scripts are kept separate on purpose, both in the recipe and later in the UI:
- **pkg scripts** (`scripts.preinstall/postinstall`) are run by macOS Installer and
  travel with the package. Use them for anything the payload depends on.
- **Intune scripts** (`intune.preInstallScript/postInstallScript`) are run by the
  Intune agent around the install. Use them for tenant-specific steps.

## 4. Intune upload flow (implemented)

1. `POST /deviceAppManagement/mobileApps` creates a `macOSPkgApp` with its metadata,
   detection info, min OS, scripts and icon (or `PATCH` if `appId` is set).
2. `POST …/microsoft.graph.macOSPkgApp/contentVersions`
3. Encrypt the pkg: AES-256-CBC + HMAC-SHA256, `ProfileVersion1`.
4. `POST …/contentVersions/{v}/files` with name, size and encrypted size, then poll
   until `azureStorageUriRequestSuccess`.
5. Upload 6 MiB blocks and a block list to the Azure SAS URI. The URI is renewed
   via `renewUpload` on long uploads.
6. `POST …/files/{f}/commit` with `fileEncryptionInfo`, then poll until `commitFileSuccess`.
7. `PATCH mobileApps/{id}` with `committedContentVersion`.
8. `POST mobileApps/{id}/assign` with required/available, groups by
   name or id, `allDevices`/`allUsers` and exclusions. **This replaces all existing
   assignments**, so the recipe is the source of truth.

Auth uses MSAL: browser (default) or device code sign-in for admins, or client credentials
for automation. Tenant and client id come from the global config or the environment.
Permissions: `DeviceManagementApps.ReadWrite.All`, and `Group.Read.All` to resolve
group names.

## 5. UI design (phase 1b)

### Decisions (agreed 2026-12-16)

| Topic | Decision |
|---|---|
| Frontend | Plain HTML/JS + **Alpine.js** vendored in the repo, served by FastAPI from `macpackager/web/static/`. No Node, no build step. The REST/SSE API is the contract, so a React rewrite later would only replace `static/`. |
| Backend | **FastAPI + uvicorn** (regular dependencies). Python >= 3.12 (3.14 in use), environment managed with **uv**. |
| Hosting | Localhost only (`127.0.0.1`), single user, the existing MSAL sign-in. Shared hosting is not planned yet. |
| Scope v1 | Project list (open, edit, build, publish existing recipes) + new-package wizard + live log. The update flow stays phase 2. |
| Source pick | Server-side path field with a file browser (no copying of big installers) **and** drag & drop upload into `projects/<name>/source/`. |
| Windows | A **macOS \| Windows** tab bar from day one, with Windows as "coming soon". API routes and frontend modules are split per platform. |

### Architecture

```
macpackager/
  events.py          Reporter: log lines + progress (stage, done/total); CLI renders bars, web streams SSE
  recipe_io.py       write recipe.yaml (ruamel round-trip: comments kept, validated before replace)
  workflow.py        publish_project(): fingerprint check → build → publish → state → appId write-back
  intune/
    auth.py graph.py encrypt.py   shared
    content.py       generic: content version, encrypt, blob upload, commit, assign, group search
    macos.py         macOSPkgApp bodies, publish(), update_metadata(), list_pkg_apps()
  web/               (M1+)
    app.py           FastAPI, static files, Host check + per-launch token, `macpackager ui`
    jobs.py          single worker thread (one build/publish at a time), event buffer, SSE replay
    api_common.py    /api/auth, /api/groups, /api/jobs, /api/fs, /api/settings
    api_macos.py     /api/macos/projects, inspect, build, publish, apps
    static/          index.html, app.js, platform/macos.js, shared components, alpine.min.js
```

Shared UI parts (reused by Windows later): project list, Intune metadata form, assignment
editor with group search, live log, sign-in status. Platform modules define the wizard
steps and the recipe mapping.

**Localhost security:** any website could POST to `localhost` and publish with the cached
token. So the server only accepts the Host `127.0.0.1`/`localhost` (blocks DNS rebinding)
and requires a random per-launch token (passed in the opened URL, then a cookie + header).

### Milestones

| # | Content | Status |
|---|---|---|
| M0 | Engine: reporter/events, device-code callback + status/sign-out, recipe writer + `appId` write-back, group search, `upload.py` split into `content.py`/`macos.py`, `workflow.publish_project`. CLI output unchanged. | ✅ |
| M1 | Backend skeleton: `macpackager ui`, security middleware, job runner + SSE, auth/settings/fs endpoints. | ✅ |
| M2 | Project list + project detail (read-only) + Build/Publish with live log. | ✅ |
| M3 | Editing: all six steps as forms, save with YAML diff preview, file uploads. | ✅ |
| M4 | New-package wizard: create folder, source pick/upload, inspect, prefill; settings dialog. | ✅ |
| M5 | Polish: Payload tree, live group verification before publishing, error states, docs. | ✅ |

All of M0–M4 were confirmed in the test tenant, including a real package update with a
new installer version (see HANDOVER.md). M5 was clicked through in headless Chrome against
a pretend Graph, and then used for one real update of Rectangle in the tenant (TESTING.md,
section 11).

After M4 (session 3): the Intune connection (tenant, application ID, sign-in method) moved
from environment variables into the config file and the Settings dialog, and sign-in got a
browser flow next to device code. Not a milestone of its own; details in HANDOVER.md.

Also after M4: the projects folder became a setting (`projects_dir` in the config file,
`macpackager config projects-dir`, Settings → Projects folder; `--projects-dir` and
`MACPKG_PROJECTS_DIR` still win for a run). The intended use is a synced SharePoint or
OneDrive folder as the shared, backed-up store until there is a hosted version.

### Screens

A wizard for new apps, a project list for existing ones. Editing an existing project uses
the same six steps as free tabs. Each step maps 1:1 to a
recipe section, so the UI is really an editor for `recipe.yaml` plus Build/Publish buttons.

```
┌ macpackager ───────────────────────────────────────────────────────────────┐
│ Projects            │  New package                                         │
│ ─────────           │  ① Source  ② Payload  ③ Scripts  ④ Intune  ⑤ Assign  ⑥ Review │
│ ● Firefox  134.0  ✓ │ ┌──────────────────────────────────────────────────┐ │
│ ● Zoom     6.3.1  ✓ │ │   Drop a .dmg / .pkg / .app here, or Browse…     │ │
│ ● Slack    4.41   ! │ └──────────────────────────────────────────────────┘ │
│                     │  Detected:  Firefox.app                              │
│ [+ New package]     │    Bundle ID   org.mozilla.firefox                   │
│                     │    Version     134.0          [icon]                 │
│                     │    Type        App in DMG → will be built as PKG     │
└─────────────────────┴──────────────────────────────────────────────────────┘
```

**② Payload (Composer-style)**: a target-filesystem tree with drag & drop. Built in M5 as
drawn here, except *New plist…* (a plist editor is left for phase 3) and *Owner*, which is
always root:wheel and therefore only stated. The recipe stays a flat `files:` list; the tree
is a view of it. What the installer itself installs comes from the last build or inspection
(for a vendor pkg: the bundles it declares, not every file).
```
  Target filesystem                          │ Selected: policies.json
  ▾ /                                        │  Source  ~/proj/files/policies.json
    ▾ Applications                           │  Dest    /Applications/Firefox.app/
      ▸ Firefox.app            (from source) │          Contents/Resources/distribution/
    ▾ Library                                │  Mode    0644   Owner root:wheel
      ▾ Preferences                          │
          org.mozilla.firefox.plist  [+added]│  [Remove]
  [+ Add file…] [+ Add folder…] [+ New plist…]│
```
**③ Scripts**: two tabs (*pkg scripts* / *Intune scripts*) with an editor, templates
(for example "kill running app", "write managed pref", "add Dock item") and a shellcheck
lint step.
**④ Intune**: display name, publisher, description, category, min OS, icon,
"ignore app version" toggle, notes. Prefilled from detection.
**⑤ Assignments**: group search (Graph), with intent and include/exclude per row. Since M5
each row also shows what the group holds and the result of the check that Publish runs
first (`intune/groups.py`).
**⑥ Review**: a recipe diff and a *Sign package* toggle (prefilled from the global default), then **Build** (shows payload file list and size) and
**Publish**, with a live log streamed from the engine. When it finishes: a link to the
app in the Intune portal and the `appId` saved to the recipe.

## 6. Update flow (phase 2)

```
Projects ▸ Firefox ▸ [Update…]
  1. Drop new installer → detection shows 134.0 → 135.0 diff
  2. Payload/scripts carried over from recipe (review/adjust)
  3. Build → upload as new content version of the SAME app (appId)
  4. PATCH primaryBundleVersion/includedApps, optionally change assignments
```
The engine already supports this when `intune.appId` is set: it PATCHes the metadata
and uploads a new content version.

**Done (session 5): "Import from Intune"** (`importer.py`, `macpackager import`, the
*Import from Intune…* view). Decisions:
- The package can't be downloaded, so an imported project has no installer. It reuses the
  missing-installer path of M5: the state file records the app's package as uploaded
  (no fingerprint), Publish updates metadata and assignments, and the first Publish with an
  installer uploads a new content version.
- Publishing an imported project unchanged must send Intune what it already has (tested as a
  round trip through `metadata_body` and `assignment_body`).
- What a recipe can't hold (assignment filters, other intents and targets, other icon
  types) is a warning, kept in the state file until the first Publish, never dropped
  silently: `/assign` replaces all assignments.
- Only `macOSPkgApp`. `macOSDmgApp` and `macOSLobApp` are a different Graph type and can't
  be updated as a PKG app; bringing those over means creating a new app. Decided with the
  user (2026-12-20): no import for those types, because all apps are migrated once anyway.

**Done (session 6): the publish preview, the guided Update… flow, the upload history.**
- *Publish preview* (`plan.py`, `GET …/plan`, `publish --dry-run`). Publish no longer asks
  "Continue?": it shows what it will do to the package, the app details and the
  assignments, compared with Intune, and starts from that dialog. This is the "assignment
  changes shown as a diff" item, widened to everything a publish touches, because the same
  read of the app answers all three.
- *Update…* (`update.py`, `POST …/update`, `macpackager update`): steps 1 and 2 above as one
  path, ending in the publish preview (steps 3 and 4). Decisions:
  - The recipe is changed when the installer is accepted ("Use this installer"), not when it
    is published. Cancelling the preview leaves a project with a new installer and status
    *Changed*, the same as Edit → Source → Save.
  - The comparison is with the package in Intune (the state file's record of the last
    upload or of the import), not with the installer file that happens to be on this Mac.
  - Warnings (same or older version, another bundle id, no app in it) never block: the
    admin may have a reason, and Intune offers no rule to mirror.
  - The previous installer is kept unless the admin ticks its deletion.
- *Upload history*: every upload is recorded in the state file with the checksum of the
  package and the detection info of its build; the package files stay in `dist/`. The
  project view lists them. This is the data a rollback needs.

Still to do for phase 2:
- **Rollback: to be decided later** (user, 2026-12-20), so nothing of it is built. The
  options as they stand:
  - *Upload again.* Upload a kept package from `dist/` as a new content version of the same
    app (`macos.publish` with a `BuildResult` made from the history entry, after comparing
    the file's checksum). `macpackager upload <project> dist/<old>.pkg` already does that
    by hand.
  - *Switch back.* Intune keeps every content version of an app: read from the tenant on
    2026-12-20, Rectangle lists versions 1 to 7, each with its committed file, and
    `committedContentVersion` names the one that is served. A rollback could set that back
    to an earlier version and patch the detection info (`primaryBundleVersion`,
    `includedApps`, `fileName`) to match, without an upload or a local file. Whether Intune
    accepts an older `committedContentVersion` is untried.
  - *Keep the latest x versions in Intune* (the user's idea, not specified further). With the
    finding above this could mean: treat the last x content versions as the ones a rollback
    offers, and delete older ones. Today nothing is deleted, so they pile up in Intune;
    whether a content version can be deleted is untried. It could also mean something else
    (separate apps per version, say): ask before designing.
  - Open in every case: what happens on Macs that already have the newer version. Intune
    detects by bundle id and version, so it will try to install the older package there;
    whether macOS Installer then replaces a newer app depends on the package (pkgbuild's
    default for a bundle is to upgrade only). That has to be tried on a test Mac first, and
    the answer decides whether a rollback needs a differently built package.
- **Decided (user, 2026-12-20) and built: the recipe also takes away.** Until then a recipe
  without assignments left the app's assignments alone, and an Intune script removed from
  the recipe stayed on the app. Now a publish removes both. Tried on a throwaway app in the
  tenant first: `PATCH` with `"preInstallScript": null` removes the script (an empty
  `scriptContent` leaves an empty script object), and `POST /assign` with an empty list
  removes all assignments. An app without a committed package refuses both ("PublishingState
  is not 'Published'"). The empty `/assign` is only sent when the app has assignments, and
  the log says how many went.
- Optionally, *supersedence-like* behaviour: Intune has no macOS supersedence, so
  updating in place is the model.

## 6a. Installers from a link, and watching for new versions (session 8)

Two ideas of the user (2026-12-21), built as one feature in two steps.

**Step 1, done: the installer from a download link** (`download.py`, `macpackager init <link>`,
`macpackager update <project> [link]`, the link field in the wizard and in Update…).
- A download lands where an upload lands (`.incoming/<id>/`), so inspection, the comparison
  with Intune, the copy into `source/` and the publish preview are the existing ones.
- The link is part of the recipe (`download: url:`); what the server said about the file
  (ETag, date, size, checksum) is in the state file. `download.probe` + `unchanged` tell
  whether a "latest" link serves something new without downloading it.
- https only, every redirect checked before it is followed. A web page and a `.zip` are
  refused in words.
- Who signed the installer (`sources.read_signer`: name and team id) is shown and recorded
  with each upload. A different signer, or none, is a **warning** in the comparison, not a
  refusal (user's question 2026-12-21, "could this break it?": it only reads, and with
  updates approved by hand a warning is enough; it fits "warnings never block").

**Step 2, done (session 9): the update tracker** (`tracker.py`, `macpackager check`, the note
and the *New versions* row in the page; README, "Watch for new versions"). How it turned out:
- The source is one key in the recipe: `updates: sparkle: <feed>` or `updates: cask: <token>`.
  The answer of the last check is in the state file (`update_check`) and is read against what
  the project has *now*, so the same record says "available", then "in the project, not
  published yet", then "up to date" as an update goes through.
- The feed is found, not typed: `SUFeedURL` is read at every inspection. The catalogue entry
  is found by a search (the app's file name and bundle id against what each entry installs
  and quits) and picked by the user (decided 2026-12-21: search rather than type the token).
- Checks run while the page is open (user, 2026-12-21: until there is a hosted version): on
  load and on focus, each source at most every four hours, and on **Check now**.
- "Get <version>" fetches the feed's installer; for the catalogue it fetches the recipe's own
  download link when there is one (the catalogue's link is a volunteer's pointer, the recipe's
  the user's choice: Chrome's enterprise pkg). A link found by a check is not written to the
  recipe.
- Not built: verifying a feed's EdDSA signature (`sparkle:edSignature` against the
  `SUPublicEDKey` of the version in the project), checks while the page is closed, a
  notification outside the page, a catalogue search from the command line, the catalogue in
  the wizard (it is offered in the Source card once the project exists), per-processor
  installers (the catalogue's Intel link is only pointed out).

What was decided with the user on 2026-12-21, before it was built:
- **Checks run automatically, updates are approved by hand.** A check may download nothing
  or only look; it never changes the recipe and never publishes. An update found by a check
  goes through Update… and the publish preview like any other.
- **The sources, decided (user, 2026-12-21): the Sparkle feed where the app has one, the
  Homebrew cask catalogue for the rest;** Sparkle first, because it is the vendor's own feed.
  What was looked at:
  - The recipe's own link, when it is a "latest" link (ETag/date via `probe`): says "the
    file changed", the version only after a download. Already possible with step 1.
  - A Sparkle feed (`SUFeedURL` in the app's Info.plist): the vendor's own file, with
    version, link and release notes. Rectangle's dmg names one, so it can be found at
    inspection; its entries point at `download.rectangleapp.com` and carry the vendor's
    update signature. Not every app has one (Chrome doesn't).
  - The Homebrew cask catalogue (`https://formulae.brew.sh/api/cask/<token>.json`): version,
    link, usually a sha256. Community-maintained on GitHub, not by the vendors; it hosts no
    installers, its links point at the vendors' servers (Rectangle: the GitHub release;
    Chrome: dl.google.com, no checksum). What is trusted is the pointer and the version
    number; the signer comparison covers a pointer that leads somewhere else. Where an entry
    takes its version from is in its `livecheck` block (Rectangle: its Sparkle feed; Chrome:
    Google's version history API). How version bumps are reviewed there was not verified.
  - GitHub releases, a pattern on a release page: possible later; the page pattern is fragile.
- Shape: an `updates:` block per project naming the source, `macpackager check [project…]`,
  a check when the page loads and on a button (the result cached in the state file with its
  time), a badge in the project list ("2.0.6 → 2.0.7 available") with the release notes
  link, and one click into Update… with the link filled in.
- Open: where checks run while the page is closed (a launchd job calling `macpackager check`,
  or the hosted version), and whether a found update should be announced anywhere but in
  the page.

**`.zip` installers, done (session 9;** user, 2026-12-21: "if we need zip, include it", and
feeds often offer the app zipped). `sources.open_source` checks the archive (no password, no
entry that leads outside it, a size limit), unpacks it with `ditto -x -k`, which keeps the
symlinks and extended attributes a code signature needs, and finds the one `.app`, `.pkg` or
`.dmg` inside, at the top level or in the single folder that wraps everything. Files, uploads
and links accept it. Other archives (`.tar.gz`, `.7z`) are not opened.

## 6b. Scope tags and Delete (user's request 2026-12-22, session 10, done)

- **Scope tags** are optional in a recipe (`intune.scopeTags`, names or ids). A recipe without
  them leaves the app's tags alone, unlike scripts and assignments: tags decide which admins
  see the app.
- Names, and checking that an id exists, need `DeviceManagementRBAC.Read.All`. It is optional, so
  existing app registrations keep working; an id that can't be checked is a warning, because
  Intune accepts ids that don't exist.
- **Delete…** deletes the app in Intune and keeps the project, unlinked. Not built: a delete on the
  command line, and deleting the project folder with the app.

## 6c. Update apps (user's request 2026-12-23, session 12: evaluated and tested, not built)

**Goal.** Apps that update silently in the background, only on Macs that already have them, like
the "Update" apps Patch My PC (PMPC) deploys on Windows. PMPC has none for macOS: Intune has no
requirement scripts there, and their feature request is marked "Will not implement". Pckgr offers
it with an Installomator shell script instead of an app.

**What was tested.** By the user, by hand in the portal of another tenant, on one Mac (macOS 26,
agent 2611.024) with Rectangle 2.0.5, 2.0.6 and 2.0.7; steps and results in TESTING.md section 18.
"Log" below means read from that Mac's `IntuneMDMDaemon` log.

### How Intune behaves

1. **An Available app updates by itself once it was installed from Company Portal.** New since
   service release 2606 (agent 2606.013 or later): upload a new version to the same app, same bundle
   id. 2.0.7 arrived within 5 minutes, **with the app open**. So for apps people get from Company
   Portal, what macpackager does today is already the update system, own files included.
2. **A copy the user installed by hand is not updated that way.** The app was assigned and listed in
   Company Portal, but the agent's policy list did not contain it at the one check-in that was
   logged, and it did not update. Microsoft only says "the user already installed the app".
3. **"Ignore app version" = Yes probably switches this off.** The agent logs "Available app detect
   only, skipping installation" for the three Available apps that have it, not for the one without.
4. **The Intune pre-install script works as the missing requirement script.** Exit 1 = this Mac is
   left alone. A Required app with such a script updated a copy installed by hand (2.0.5 → 2.0.7),
   did not bring back a deleted app, and updated again when 2.0.5 was put back.
5. **The script runs before the download (log).** When it says no, nothing is downloaded: 8 runs, no
   download. Assigning an Update app to many Macs costs no bandwidth on those without the app.
6. **It is only asked when it matters (log).** The agent first compares the bundle id and version on
   disk. A Mac with exactly the published version counts as installed and the script does not run,
   whoever installed it. So only Macs **without the app or with a newer version** show as failed
   (0x87D3014A, -2016214710, "Pre-install script failed").
7. **Failures don't use anything up (log).** Each check-in tries 4 times (at once, then after 1, 2
   and 4 s), and the next check-in starts from the beginning. After 8 failures in two check-ins the
   update still went through at the third. Not tried over days.
8. **The agent checks in about every hour** (its configuration says 3600 s; Microsoft: since 2611).
   *Check status* in Company Portal does it at once; *Sync* in the admin center does not (Microsoft).
9. **A custom attribute runs at every check-in,** not every 8 hours as Microsoft writes (log: 6 of 6
   check-ins). Its result follows apps being deleted and added, and the time is updated also when
   the result stays the same.
10. **The agent warns about zsh:** "Script advisory on custom attribute policy … [zsh usage]" for
    `recon.sh`, at every run. It ran correctly all the same. What the warning announces is not known,
    so scripts that macpackager generates should be plain `/bin/sh`.

Not known: whether a big or always-open app behaves like Rectangle. Others report 0x87D30145 ("The
app is running and could not be updated") for PKG apps; it did not happen here. A running app
normally stays on the old version until it is restarted; nothing here restarts it.

### Stage 1: an Update app per project (build this first)

A project can have a second app in Intune, the Update app: the same package, `required`, with a
generated Intune pre-install script. One publish serves both, so their versions never differ. (Two
apps that detect the same bundle id with different versions would undo each other's work.)
It needs no new permission and nothing that runs in the background.

The script is `prototypes/update-apps/update_only.sh` (zsh, tested; to be rewritten for `/bin/sh`):
exit 1 if the app is not at its place, has another bundle id, has no version, or is not older than the
package; else exit 0. Cases it was tested with, for the unit tests:

| Installed | Package | Exit |
|---|---|---|
| nothing; another bundle id; no version | 2.0.7 | 1 |
| 2.0.5; 2.0.6; 2.0 | 2.0.7 | 0 |
| 2.0.7; 2.0.8; 2.1 | 2.0.7 | 1 |
| 2.0.9 | 2.0.10 | 0 |
| 2.0.10 | 2.0.9 | 1 |
| 26261.303.5165.1465 | 26261.303.5170.2 | 0 |
| 6.3.3-1205 / 6.3.3-1300 | 6.3.3-1300 / 6.3.3-1205 | 0 / 1 |

What the design has to respect:
- **It is Intune's script (`intune.preInstallScript`), never the pkg's.** Both apps use the same
  package, and inside it the check would also block first installs from Company Portal.
- **The version in the script is the one Intune detects** (`BuildResult.primary_bundle.version` and its
  `install_path`), not the recipe's `version:`. It has to be generated again with every upload.
- **The Update app always sends `ignoreVersionDetection: false`,** whatever the recipe says for the
  main app: with `true` an installed app never needs an update.
- **Only `required`.** `available` makes no sense for it and would offer the app twice.
- A package without an `.app` has nothing to compare: refuse the Update app for it, in words.
- A project's own `intune.preInstallScript` has to run after the check, in its own interpreter, and
  the two together must stay under Intune's 15360 characters. `postInstallScript` applies as well.
- Two apps mean two uploads and two sets of ids, content versions and fingerprints. The rule "persist
  each step as soon as it succeeded" (HANDOVER.md) holds for both, and a publish that fails between
  them must be repairable by publishing again.
- The publish preview and **Delete…** have to show and handle both apps. The code assumes one app per
  project in: `project.py`, `recipe_io.py`, `state.py`, `workflow.py`, `plan.py`, `update.py`,
  `intune/macos.py`, `importer.py`, `cli.py`, `web/api_macos.py`, `platform/macos.js`,
  `macos-recipe.js` and `index.html`.

Proposed, not decided (ask, or choose and say so): the recipe key, e.g. `intune: updateApp:` with
`appId`, `displayName` (default "<name> (Update)") and its own `assignments`; whether the Update app
is skipped when the main app was only published with changed details; a note when an `available` app
has `ignoreVersionDetection: true` ("probably won't update by itself", see 3).

Apps that update themselves (Chrome, Docker, VS Code): the script never puts an older version back,
but Macs that are ahead of the package show as failed. Better left without an Update app.

### Stage 2: groups that fill themselves (later)

Makes the reports clean: no failed Macs that never had the app.
- **Decided (user, 2026-12-23): a group holds only the Macs whose version is older than the published
  one,** not all Macs that have the app. Otherwise an app that a user deleted on purpose would come
  back, and the groups only grow. The check of stage 1 stays in place for the time between two syncs.
- **Where the versions come from:** a custom attribute (`prototypes/update-apps/recon.sh`), read
  through Graph (`read_recon.py`: all Macs, one with `--device`, or `--app`). Intune's own *Discovered
  apps* is refreshed every 7 days on Macs and has no bundle id in Graph. The output starts with the
  number of apps, so a list that was cut off (20 KB limit) can be told from a complete one.
- **Entra's dynamic groups can't do it:** no rule for installed apps. macpackager has to add and remove
  members. The results name the Mac only; `managedDevices` gives its `azureADDeviceId`, and a group
  member is the Entra device *object*, which has to be looked up by that id.
- **Permissions:** today's sign-in gets 403 on both sources. Needed: `DeviceManagementScripts.ReadWrite.All`
  (`Read.All` is enough if the attribute is created by hand), `DeviceManagementManagedDevices.Read.All`,
  `GroupMember.ReadWrite.All` and `Device.Read.All`; without a signed-in user Microsoft asks for
  `Device.ReadWrite.All` instead. `GroupMember.ReadWrite.All` is not limited to macpackager's groups.
- **Privacy:** without a `TRACKED` list `recon.sh` reports every non-Apple app, also from users' own
  folders. For real use, only the apps that are managed here.
- **Rules for a sync:** a Mac with an old, failed or cut-off result keeps its place; never empty a
  group because a request failed.
- **Open, for the user:** where it runs (a scheduled job on an always-on Mac, or the hosted version)
  and who creates the groups.

Sources: Microsoft Learn (What's new 2606 and 2611, *Add an unmanaged macOS PKG app*, *Use shell scripts
on macOS*, *Discovered apps*, *Rules for dynamic membership groups*, Graph *Add members*); the Tech
Community article on pre-install and post-install scripts; PMPC's FAQ on UpdateOnly apps for macOS and
idea PATCHMYPC-I-7152; Pckgr's documentation on macOS repositories.

## 7. Roadmap

| Phase | Scope |
|---|---|
| **1a (this PoC)** | Engine + CLI: inspect, init, build, publish (create + upload + assign), list apps. Offline tests. |
| 1b | Local web UI (FastAPI + Alpine.js, no build step): project list, wizard, live progress, group search. M0–M5 done (section 5). |
| 2 | Import from Intune, publish preview, guided update, upload history (all done); rollback to be decided. |
| 2a | Installer from a download link, update tracker (automatic checks while the page is open, updates approved by hand; the app's feed or the Homebrew cask catalogue), `.zip` installers: all done (section 6a). |
| 2b | Scope tags in recipes (optional), **Delete…** for an app in Intune: done (section 6b). |
| 2c | Update apps: evaluated and tested by hand (section 6c). Stage 1, an Update app per project, is next; stage 2, groups that fill themselves, later. |
| 3 | Notarisation, shellcheck, script template library, categories, batch "update all". |
| 4 | Windows: same recipe model, IntuneWinAppUtil-equivalent packaging, `win32LobApp` upload. |

## 8. Things to validate in the test tenant

Confirmed so far: create + upload + icon + Intune scripts + required assignment +
device install (Rectangle); metadata-only update to an existing app; vendor pkg passthrough (Chrome).


- [x] Unsigned distribution pkg installs via `macOSPkgApp`. Confirmed with Rectangle + added plist.
- [ ] Detection for a pkg **without** an `.app` (config-only). The PoC falls back to
      the pkg identifier as `bundleId`, so confirm what Intune reports.
- [ ] Which intents (`available`, `uninstall`) the tenant accepts for `macOSPkgApp`.
      `uninstall`: Intune does not offer it for PKG apps (portal and Microsoft's docs,
      2026-12-23), so recipes refuse it.
      Found: `available` is rejected for All devices ("Available Intent does not support the
      AllDevices VirtualGroup"); available apps go to users. `available` for a device
      *group* is accepted by `/assign` without an error and without effect (tried in
      session 4); the M5 group check warns about it.
- [ ] Re-wrapped vendor pkgs with complex `Distribution` logic, such as Office or
      Adobe. Those may need passthrough plus an Intune post-script instead.
- [ ] `minimumSupportedOperatingSystem` keys accepted on beta (`v13_0`, `v14_0`, `v15_0`, …).
- [x] Multi-block upload, ~270 MB (Chrome, vendor pkg passthrough, signature kept). Confirmed.
- [ ] Very large (>1 GB) uploads that run long enough to trigger SAS renewal.
