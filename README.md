# macpackager (PoC)

Build macOS packages Composer-style from a `.dmg`/`.pkg`/`.app` plus your own files and
scripts, and publish them to Intune as **macOS app (PKG)** in one command.
See [PLAN.md](PLAN.md) for the design and roadmap.

## Setup

Requires macOS with the Xcode Command Line Tools (`xcode-select --install`, for
`pkgbuild`/`productbuild`) and Python 3.12 or newer (e.g. the python.org installer).

```sh
python3.14 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e '.[web,dev]'      # '.' alone is enough for the CLI
source .venv/bin/activate
python -m unittest discover -s tests -v     # offline tests (builds real pkgs)
```

### Intune app registration (once per tenant)

1. Entra ID → App registrations → New: name `macpackager`, single tenant.
2. Authentication → *Allow public client flows* = **Yes** (for device code sign-in).
3. API permissions → Microsoft Graph → **Delegated**: `DeviceManagementApps.ReadWrite.All`,
   `Group.Read.All` → *Grant admin consent*.
   For unattended use, add the same as **Application** permissions and create a client secret.

```sh
export MACPKG_TENANT_ID=contoso.onmicrosoft.com
export MACPKG_CLIENT_ID=<application-id>
# export MACPKG_CLIENT_SECRET=...   # optional: app-only auth instead of device code
```

## Usage

```sh
macpackager inspect ~/Downloads/Firefox\ 134.0.dmg      # bundle id, version, type
macpackager init ~/Downloads/Firefox\ 134.0.dmg projects/firefox --prefix com.contoso.pkg
# edit projects/firefox/recipe.yaml: add files, scripts, Intune metadata, assignments
macpackager build projects/firefox                      # -> projects/firefox/dist/Firefox-134.0.pkg
macpackager publish projects/firefox                    # build + upload + assign
macpackager apps                                        # list macOS PKG apps in the tenant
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

What was last uploaded is stored in `<project>/.macpackager-state.json`.

See [examples/firefox/recipe.yaml](examples/firefox/recipe.yaml) for a full recipe.

## Web UI (in development)

```sh
macpackager ui                 # starts on http://127.0.0.1:8765 and opens the browser
```

It only listens on localhost. The printed link contains a one-time token for this run;
other browser tabs or sites can't use the API without it. Needs `pip install -e '.[web]'`.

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
- Uses Microsoft Graph **beta** (`macOSPkgApp`).
