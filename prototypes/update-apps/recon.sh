#!/bin/zsh
# macpackager recon: which apps are on this Mac, by bundle ID and version. Changes nothing.
# Prints one line:  n=2;com.docker.docker=4.103.0;com.knollsoft.Rectangle=2.0.5@home
#   n = number of apps found    @home = in a user's own Applications folder

# Only report these bundle IDs, e.g. (com.knollsoft.Rectangle com.docker.docker).
# Empty = every app except Apple's.
TRACKED=()

export LC_ALL=C
setopt null_glob
LIMIT=19000                 # Intune accepts at most 20 KB
typeset -Ua found=()       # no duplicates

value() { plutil -extract "$2" raw -o - "$1/Contents/Info.plist" 2>/dev/null }

while IFS= read -r app; do
  id=$(value "$app" CFBundleIdentifier) || continue
  if (( ${#TRACKED} )); then
    (( ${TRACKED[(Ie)$id]} )) || continue
  elif [[ $id == com.apple.* ]]; then
    continue
  fi
  version=$(value "$app" CFBundleShortVersionString) || version="?"
  entry="${id//[;=@[:cntrl:]]/_}=${version//[;=@[:cntrl:]]/_}"
  [[ $app == /Users/* ]] && entry+="@home"
  found+=("$entry")
done < <(find /Applications /Users/*/Applications -maxdepth 3 -name '*.app' -prune -print 2>/dev/null)

line="n=${#found}"
for entry in ${(o)found}; do
  (( ${#line} + ${#entry} + 1 > LIMIT )) && break     # fewer entries than n = cut off
  line+=";$entry"
done
echo "$line"
exit 0
