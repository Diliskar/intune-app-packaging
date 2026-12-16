# macpackager (PoC)

Build macOS packages Composer-style from a `.dmg`/`.pkg`/`.app` plus your own files and
scripts, and publish them to Intune as **macOS app (PKG)** in one command.
See [PLAN.md](PLAN.md) for the design and roadmap.

## Setup

Requires macOS with the Xcode Command Line Tools (`xcode-select --install`, for
`pkgbuild`/`productbuild`) and [uv](https://docs.astral.sh/uv/). The Python version is
pinned in `.python-version` (3.14); uv uses an installed one or downloads it.

```sh
uv sync                                         # creates .venv from uv.lock (incl. dev tools)
uv run python -m unittest discover -s tests -v  # offline tests (builds real pkgs)
uv run macpackager --help                       # or: source .venv/bin/activate
```

Without uv: `python3 -m venv .venv && .venv/bin/pip install -e .` (Python 3.12+).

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
macpackager config prefix com.contoso.pkg                # once: package identifier prefix
macpackager init ~/Downloads/Firefox\ 134.0.dmg projects/firefox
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
uv run macpackager ui          # starts on http://127.0.0.1:8765 and opens the browser
```

Projects can be created there too ("+ New package"): pick or drop an installer, check the
detected values, then add files, scripts and assignments. The gear opens global settings
(identifier prefix, signing).

It only listens on localhost. The printed link contains a one-time token for this run;
other browser tabs or sites can't use the API without it.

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
