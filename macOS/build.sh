#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p build
work=$(mktemp -d "$PWD/build/compile.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
app="$work/Mnemonikon.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$work/Icon.iconset"
cp Info.plist "$app/Contents/"
swiftc -swift-version 6 -target "$(uname -m)-apple-macosx14.0" -O Sources/*.swift -o "$app/Contents/MacOS/Mnemonikon"
swift Icon.swift "$work/Icon.iconset"
iconutil -c icns "$work/Icon.iconset" -o "$app/Contents/Resources/Mnemonikon.icns"
codesign --force --sign - --timestamp=none "$app"
codesign --verify --strict "$app"
if [[ -e build/Mnemonikon.app ]]; then
    mv build/Mnemonikon.app "$work/previous.app"
fi
mv "$app" build/
echo "$PWD/build/Mnemonikon.app"
