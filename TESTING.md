# Live test plan

Example app: **Rectangle** (free, open-source window manager).
- Small DMG (~10 MB) containing a single `.app`, so it uploads quickly.
- Has an icon and a clear bundle id (`com.knollsoft.Rectangle`).
- Lets us test the "add files" feature: we add a preference plist that turns off its built-in updater.

Optional second test: **Google Chrome enterprise PKG** (~250 MB). It checks vendor PKG
passthrough and a large upload split into many blocks.

## 0. Prerequisites
- App registration as described in README.md (Setup, step 2): redirect URI
  `http://localhost` for browser sign-in (or public client flows on for device code),
  delegated `DeviceManagementApps.ReadWrite.All` + `Group.Read.All` with admin consent.
- Your account has the Intune Administrator role (or another role that can manage apps).
- A test Entra group, e.g. **"Mac - macpackager test"**, containing a test Mac
  (or its user) that is enrolled in Intune. Use a dedicated group, because publishing
  replaces all assignments on the app.

## 1. Environment
```sh
cd ~/projects/intune-app-packaging
uv sync && source .venv/bin/activate   # or prefix commands with `uv run`
macpackager config intune --tenant <tenant>.onmicrosoft.com --client-id <application-id>
```
(Or set them in the web UI under Settings, or export `MACPKG_TENANT_ID` / `MACPKG_CLIENT_ID`.)
Browser sign-in needs the redirect URI `http://localhost` on the app registration; without
it, use `macpackager config intune --sign-in device_code`.

## 2. Sign-in check
```sh
macpackager apps
```
The browser opens the Microsoft sign-in page (or, with `sign_in: device_code`, a code is
printed to enter at microsoft.com/devicelogin). Expected result: an empty list, or your
existing macOS PKG apps. The token is cached, so later commands won't prompt again.
`macpackager config show` lists the tenant, client id and sign-in method in use.

## 3. Inspect the installer
Download the latest DMG from https://github.com/rxhanson/Rectangle/releases, then:
```sh
macpackager inspect ~/Downloads/Rectangle*.dmg
```
Expected: `kind: app`, bundle id `com.knollsoft.Rectangle`, and its version.

## 4. Create the project and add a file
```sh
macpackager config prefix com.contoso.pkg     # once
macpackager init ~/Downloads/Rectangle*.dmg projects/rectangle
plutil -create xml1 projects/rectangle/files/com.knollsoft.Rectangle.plist
plutil -insert SUEnableAutomaticChecks -bool NO projects/rectangle/files/com.knollsoft.Rectangle.plist
```
Edit `projects/rectangle/recipe.yaml`:
```yaml
files:
  - src: files/com.knollsoft.Rectangle.plist
    dest: /Library/Preferences/com.knollsoft.Rectangle.plist
    mode: "0644"

intune:
  displayName: Rectangle (macpackager test)
  publisher: Ryan Hanson
  description: Window manager - test package built with macpackager.
  minimumOS: "13.0"
  assignments:
    - intent: required
      group: "Mac - macpackager test"
```

## 5. Build and check the package locally
```sh
macpackager build projects/rectangle
pkgutil --payload-files projects/rectangle/dist/Rectangle-*.pkg | grep -E "Rectangle.app$|com.knollsoft"
```
Expected: both `./Applications/Rectangle.app` and `./Library/Preferences/com.knollsoft.Rectangle.plist`.

## 6. Publish
```sh
macpackager -v publish projects/rectangle
```
Expected: created app → saved appId to recipe.yaml → content version → encrypting →
uploaded blocks → committing → content committed → assignment set → `published: <appId>`.
The `appId` is written into the recipe automatically.

## 7. Check in Intune
In Intune admin center, go to Apps › macOS › *Rectangle (macpackager test)*:
- [ ] The type is "macOS app (PKG)" and the icon is shown
- [ ] The detection rules show `com.knollsoft.Rectangle` and the right version
- [ ] The minimum OS is 13.0
- [ ] The assignment is Required for the test group

## 8. Check on the test Mac
Trigger a sync: Company Portal › Preferences › Sync, or System Settings › Device Management.
```sh
ls -d /Applications/Rectangle.app
defaults read /Library/Preferences/com.knollsoft.Rectangle      # SUEnableAutomaticChecks = 0
pkgutil --pkgs | grep com.contoso.pkg
tail -f /Library/Logs/Microsoft/Intune/IntuneMDMDaemon*.log       # agent install log
```
Intune can take a few minutes to install it. The install status shows up later under the
app's *Device install status*.

## 9. Update path (re-publish to the same app)
With `appId` in the recipe, change the `description`, then:
```sh
macpackager publish projects/rectangle
```
Expected: "updating existing app …". No duplicate app appears in Intune, and the new
description is shown.

## 10. Optional: vendor PKG passthrough and a large upload
```sh
curl -L -o ~/Downloads/GoogleChrome.pkg \
  https://dl.google.com/dl/chrome/mac/universal/stable/gcem/GoogleChrome.pkg
macpackager init ~/Downloads/GoogleChrome.pkg projects/chrome
# set intune: displayName/publisher/assignments as in step 4, no files
macpackager build projects/chrome      # expect: passthrough yes, vendor signature kept
macpackager -v publish projects/chrome
```

## 11. Web UI
```sh
uv run macpackager ui
```
Session 2 checked all of these in the test tenant, except the three sign-in items marked
"session 3", which were added on 2026-12-20:
- [ ] The locked page appears in a private window (no token); the token link opens the app.
- [ ] Session 3: with nothing configured, the top bar shows "Intune not configured" and
      **Set up**; **Settings → Intune connection** (tenant, application ID, sign-in method)
      applies without a restart. A field whose `MACPKG_*` variable is set is read-only.
- [ ] Session 3: **Sign in** opens the Microsoft page in a new tab, asks for the account and
      shows the account in the top bar afterwards.
- [ ] Session 3: the sign-in banner: **Use a code instead** shows a device code in the page,
      **Use the browser instead** switches back, **Cancel** ends the sign-in. Changing the
      tenant in Settings signs out.
- [ ] Project list: status dots and `folder · version`; light and dark mode.
- [ ] **Build** shows log + stages; **Publish** (metadata only) and **Force upload** (new
      content version with encrypt/upload progress bars).
- [ ] **Edit** with no changes: Review & save stays disabled. Change the description →
      diff → Save → Publish → new description in Intune.
- [ ] Scripts tab: **New** pkg postinstall → appears as a new file in the diff.
- [ ] Assignments: group search (signed in) → Publish changes the assignments in Intune.
- [ ] Payload: drop a file on the payload area → upload progress → file added (since session 4
      it lands in the selected folder of the tree, see below).
- [ ] Source: switch to another installer version (Choose… or Upload…) → Publish → the
      app in Intune shows the new version.
- [ ] **+ New package**: Choose… a DMG and drop a .pkg → detected values + icon → Create →
      editor opens on Payload → Publish creates a new app, appId lands in the recipe.
- [ ] Settings: the identifier prefix placeholder shows the prefix of existing projects.
- [ ] Projects folder (added after session 3; the dialog and the switch were tried in headless
      Chrome in session 4, see below; a real OneDrive/SharePoint folder is still open): **Settings → Projects folder → Choose…** opens the folder
      picker above the dialog; Escape closes only the picker. Pick a synced folder → Save →
      the project list reloads from it without a restart and the wizard creates new
      projects there. With unsaved edits open, Save asks before discarding them. A folder
      that does not exist is refused. Started with `--projects-dir`, the field is read-only.
      In the synced folder, check that `.macpackager-state.json` reaches a second Mac
      (otherwise that Mac re-uploads on Publish) and that Build works on online-only files.

Added in session 4 (M5). **Checked on 2026-12-20 in headless Chrome** against a server with a
pretend sign-in and a pretend Graph (`tests/browser/`), with real mouse, drag and file-drop
events and screenshots; the group lookups were also run read-only against the tenant.
`[x]` = seen working there. Two real publishes were done (an update of Rectangle and a new
throwaway app, below). Not done: anything that needs a second Mac or a real synced folder.
- [x] **Payload tree** (Edit → 2 Payload): the installer's app *from the installer*, added
      files in their folders. **Inspect the installer** is offered while that is unknown.
- [x] Select a folder → **Upload files…** puts the file there. Drop a file from the Finder
      onto a folder row (outlined while over it). Drag an added file onto another folder →
      its destination changes. Dropping a folder is refused with a hint; **Folder from this
      Mac…** adds one.
- [x] Select an added file → destination, source and mode in the panel; **Remove from the
      package**; **New folder…**. Review & save shows the `files:` diff; after Build,
      `pkgutil --payload-files` lists the new paths.
- [x] Layout: tree and panel side by side, stacked in a narrow window; light and dark mode.
- [x] **Group check** (signed in): *n users*, *n devices*, *dynamic device group*, *no
      members*; **Available** for a device group → warning; an unknown name → error after
      leaving the field (nothing while typing); a typed name shows the id it resolved to;
      All users + excluded device group → warning that the exclusion has no effect.
- [x] **Publish** with a warning → the confirmation lists it, the log shows it in orange and
      the toast mentions it; with an unresolved group → refused, no job.
- [x] Against the tenant, read-only: `/groups/{id}` and `/groups/{id}/transitiveMembers`
      answer as the check expects (`@odata.type` on every member, 404 for an unknown id).
      The three local projects check clean.
- [x] Does Intune itself accept `available` for a device group at `/assign`? **Yes, silently**
      (2026-12-20, on a throwaway app): an assigned device group, a dynamic device group,
      and All users with an excluded device group were all accepted without an error. Only
      the All devices virtual group is rejected. So the group check's warning is the only
      place this shows, and it stays a warning (Intune offers no error to mirror).
- [x] **Missing installer:** status *Installer missing*, Build disabled, **Choose it again…**
      opens Update… (Edit, before 2026-12-22); Publish sends only metadata and assignments, with a warning; Force upload
      is refused. A path that isn't there is flagged in Review & save.
- [x] **Server stopped:** banner "No connection", gone again when it is back. Killed during a
      publish: *reconnecting…*, and after a restart the job is *lost* with an explanation.
      A new run (new token): banner "was restarted". Note: Ctrl+C during a job lets the job
      and its log finish before the server exits.
- [x] **Sign-in banner** (also the session 3 items): countdown, **Use a code instead**, **Use
      the browser instead**, **Cancel**. Session expired: the top bar switches and says so;
      a Publish then shows the banner with the job's name, continues after the sign-in, and
      the top bar shows the account again.
- [x] **Settings → Projects folder** (session 3): the folder picker opens above the dialog,
      Escape closes only the picker, switching reloads the list, a missing folder is refused.
- [x] An update against the real tenant from the web UI with the M5 changes (2026-12-20,
      headless Chrome, the real server and sign-in): Rectangle with **Force upload** → group
      check (*4 users*, *1 user*), build, upload, content version 6, metadata, 2 assignments;
      confirmed in Intune afterwards (`committedContentVersion`, assignments).
- [x] The same for a new package (2026-12-20): wizard with a dropped .dmg → assignment →
      Publish with the warning in the confirmation → app created, appId saved, content
      version 1, assignment set; confirmed in Intune. The throwaway app was deleted again.
- [ ] Projects in a real synced OneDrive/SharePoint folder, and `.macpackager-state.json` on a
      second Mac. Not possible on the development Mac: OneDrive is not installed there.

The user confirmed on 2026-12-20 that the session 3 setup and sign-in work in the tenant.
Which of the banner actions (switching method, Cancel) and the read-only environment
fields were tried was not recorded, so treat those as unit-tested only until checked.

Import from Intune has its own list in section 12, the publish preview and Update… in section 13.

## 12. Import from Intune (phase 2, session 5)

Checked on 2026-12-20. `[x]` = seen working; where it says *pretend Graph*, in headless
Chrome against `tests/browser/serve_fake.py`, not the tenant.
- [x] Tenant, read-only: `GET mobileApps/{id}` and `/assignments` answer as `importer.py`
      expects (scripts as base64 `scriptContent`, `largeIcon` only on the single GET,
      `minimumSupportedOperatingSystem` flags up to `v27_0`, group and All users targets with
      filter type `none`).
- [x] Tenant, read-only: `macpackager import` of Rectangle and of Google Chrome into a scratch
      folder. Scripts and icon are byte-identical to the ones the project was published from.
- [x] Pretend Graph: app list, filter, preview (icon, scripts, assignments with group names,
      warnings), name → folder and identifier, invalid identifier disables **Import**.
- [x] Pretend Graph: the imported project opens as *Installer missing* with the note about what
      was not taken over; Build is disabled; **Publish** lists that note in its confirmation,
      sends metadata and assignments only, and the note is gone afterwards.
- [x] Pretend Graph: **Edit → 1 Source → Upload…** a new pkg → Save → *Changed* → **Publish**
      uploads a new content version to the same app → *Published*, new version. (Since
      session 6 the guided way is **Update…**, section 13.)
- [x] Pretend Graph: an imported app is shown as **Open <project>** in the list; session expired
      while the list is open → sign-in prompt, list back after the sign-in; unsaved edits are
      asked about first; narrow window and light mode.
- [x] Tenant: **Publish** of an imported project without changes (2026-12-20, with the CLI:
      Rectangle imported into a scratch folder, `macpackager publish`). It sent metadata and the
      2 assignments. The app and its assignments were read before and after: of 33 properties
      (icon, both scripts, assignment ids included) only `lastModifiedDateTime` differs;
      content version 6 and version 2.0.5 unchanged.
- [x] Tenant, from the page (2026-12-21, in the user's Chrome, the real server on a scratch
      projects folder): the app list (three PKG apps), the preview of Rectangle (icon, scripts,
      both assignments with group names) and **Import**: *Imported rectangle. Nothing was
      changed in Intune.*, the project opens as *Installer missing*; back in the list the app
      reads **Open rectangle**. The publish preview of that project, unchanged: *No changes*,
      both assignments *stays*.
- [x] Tenant (2026-12-21, with the user's go-ahead, in the user's Chrome): a **Publish** of an
      imported project with a change, from the page. Rectangle imported into a scratch folder,
      **Edit → 4 Intune**, another description, **Review & save**, **Publish**: the preview
      shows the description before and after and both assignments as *stays*; the job says
      *metadata updated*, *set 2 assignment(s)*. Read back against a snapshot from before: of
      32 properties only `description` and `lastModifiedDateTime` differ; the assignments are
      identical, ids included. `projects/rectangle` still holds the old description, and its
      preview now shows exactly that as the one change (so the preview also notices a
      description that was changed from somewhere else).
- [ ] Tenant: an imported app with a new installer → new content version on the same app,
      installs on the test Mac.
- [ ] Tenant: an app with an assignment filter, to see the warning with real data.
- [ ] An app that was uploaded in the Intune portal (not by this tool): does its `fileName`
      match the vendor pkg, so that dropping the file into `source/` is enough?

## 13. Publish preview, Update… and upload history (phase 2, session 6)

Checked on 2026-12-20 in headless Chrome against the pretend Graph (`tests/browser/`), which
now keeps what a publish sends, so the next preview has something to compare with. Against
the tenant: the preview read-only, a probe on a throwaway app, and one real update of
Rectangle through **Update…** (all below).
- [x] **Publish** opens the preview instead of a confirm box. An imported, unchanged app:
      *The package in Intune stays*, *No changes* in the app details, the assignments as
      *stays*, and *changes* on the one whose assignment filter a publish drops.
- [x] After editing the description and the assignments: the description before and after,
      *new* and *removed* assignments (removed ones struck through), group names and what the
      groups hold. After publishing, the same preview shows no changes.
- [x] A new project: *A new app is created in Intune*, button **Create the app**.
- [x] Session expired: the preview says it was not compared, the top bar switches to *Not
      signed in*; **Sign in to compare** closes it, shows the sign-in banner, and the preview
      opens again by itself after the sign-in.
- [x] A package that was replaced from somewhere else is said in the preview (seen by
      restarting the pretend Graph, which then knows another content version).
- [x] **Update…** on a published project: drop a newer pkg → upload → inspect → *1.0 → 1.1,
      newer* → **Use this installer** → the preview says *1.0 → 1.1* → **Upload and
      publish** → *Published*, `source:` points at `source/<file>`.
- [x] **Update…** with an older installer chosen on this Mac: *older* and the warning; **Copy
      the installer into the project** is ticked because the project keeps its installer
      inside; **Delete the previous installer** is offered; **Back** and **Cancel** change
      nothing.
- [x] An imported project: **Update…** and **Choose the installer…** (Source card) open the
      same flow.
- [x] *Builds & uploads* lists each upload with its content version; the newest is marked
      *in Intune*.
- [x] Light and dark mode, and a narrow window, for the preview and the compare step.
- [x] Tenant, read-only (2026-12-20): `plan.publish_plan` for the three local projects with
      the cached sign-in and a Graph client that refuses everything but reads. Rectangle,
      Google Chrome and rectangle-test all compare clean: *metadata only*, no changes in the
      app details (icon and scripts included), every assignment unchanged, group names
      resolved, and the content version in Intune is the one on record. So the comparison
      holds against real answers of `mobileApps/{id}` and `/assignments`.
- [x] Tenant (2026-12-20, with the user's go-ahead): **Rectangle 2.0.5 → 2.0.6 through
      Update…**, in the page (real server and sign-in, headless Chrome). Choose
      `Rectangle2.0.6.dmg` on this Mac → *In Intune now 2.0.5 → This installer 2.0.6, newer*,
      copy into the project ticked → **Use this installer** → the preview: upload, *2.0.5 →
      2.0.6*, no changes in the app details, both assignments *stays* (*4 users*, *1 user*) →
      **Upload and publish** → content version 7. Read back and compared with a snapshot from
      before: of 33 properties only `committedContentVersion`, `fileName`, `includedApps`,
      `primaryBundleVersion`, `size` and `lastModifiedDateTime` differ; scripts, icon and
      assignments (ids included) are identical. The upload list shows *2.0.6 in Intune*.
- [x] Tenant (2026-12-20): what Graph does with "no script" and "no assignments", on a
      throwaway app with a 2 KB package, deleted again afterwards. `preInstallScript: null`
      in a PATCH removes the script (also both at once, together with other metadata);
      `scriptContent: ""` leaves an empty script; `scriptContent: null` is refused.
      `POST /assign` with an empty list removes the assignments (1 → 0; tried with an
      exclusion-only assignment, which offers the app to nobody). An app without a package
      refuses PATCH and `/assign`: "PublishingState is not 'Published'".
- [x] Pretend Graph, in the page (2026-12-20): an Intune script removed in the editor and all
      assignments removed → the preview shows the script row as removed, the three assignments
      as *removed* under a highlighted heading, and a warning; the publish log says *removed
      all 3 assignment(s)*; the next preview shows nothing left to change.
- [x] Tenant, read-only (2026-12-20): Intune keeps the content versions of an app. Rectangle
      lists 1 to 7 under `…/microsoft.graph.macOSPkgApp/contentVersions`, each with its file
      in state `commitFileSuccess`; Chrome lists its one. Bears on rollback (PLAN.md section 6).
- [x] Tenant, read-only (2026-12-21): the command line asks before it takes away. A copy of
      `projects/rectangle` without Intune scripts and assignments, `macpackager publish` with a
      Graph client that refuses everything but reads and no terminal: it lists both scripts
      and *all 2 assignments*, and stops (`--yes` would go on). The three real projects have
      nothing to remove and are not asked about.
- [x] Tenant (2026-12-21, with the user's go-ahead): a publish from this tool that removes a
      script and the last assignment, on a throwaway app (1.8 KB package, one Intune script,
      one exclusion-only assignment; created with `macpackager publish`, deleted afterwards).
      *The script, with the command line:* taken out of the recipe; `publish` without a
      terminal lists it and stops, the app unchanged; `publish --yes` removes it. Read back:
      `preInstallScript` is `null`, nothing else but the date differs, the assignment is as
      it was. *The assignment, in the page:* removed in **Edit → 5 Assignments**, saved;
      the preview shows it *removed* and struck through under the highlighted heading, with
      the warning; **Publish**; the log says *removed all 1 assignment(s) of the app: the
      recipe has none*. Read back: 0 assignments, nothing else but the date differs.
- [x] Tenant (2026-12-21): `publish --dry-run` as a command, for the throwaway project before
      its first publish (*create a NEW app*, the assignment as `+`), with the cached sign-in.
- [ ] The test Mac: Rectangle 2.0.6 arrives (required for the two groups).
- [x] Tenant, read-only, in the page (2026-12-21): a preview with something to show. The
      recipe of an imported Rectangle changed on disk (another description, no pre-install
      script, no assignments): the description before and after, *Intune pre-install script:
      not in the recipe: Publish removes it*, both assignments *removed* and struck through
      with their group names, and the warning that the app is no longer deployed to anyone.
      Closed without publishing.
- [ ] Tenant: the preview for an app with an assignment filter.

## 14. Still open in the tenant
- [ ] A vendor pkg **with** an added file (re-wrapped; vendor signature is dropped).
- [ ] A pkg without any `.app` (config-only): what Intune reports as installed.
- [ ] `available` to All users / a user group, published from macpackager. (An Available app made by hand
      in the portal shows up in Company Portal, installs and updates: section 18.)
- [ ] An upload over 1 GB (upload-link renewal).
- [ ] Signing with a real Developer ID Installer certificate.
- [ ] Before a rollback is built (it is to be decided, PLAN.md section 6): upload an older
      package to an app whose newer version is on the test Mac (`macpackager upload <project>
      dist/<old>.pkg`), and see what Intune and the Mac do. Also untried: setting
      `committedContentVersion` back to an earlier content version, and deleting one.

## 15. Installer from a download link (session 8)

Checked on 2026-12-21 by unit tests against a web server on this Mac (`tests/test_download.py`),
in headless Chrome against the pretend Graph with a local download site, and with one real
download (below). Nothing was published to the tenant.
- [x] **New package** with a link: a link that is no link and one that leads to a web page
      are refused with a message; the Rectangle 2.0.5 dmg is downloaded (progress in
      Activity), *Signed by Ryan Hanson (XSYZ3E4B7D)* and *Downloaded from* in the details,
      the project gets `source/Rectangle2.0.5.dmg` and `download: url:`.
- [x] The Source card shows the signer and the link with the date of the last download.
- [x] After a publish (pretend Graph): **Update…** offers the recipe's link. The same file
      again: *same version* and the warning that the link serves the same file. A link to
      2.0.6: *newer*, same signer, no warning; **Use this installer**, the preview says
      2.0.5 → 2.0.6.
- [x] Window widths 1440, 1250 and 760: nothing cut off or overlapping in the new rows.
- [x] Real download, `download.fetch` only: Rectangle 2.0.6 from its GitHub release
      (redirect to the asset host, 5.4 MB). Byte-identical to the dmg used in session 6, and
      its sha256 is the one the Homebrew cask catalogue lists for 2.0.6. `probe` afterwards:
      unchanged. Chrome's static link answers a HEAD with ETag, date and size (291 MB, not
      downloaded).
- [ ] The same in the user's own browser, and `macpackager update <project>` with a real
      "latest" link over a version change (Chrome's is the candidate).
- [ ] A real update from a link published to the tenant.

## 16. Update tracker and `.zip` installers (session 9)

Checked on 2026-12-21 by unit tests (`tests/test_tracker.py`, `tests/test_zip.py`, the view in
`tests/test_web_js.py`) against a web server on this Mac, in headless Chrome against the pretend
Graph, and against the real sources read-only (Rectangle's feed, formulae.brew.sh). Nothing was
published to the tenant, and no project in `projects/` was changed.
- [x] **Real feed, command line:** a scratch project made from the Rectangle 2.0.5 dmg
      (`init` found the feed and wrote `updates: sparkle:`): `check` says *2.0.6 available*,
      with the note that 2.0.6 needs macOS 14.0; `update` without an installer downloads
      2.0.6 from download.rectangleapp.com; `check` then says *up to date*, and `update`
      *nothing to do*.
- [x] **Real feed, page:** the wizard with the 2.0.5 dmg shows *Update feed* and the ticked
      **Watch for new versions**; the list flags `↑ 2.0.6 available`; after a publish (pretend
      Graph) the note says *In Intune: 2.0.5*; **Get 2.0.6…** downloads, compares (*newer*, same
      signer), **Use this installer**, the preview, **Upload and publish**; afterwards no note,
      no flag, *up to date (it offers 2.0.6)*.
- [x] **Stop watching** takes `updates:` out of the recipe; **Watch it** puts it back and asks
      at once. A project whose kept contents predate this session: **Look for the app's update
      feed** (an inspection), then **Watch it**.
- [x] **Real catalogue, page:** **Search the catalogue…** for Rectangle finds `rectangle` as
      the only match (*installs Rectangle.app, names com.knollsoft.rectangle, same name*);
      typing `chrome` lists `google-chrome` first; **Watch this** writes `updates: cask:
      rectangle` and asks at once. The first search fetched the catalogue (7,963 entries,
      20 MB, about 2 s) and kept 2.8 MB of it; later searches take a few hundredths of a second.
- [x] **Read-only against the real projects:** the search finds `rectangle` for
      `projects/rectangle` and `google-chrome` for `projects/chrome`. The catalogue lists
      Chrome 159.0.8154.113; the test tenant has 159.0.8154.108.
- [x] **Zip, real app:** Rectangle 2.0.6 zipped with `ditto`, then `inspect`, `init`, `build`:
      the app taken out of the built pkg passes `codesign --verify --deep --strict` (team
      XSYZ3E4B7D). In the page: dropped into the wizard (*Zip archive containing an app*),
      created, built.
- [x] Window widths 1440, 1250 and 760, dark and light: the note and the new row are not cut
      off and nothing overlaps. No errors in the browser's console in any run.
- [ ] The same in the user's own browser: the note, the row in the Source card, the search
      dialog, the options in the wizard and in **Update…**.
- [ ] `projects/rectangle` and `projects/chrome` watched for real (Rectangle: the feed;
      Chrome: the catalogue, with the enterprise pkg's link in the recipe), and one update
      found by a check published to the tenant (Chrome 159.0.8154.113 is the candidate).
- [ ] A feed whose installer is a zip, from a real vendor.

## 17. Scope tags and Delete (session 10)

Checked on 2026-12-22 by unit tests (`tests/test_scope_delete.py`) and in headless Chrome against
the pretend Graph, and with the user's go-ahead on a throwaway app in the tenant (2 KB package,
no assignments). Reading the list of tags answers 403 there (permission not granted).
- [x] Page: an app with a tag imported, a second tag added, saved, previewed, published.
- [x] Page: **Delete…**, Cancel, **Delete…** again: the app is gone, the project is unlinked.
- [x] Tenant: created with tag `0`, changed to `1` and `2` by a metadata publish, each read back
      through Graph. `987654` was accepted too: Intune does not check that the id exists.
- [ ] `DeviceManagementRBAC.Read.All` granted, signed in again: the names appear in the editor.
- [x] Tenant: that app deleted with **Delete…** in the page (real server and sign-in); the other
      three apps unchanged, the project *Not published*, the preview says *create*.

## 18. Update apps (session 12: tried by hand, nothing built yet)

Done by the user on 2026-12-23 in the portal of another tenant, on one enrolled Mac with agent 2611.024;
the log was read afterwards. Packages: Rectangle 2.0.5, 2.0.6 and 2.0.7, built with macpackager, with one
added file that switches off Rectangle's own updater. What it means: PLAN.md section 6c.
- [x] Available, installed from Company Portal (2.0.6), then 2.0.7 uploaded to the same app: updated within
      5 minutes, with Rectangle open. `pkgutil --pkg-info` shows 2.0.7, so it came from the package.
- [x] Available, but 2.0.5 installed by hand from the vendor's dmg: **not** updated to 2.0.6.
- [x] Custom attribute (`prototypes/update-apps/recon.sh`), read with `read_recon.py`: the 18 apps and their
      versions are right. Rectangle deleted and Spotify installed: both in the next result. *Check
      status* in Company Portal triggers a run.
- [x] Update app (`required`, 2.0.7, `update_only.sh` as Intune pre-install script; the Available app
      unassigned first):
      A. 2.0.5 installed by hand → 2.0.7.
      B. Rectangle deleted → stays away. Log: 4 tries per check-in, no download, "Pre-install script
         failed" (-2016214710).
      C. 2.0.5 installed by hand again → 2.0.7, at the first check-in after 8 failed tries.
- [ ] A big app and one that is always open (Slack, Zoom, Teams).
- [ ] A Mac on which the check has said no for days, then gets an old version of the app.
- [ ] Main app and Update app assigned to the same Mac at the same time.
- [ ] Whether the user sees a notification (not noted in the tests).
- [ ] Which version is running after an update of an open app (`ps -o lstart= -p "$(pgrep -x <app>)"`).

## If something fails
Re-run the step with `-v` (CLI) or copy the Activity panel (web UI) and send the full output. The Graph error code and message
are included in it.
