# Live test plan

Example app: **Rectangle** (free, open-source window manager).
- Small DMG (~10 MB) containing a single `.app`, so it uploads quickly.
- Has an icon and a clear bundle id (`com.knollsoft.Rectangle`).
- Lets us test the "add files" feature: we add a preference plist that turns off its built-in updater.

Optional second test: **Google Chrome enterprise PKG** (~250 MB). It checks vendor PKG
passthrough and a large upload split into many blocks.

## 0. Prerequisites
- App registration as described in README.md: public client flows on, delegated
  `DeviceManagementApps.ReadWrite.All` + `Group.Read.All` with admin consent.
- Your account has the Intune Administrator role (or another role that can manage apps).
- A test Entra group, e.g. **"Mac - macpackager test"**, containing a test Mac
  (or its user) that is enrolled in Intune. Use a dedicated group, because publishing
  replaces all assignments on the app.

## 1. Environment
```sh
cd ~/projects/intune-app-packaging
uv sync && source .venv/bin/activate   # or prefix commands with `uv run`
export MACPKG_TENANT_ID=<tenant>.onmicrosoft.com
export MACPKG_CLIENT_ID=<application-id>
```

## 2. Sign-in check
```sh
macpackager apps
```
Follow the device-code prompt. Expected result: an empty list, or your existing macOS PKG apps.
The token is cached, so later commands won't prompt again.

## 3. Inspect the installer
Download the latest DMG from https://github.com/rxhanson/Rectangle/releases, then:
```sh
macpackager inspect ~/Downloads/Rectangle*.dmg
```
Expected: `kind: app`, bundle id `com.knollsoft.Rectangle`, and its version.

## 4. Create the project and add a file
```sh
macpackager init ~/Downloads/Rectangle*.dmg projects/rectangle --prefix com.contoso.pkg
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
Expected: created app → content version → encrypting → uploaded blocks → committing →
content committed → assignment set → `published: <appId>`.
Copy the printed `appId` into the recipe under `intune:`.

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
macpackager init ~/Downloads/GoogleChrome.pkg projects/chrome --prefix com.contoso.pkg
# set intune: displayName/publisher/assignments as in step 4, no files
macpackager build projects/chrome      # expect: passthrough yes, vendor signature kept
macpackager -v publish projects/chrome
```

## If something fails
Re-run the step with `-v` and send the full output. The Graph error code and message
are included in it.
