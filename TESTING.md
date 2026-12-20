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
- [ ] Payload: drop a file on the payload area → upload progress → row added.
- [ ] Source: switch to another installer version (Choose… or Upload…) → Publish → the
      app in Intune shows the new version.
- [ ] **+ New package**: Choose… a DMG and drop a .pkg → detected values + icon → Create →
      editor opens on Payload → Publish creates a new app, appId lands in the recipe.
- [ ] Settings: the identifier prefix placeholder shows the prefix of existing projects.
- [ ] Projects folder (added after session 3, not yet tried in a browser or with a real
      OneDrive/SharePoint folder): **Settings → Projects folder → Choose…** opens the folder
      picker above the dialog; Escape closes only the picker. Pick a synced folder → Save →
      the project list reloads from it without a restart and the wizard creates new
      projects there. With unsaved edits open, Save asks before discarding them. A folder
      that does not exist is refused. Started with `--projects-dir`, the field is read-only.
      In the synced folder, check that `.macpackager-state.json` reaches a second Mac
      (otherwise that Mac re-uploads on Publish) and that Build works on online-only files.

The user confirmed on 2026-12-20 that the session 3 setup and sign-in work in the tenant.
Which of the banner actions (switching method, Cancel) and the read-only environment
fields were tried was not recorded, so treat those as unit-tested only until checked.

## 12. Still open in the tenant
- [ ] A vendor pkg **with** an added file (re-wrapped; vendor signature is dropped).
- [ ] A pkg without any `.app` (config-only): what Intune reports as installed.
- [ ] `uninstall` intent, and `available` to All users / a user group.
- [ ] An upload over 1 GB (upload-link renewal).
- [ ] Signing with a real Developer ID Installer certificate.

## If something fails
Re-run the step with `-v` (CLI) or copy the Activity panel (web UI) and send the full output. The Graph error code and message
are included in it.
