# macpackager (PoC)

Build macOS packages Composer-style from a `.dmg`/`.pkg`/`.app` plus your own files and
scripts, and publish them to Intune as **macOS app (PKG)** in one command.
See [PLAN.md](PLAN.md) for the design and roadmap.

## Setup

Four steps, once per Mac and tenant: install, register an app in Entra ID, connect
macpackager to it, sign in.

### 1. Install

Requires macOS with the Xcode Command Line Tools (`xcode-select --install`, for
`pkgbuild`/`productbuild`) and [uv](https://docs.astral.sh/uv/). The Python version is
pinned in `.python-version` (3.14); uv uses an installed one or downloads it.

```sh
uv sync                                         # creates .venv from uv.lock (incl. dev tools)
uv run python -m unittest discover -s tests -v  # offline tests (builds real pkgs)
uv run macpackager --help                       # or: source .venv/bin/activate
```

Without uv: `python3 -m venv .venv && .venv/bin/pip install -e .` (Python 3.12+).

The examples below use `macpackager` directly; prefix them with `uv run` or activate the
environment first.

### 2. Register the app in Entra ID (once per tenant)

In the [Microsoft Entra admin center](https://entra.microsoft.com):

1. **App registrations → New registration:** name `macpackager`, *Accounts in this
   organizational directory only* (single tenant). Leave the redirect URI empty here.
2. **Authentication → Add a platform → Mobile and desktop applications:** under *Custom
   redirect URIs* enter `http://localhost` and save. This is what browser sign-in (the
   default) uses; the port doesn't matter.
3. **API permissions → Add a permission → Microsoft Graph → Delegated permissions:**
   `DeviceManagementApps.ReadWrite.All` and `Group.Read.All`, then *Grant admin consent*.
4. From the **Overview** page, note the *Application (client) ID* and the *Directory
   (tenant) ID* (or use your tenant domain, e.g. `contoso.onmicrosoft.com`).

The account you sign in with needs a role that can manage Intune apps, e.g. Intune
Administrator.

Optional:

- **Scope tags by name:** add the delegated permission `DeviceManagementRBAC.Read.All` and grant
  admin consent, then sign out and in again in macpackager. It is only used to read the names of
  the tenant's scope tags. Without it, a recipe can still name a scope tag by its id.
- **Device code sign-in** (instead of, or in addition to, the browser): Authentication →
  *Allow public client flows* = **Yes**.
- **Unattended use** (app-only, no user): add the same permissions as **Application**
  permissions, grant consent and create a client secret (see `MACPKG_CLIENT_SECRET` below).

### 3. Connect macpackager to the tenant

Either in the web UI: start `macpackager ui`, click **Set up** (or **Settings**) and fill
in *Intune connection* (tenant, application ID, sign-in method). It applies at once.

Or on the command line:

```sh
macpackager config intune --tenant contoso.onmicrosoft.com --client-id <application-id>
macpackager config show                            # what is set, and where it comes from
```

Both write the `intune:` section of `~/.config/macpackager/config.yaml` (another file:
`MACPKG_CONFIG=/path/to/config.yaml`):

```yaml
intune:
  tenant_id: contoso.onmicrosoft.com   # tenant id or domain
  client_id: <application-id>
  sign_in: browser                     # browser | device_code
```

Neither value is a secret. Environment variables override the file, e.g. for a second
tenant or for automation:

| Variable | Meaning |
|---|---|
| `MACPKG_TENANT_ID` | Tenant id or domain |
| `MACPKG_CLIENT_ID` | Application (client) ID |
| `MACPKG_SIGN_IN` | `browser` or `device_code` |
| `MACPKG_CLIENT_SECRET` | If set: app-only auth with this secret, no user sign-in. Environment only, never written to the config file |

The web UI shows a field as read-only when its variable is set.

### 4. Sign in

In the web UI click **Sign in**; on the command line, the first command that talks to
Intune signs you in:

```sh
macpackager apps          # lists the macOS PKG apps in the tenant (empty at first)
```

The token is cached in `~/.config/macpackager/msal_cache.json` and shared by the CLI and
the web UI, so you are only asked again when it expires.

- **browser** (default): opens the Microsoft sign-in page, asks which account to use and
  receives the result on a local port. It waits up to 5 minutes.
- **device_code:** shows a code to enter at `https://microsoft.com/devicelogin`. Works
  without a local browser (e.g. over SSH), but Microsoft recommends blocking this flow
  with Conditional Access, so many tenants do. Choose it with
  `macpackager config intune --sign-in device_code` or in Settings; in the web UI the
  sign-in banner also offers **Use a code instead** for a single sign-in.

If something goes wrong:

| Symptom | Fix |
|---|---|
| The Microsoft page shows `AADSTS50011` (redirect URI mismatch) | Add `http://localhost` under *Mobile and desktop applications* (step 2), or use device code |
| Device code fails with `AADSTS7000218`, or says the flow is not allowed | Turn on *Allow public client flows*, or use the browser |
| Device code sign-in is blocked by a Conditional Access policy (e.g. `AADSTS53003`) | Use the browser |
| "Intune not configured" / "tenant and client id not set" | Step 3 |
| The sign-in page asks for admin approval | *Grant admin consent* for the two permissions (step 2) |
| Signed in, but Intune calls fail with 403 | The account has no role that can manage Intune apps |

Upgrading from a version that only used `MACPKG_TENANT_ID` / `MACPKG_CLIENT_ID`: the
variables still work. To use browser sign-in, add the redirect URI from step 2; to keep
device code, set `sign_in: device_code` as above.

### Optional: defaults for new packages

```sh
macpackager config prefix com.contoso.pkg     # new projects get com.contoso.pkg.<app> as identifier
```

Signing with a Developer ID Installer certificate: see [Signing](#signing).

### Optional: where the projects are kept

The web UI keeps every app as a folder in one *projects folder*. Without a setting that is
`projects` in the folder `macpackager ui` is started from. To keep the projects somewhere
else, for example in a synced OneDrive or SharePoint library so that they are backed up:

```sh
macpackager config projects-dir "~/OneDrive - Contoso/Packaging"   # "" = back to ./projects
```

or **Settings → Projects folder** in the web UI (applies at once; not while a build or
publish is running). It is stored as `projects_dir:` in the config file. The folder has to
exist. Existing projects are not moved: move their folders there yourself (Finder or `mv`).

For a single run, `macpackager ui --projects-dir <folder>` or `MACPKG_PROJECTS_DIR` win
over the setting; Settings then shows the folder read-only.

Things to know about a synced folder:

- The whole project folder syncs, including the installer in `source/` and the built
  packages in `dist/`, which can be large.
- A recipe whose `source:` is an absolute path (the installer stayed in `~/Downloads`)
  only works on the Mac that has that file. Tick *Copy the installer into the project* in
  the new-package wizard, or upload the installer, so that it travels with the project.
- `.macpackager-state.json` records what was last uploaded. If it is missing on another
  Mac, that Mac shows the project as changed and the next Publish uploads the package again.
- The tenant, app registration and signing identity are per Mac (`config.yaml`), not part
  of the projects folder.
- Two people editing the same project at the same time is not handled beyond the sync
  client's own conflict copies.

## Usage

```sh
macpackager inspect ~/Downloads/Firefox\ 134.0.dmg      # bundle id, version, type
macpackager init ~/Downloads/Firefox\ 134.0.dmg projects/firefox
# edit projects/firefox/recipe.yaml: add files, scripts, Intune metadata, assignments
macpackager build projects/firefox                      # -> projects/firefox/dist/Firefox-134.0.pkg
macpackager publish projects/firefox --dry-run          # what a publish would change in Intune; changes nothing
macpackager publish projects/firefox                    # build + upload + assign
macpackager update projects/firefox ~/Downloads/Firefox\ 135.0.dmg   # a new installer version for the project
macpackager init https://example.com/downloads/App.dmg projects/app   # the installer from a download link
macpackager update projects/app                         # fetch the next version (update source, else the recipe's link)
macpackager check                                       # look for new versions of every project's app; changes nothing
macpackager apps                                        # list macOS PKG apps in the tenant
macpackager import "Google Chrome" projects/chrome      # make a project from an app that is in Intune
macpackager groups "Mac"                                # find group ids/names for assignments
```

After the first `publish`, the new `appId` is written into the recipe automatically
(comments and formatting are kept). The next `publish` then updates the same app instead
of creating a duplicate:

- **The package inputs changed** (new installer, added files, pkg scripts, identifier or
  signing): it rebuilds, uploads a new content version, then updates metadata,
  detection info and assignments.
- **Only Intune settings changed** (description, Intune scripts, icon, min OS,
  assignments…): it updates those without rebuilding or uploading. Use `--force-upload`
  to upload anyway.

What was last uploaded is stored in `<project>/.macpackager-state.json`, together with a
list of every package uploaded from the project (version, content version, file name and
checksum). The package files themselves stay in `<project>/dist/`.

Before anything is built, created or uploaded, `publish` looks the assignment groups up in
Entra ID:

- A group name that matches no group or several, or a group id that doesn't exist, stops the
  publish. Nothing has been changed in Intune at that point.
- `available` for a group that holds only devices is reported as a warning (Intune offers
  available apps to users, so nobody would see the app). So is excluding a device group
  from an assignment to users, or the other way round: Intune doesn't relate users to their
  devices, so that exclusion has no effect.

Whether a group holds users or devices is read from the membership rule of a dynamic group,
and from the members (up to 999, nested groups included) of an assigned group. That is a
snapshot, which is why it only warns.

If the installer file is no longer where the recipe says (cleaned out of Downloads, say),
`build` stops with a clear message. `publish` still works for an app whose package is
already in Intune: it updates metadata and assignments and says that the package was left
as it is.

See [examples/firefox/recipe.yaml](examples/firefox/recipe.yaml) for a full recipe.

### See what a publish will change

```sh
macpackager publish projects/firefox --dry-run [--force-upload]
```

It reads the app and its assignments from Intune and prints what `publish` would do,
without changing anything:

- whether it creates a new app, uploads a new package (and why: changed inputs, nothing
  uploaded from the project yet, `--force-upload`) or only updates metadata and assignments;
- the app details that differ from what Intune has (name, description, minimum macOS,
  scripts, icon…), with the value before and after;
- the assignments: `+` new, `-` removed, `=` unchanged, `~` kept but its assignment filter is
  dropped (recipes don't hold filters).

The recipe is the whole truth for what it holds, and that includes what it no longer holds:

- **A recipe without assignments removes the app's assignments in Intune**, so the app is
  not deployed to anyone. The preview lists them as removed and warns; the publish log says
  how many were removed.
- **An Intune script that was removed from the recipe is removed from the app.**

`publish` (and `upload`) ask before they do either of these: they read the app first, list
what would go, and wait for `y`. Run from a script, without a terminal to ask on, they stop
instead; `--yes` says that the removals are meant. Assignments that are replaced by others
are not asked about.

Not everything is taken away like that: an icon the recipe doesn't name is left as it is in
Intune (or replaced by the app's own icon when a new package is uploaded), and categories
and the featured flag are never touched. Scope tags are only changed when the recipe names some.

It also warns when the package in Intune is not the one the project uploaded last (somebody
uploaded from another Mac, or in the portal).

### Scope tags

Optional. They decide which admins see the app in Intune:

```yaml
intune:
  scopeTags: ["Berlin", "3"]      # names or ids
```

- The list replaces the app's scope tags. **Without `scopeTags`, publish leaves them alone:** a
  new app gets Intune's default, an existing app keeps what it has. To go back to only the
  default tag, name it: `["0"]`.
- Names need an optional permission (see [Setup](#setup)); ids always work. With
  the permission, an unknown tag stops the publish before anything is changed. Without it, an id
  can't be checked and publish warns: Intune accepts an id that doesn't exist without an error.

### Delete an app from Intune

**Delete…** in the web UI (on every project that has an app in Intune; sign in first) deletes
the app with its packages and assignments, after a confirmation. It can't be undone, and it does
not uninstall the app from Macs that have it. The project is kept: only its `appId` and the
record of what was uploaded are removed, so the next Publish creates a new app.

### Update an app with a new installer version

```sh
macpackager update projects/firefox ~/Downloads/Firefox\ 135.0.dmg [--copy] [--remove-old]
macpackager publish projects/firefox
```

`update` opens the new installer, compares it with the package that is in Intune and makes
it the project's installer. Files, scripts, Intune details and assignments stay as they
are; only `source:` in the recipe changes (and `version:`, if the recipe sets one). The
next `publish` builds it and uploads it as a new content version of the same app.

- It warns when the installer has the same or an older version than the one in Intune, when
  it is a different app (another bundle id), or when no app was found in it.
- `--copy` puts the installer into the project's `source/` folder instead of referencing it
  where it is. `--remove-old` deletes the previous installer if it is inside the project.
- Doing the same by hand still works: change `source:` and `publish`.
- On the Macs, the new version installs by itself: for `required` apps, and since Intune's June 2026
  release also for `available` apps that were installed from Company Portal (Intune agent 2606.013 or
  later). Keep `ignoreVersionDetection: false` for that. A copy that a user installed without Company
  Portal is not updated by an `available` app.

### An installer from a download link

```sh
macpackager init https://example.com/downloads/App.dmg projects/app     # download, then scaffold
macpackager update projects/app https://example.com/downloads/App-2.dmg # a new version from a link
macpackager update projects/app [--force]                               # ... or from the recipe's own link
```

Instead of a file, `init` and `update` take an https link to a `.dmg`, `.pkg` or `.zip` (in the web
UI: the link field under **Choose** and **Upload**, in the wizard and in **Update…**). The
file is downloaded into the project's `source/` folder and the link is written to the recipe:

```yaml
source: source/App.dmg
download:
  url: https://example.com/downloads/App.dmg
```

- `update` without an installer uses that link. This is for a link that always leads to the
  latest version: if the server says the file is still the one of the last download (by its
  ETag or date), nothing is downloaded; if the server can't say, the file is downloaded and
  its checksum settles it. `--force` takes it anyway.
- Nothing is published by a download. As with every update, the new installer is compared
  with what is in Intune first, and `publish` (or the preview in the web UI) is your approval.
- Only https is accepted, also for every redirect on the way. A link that leads to a web
  page is refused with a message that says so.
- A `.zip` is an installer like the others (as a file, an upload or a link) when it holds one
  `.app`, `.pkg` or `.dmg`, at its top level or inside the one folder it wraps everything in.
  It is unpacked with `ditto`, so the app keeps its symlinks, permissions and code signature.
  An archive with a password, or one whose entries point outside the archive, is refused.
- **Signed by** shows who signed the installer (the developer's name and team id). When a
  new installer is signed by someone else than the one before it, or not at all, the
  comparison warns: the team id is what stays the same from one version of a vendor's
  installer to the next. It is a warning, not a refusal; packages uploaded before this was
  recorded have nothing to compare with yet.

### Watch for new versions

```sh
macpackager check                       # every project in the projects folder
macpackager check projects/rectangle    # one project
macpackager update projects/rectangle   # take the version that was found: download, compare; then `publish`
```

A project can name where new versions of its app are looked for. A check only reads: it never
changes the recipe and never publishes. What it finds is a link, and a link goes through
**Update…** (or `macpackager update`), the comparison with Intune and the publish preview like
any other installer, so every update is still approved by you.

```yaml
updates:
  sparkle: https://rectangleapp.com/downloads/updates.xml    # the app's own update feed
# or
updates:
  cask: google-chrome                                        # its entry in the Homebrew cask catalogue
```

- **The app's own update feed** (`sparkle:`). Apps that update themselves with Sparkle name
  the address of their feed inside the app. The tool reads it when an installer is inspected
  (wizard, `init`, **Update…**) and offers to watch it; nobody has to type it. It is the
  vendor's own list of versions, with the link to each installer. For a project made before
  this existed: **Look for the app's update feed** in the Source card, then **Watch it**.
- **The Homebrew cask catalogue** (`cask:`), for apps without a feed (Chrome, most installer
  packages). **Search the catalogue…** in the Source card looks for the entry that installs
  this app (by its file name, bundle id and name; type to narrow the list) and you pick it.
  The catalogue is a community-kept list (github.com/Homebrew/homebrew-cask), not run by the
  vendors. It hosts no installers: it names a version and the vendor's download link. If the
  recipe names a download link of its own (`download: url:`, say the vendor's enterprise
  package), that one is fetched and the catalogue only tells the version. Where the catalogue
  lists a checksum, the download is compared with it; who signed the installer is compared
  as always. The catalogue is fetched at most once a day (20 MB) and a slimmed copy is kept
  in `~/.config/macpackager/cache/`.
- **In the web UI** the sources are asked while the page is open (when it loads and when the
  window gets the focus again, each source at most every four hours; **Check now** asks at
  once). The project list flags a project with `↑ 2.0.7 available`, the project shows a note
  with what was found and one button, **Get 2.0.7…**, which downloads the installer and
  opens the comparison of **Update…**. Nothing runs while the page is closed.
- The version found is compared with the one **in Intune** (before the first publish: with
  the project's installer). A note says when the new version needs a newer macOS than the
  recipe's minimum, when the catalogue's link is the Apple silicon installer and another
  one is listed for Intel Macs, or when the catalogue marks the entry as deprecated.
- A link found by a check belongs to one version. It is recorded with the download, but it
  does not become the recipe's `download: url:`.
- Requests to feeds and to the catalogue carry nothing about you or your tenant: https only,
  a generic User-Agent, no cookies.

### Import an app that is already in Intune

For apps that were uploaded before this tool existed, in the portal or by a migration:

```sh
macpackager apps                                        # ids and names
macpackager import <app id or exact name> projects/chrome [--name N] [--identifier I] [--prefix P]
```

The project gets the app's metadata, both Intune scripts, the icon and the assignments, and
its recipe carries the `appId`, so `publish` updates that app. Importing changes nothing
in Intune, and publishing the project unchanged sends Intune the values it already has.

- **The installer does not come along.** Intune hands the package out to devices only. The
  recipe's `source:` names a file in the project's `source/` folder that isn't there yet.
  Until it is, `publish` updates metadata, scripts and assignments. Give it one with
  `macpackager update` (or put the file there, or point `source:` at it) and `publish`
  uploads it as a new version of the same app.
- **What a recipe can't hold is listed as a warning**, at the import and again at the first
  publish: assignment filters, the intents `availableWithoutEnrollment` and `uninstall`, targets other than
  groups, All users and All devices, and icons that are neither PNG nor JPEG. This matters
  because publishing replaces all assignments of the app with the recipe's list, also when
  that list is empty: an app whose assignments could not be taken over would lose them all.
  Look at the preview before the first publish of an imported app.
- Scope tags are imported (unless the app only has the default one). Categories and the featured
  flag are neither imported nor touched by a publish.
- Only apps of the type *macOS app (PKG)* can be imported. A DMG or line-of-business app
  can't be updated as one; it needs a new app.

## Web UI

```sh
uv run macpackager ui          # http://127.0.0.1:8765, opens the browser
uv run macpackager ui --port 8800 --projects-dir ~/macpackager-projects --no-browser
```

Projects are ordinary folders that the CLI commands take as an argument, so both can be
used side by side. Which folder the UI lists: `--projects-dir`, else `$MACPKG_PROJECTS_DIR`,
else the *Projects folder* setting, else `./projects` (see
[where the projects are kept](#optional-where-the-projects-are-kept)).

- **Settings** (gear) holds the projects folder, the Intune connection (tenant, application
  ID, sign-in method), the signing defaults and the package identifier prefix. Changes apply at once,
  no restart needed. Fields set by an environment variable are shown read-only. Changing
  the tenant or the application ID signs you out.
- **Sign in** (top right) uses the same app registration and token cache as the CLI. It
  opens the Microsoft sign-in page in a new tab; the banner offers **Use a code instead**
  (device code, shown in the page) and **Cancel**. While no tenant is configured, a
  **Set up** button opens Settings instead.
- **Project list:** each project shows its folder, the published version and a status:
  green = in Intune and unchanged, orange = changed (the next Publish uploads a new
  package) or installer missing (Publish still updates metadata and assignments), grey = not
  published yet, red = a problem (e.g. invalid recipe, or a missing installer for an app
  that was never uploaded).
- **Search** above the project list finds projects by name, folder, publisher or package identifier; with
  several words, all of them have to match.
- **All apps** (above the project list) shows every project as a card in the main area, with icon,
  publisher, version, status and any newer version found. It has a search field of its own. A click
  opens the project; **All apps** again goes back to the one that was open. The page remembers the
  view when it is reloaded.
- **Project view:** source, payload, scripts, Intune settings, assignments and builds, plus
  the live state of the app in Intune when signed in. **Build** and **Publish** run as jobs;
  the Activity panel shows the log, the build/publish stages and a progress bar for each slow
  step (copying, compressing, assembling, encrypting, uploading). **Cancel** there stops a build
  at any time, and a publish until it starts to change Intune. The package of an earlier build
  stays in `dist/` until a new one is complete. The
  *Builds & uploads* card lists every package uploaded from the project.
- **Publish** first opens a preview and changes nothing until you confirm it there: what
  happens to the package (new app, new version with the version change, or untouched), which
  app details differ from Intune, and the assignments marked *new*, *removed*, *stays* or
  *changes*. Problems that would stop the publish are listed and disable the button. Signed
  out, the preview can't compare: **Sign in to compare** signs in and opens it again. See
  [See what a publish will change](#see-what-a-publish-will-change).
- **Update…** is the path for a new version, and for the first installer of a project whose
  recipe was written by hand (with a `download: url:`, **Download it…** in the Source card fetches it):
  drop or choose the new installer, see its version against the one in Intune and anything
  worth checking (older, same version, a different app), choose whether to copy it into the
  project and whether to delete the previous installer, then **Use this installer**. For
  an app that is in Intune, the Publish preview opens next. Nothing changes in Intune before you publish there.
- **Delete…** deletes the project's app from Intune after a confirmation and keeps the project. See
  [Delete an app from Intune](#delete-an-app-from-intune).
- **A download link** works in place of a file in the wizard and in **Update…**: paste the
  https link to the `.dmg` or `.pkg` and press **Download**. The link is kept in the recipe and
  offered again at the next **Update…**. See
  [An installer from a download link](#an-installer-from-a-download-link).
- **Edit:** six tabs (Source, Payload, Scripts, Intune, Assignments, Signing). Scripts are
  edited in place. **Review & save** shows a diff of `recipe.yaml` and the scripts before
  anything is written; comments in the recipe are kept.
- **Payload** is a tree of the target Mac's filesystem: what the installer itself installs
  (marked *from the installer*) and the files you add, each in its folder. Select a folder
  and upload files, reference a file or a whole folder on this Mac, or make a new folder;
  drop files from the Finder onto a folder; drag an added file to another folder. The panel
  next to the tree edits the selected file's destination, source and mode. What the
  installer installs is known after the wizard, a Build or **Inspect the installer**; for a
  vendor pkg that is the bundles it declares, not every single file.
- **Assignments:** an empty list removes all assignments of the app at the next Publish; a
  removed Intune script (Scripts tab) is removed from the app. Groups are searched by name. When signed in, each row shows what the
  group holds (*12 users*, *dynamic device group*) and any problem from the check that
  Publish runs (see [Usage](#usage)). The Publish preview runs that check too: a group that
  can't be resolved stops it, a warning is shown with the assignment.
- **Scope tags** (Edit, then Intune) are optional: pick a name, or type an id. See
  [Scope tags](#scope-tags).
- **+ New package:** choose or drop an installer, check the detected name, identifier,
  version and icon, create the project, then continue in the editor.
- **Import from Intune…** lists the macOS PKG apps in the tenant (sign in first). An app that
  is a project already links to it. **Import…** shows what the project would hold and what
  doesn't fit into a recipe, asks for the name, folder and package identifier, and creates
  the project. It starts as *Installer missing*: see
  [Import an app that is already in Intune](#import-an-app-that-is-already-in-intune). To
  ship a new version, use **Update…** (or **Choose the installer…** in the Source card).

It only listens on localhost. The printed link contains a one-time token for this run;
other browser tabs or websites can't use the API without it. After updating macpackager,
restart `macpackager ui`; the page shows a banner if the running server is older than it.
Ctrl+C while a job is running lets that job finish before the server exits; cancel the job first to stop it.

When something goes wrong, the page says what:

- **The server stopped or the Mac slept:** a banner appears and the page keeps trying; the
  live log of a running job continues where it stopped once the server answers again.
- **The server was restarted:** the page belongs to the earlier run and says so; open the new
  link from the terminal. A job that was running then is shown as *lost*, because its
  outcome is unknown: check the project and the app in Intune before running it again.
- **The Microsoft session expired:** the top bar switches to *Not signed in*. If that happens
  in the middle of a Publish, the sign-in banner names the waiting job and shows how much
  time is left to sign in; the job continues afterwards.
- **Graph throttles or the network drops:** requests are repeated and the waiting is shown in
  the Activity panel. An interrupted block of an upload is sent again instead of failing the
  whole upload.

## Signing

Packages can be signed with your organisation's **Developer ID Installer** certificate
(Apple Developer Program). The certificate and its private key must be in the keychain.

```sh
macpackager config show                       # current settings + identities found in the keychain
macpackager config signing --identity "Developer ID Installer: Contoso Ltd (TEAMID1234)" --default on
```

Whether a package gets signed is decided in this order (first match wins):

1. `--sign` / `--no-sign` on `build` or `publish`
2. `signing.enabled: true|false` in the project's `recipe.yaml`
3. `sign_by_default` in the global config (`~/.config/macpackager/config.yaml`)

So with default signing **on**, every package is signed unless a recipe says `enabled: false`.
With it **off**, nothing is signed unless a recipe says `enabled: true`.
A recipe can also set its own `signing.identity`.

A vendor pkg without added files or scripts is never re-signed; it keeps the vendor signature.

## Notes

- Output is always a flat distribution `.pkg` (see PLAN.md for why not DMG).
- A vendor `.pkg` with no added files or scripts is uploaded unchanged, so its signature is kept.
- `assign` **replaces** all assignments on the app with the ones in the recipe.
- `available` assignments only work for users (All users or user groups), not for All devices
  or device groups. The recipe check rejects `available` + `allDevices`. Intune itself
  accepts `available` for a device group without an error, and the app is then offered to
  nobody; the group check before publishing is what warns about it.
- After a network error, Graph reads and updates are repeated, but not requests that create
  something: a repeated "create app" could leave a duplicate in Intune.
- Uses Microsoft Graph **beta** (`macOSPkgApp`).
