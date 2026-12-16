#!/bin/sh
# Runs as root after the payload is installed. $3 is the target volume.
# Remove quarantine in case the app was copied with it.
/usr/bin/xattr -dr com.apple.quarantine "$3/Applications/Firefox.app" 2>/dev/null
exit 0
