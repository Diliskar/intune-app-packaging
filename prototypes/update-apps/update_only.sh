#!/bin/zsh
# Intune pre-install script: only update. Exit 0 = install the package, exit 1 = leave this Mac alone.
APP="/Applications/Rectangle.app"
BUNDLE_ID="com.knollsoft.Rectangle"
NEW="2.0.7"                               # the version in this package

value() { plutil -extract "$1" raw -o - "$APP/Contents/Info.plist" 2>/dev/null }

if [[ "$(value CFBundleIdentifier)" != "$BUNDLE_ID" ]]; then
  echo "$BUNDLE_ID is not in /Applications: nothing to update"
  exit 1
fi

installed=$(value CFBundleShortVersionString)
autoload -Uz is-at-least
if [[ -z "$installed" ]] || is-at-least "$NEW" "$installed"; then
  echo "$BUNDLE_ID ${installed:-(unknown version)} is not older than $NEW: nothing to update"
  exit 1
fi

echo "updating $BUNDLE_ID from $installed to $NEW"
exit 0
