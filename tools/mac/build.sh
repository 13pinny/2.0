#!/bin/bash
# Builds "Mouse Mirror.app" (Apple Silicon + Intel) and MouseMirror.zip into $1 (default ./build).
# Needs macOS with the Xcode command line tools.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=${1:-build}
app="$out/Mouse Mirror.app"
rm -rf "$app"; mkdir -p "$app/Contents/MacOS"
for arch in arm64 x86_64; do
  swiftc -O -swift-version 5 -parse-as-library -target $arch-apple-macos13.0 \
    "$here/MouseMirror.swift" -o "$out/mm-$arch"
done
lipo -create "$out/mm-arm64" "$out/mm-x86_64" -output "$app/Contents/MacOS/MouseMirror"
rm "$out"/mm-*
cat > "$app/Contents/Info.plist" <<'P'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Mouse Mirror</string>
<key>CFBundleIdentifier</key><string>homes.kartis.mousemirror</string>
<key>CFBundleExecutable</key><string>MouseMirror</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
P
codesign --force --sign - "$app"
ditto -c -k --keepParent "$app" "$out/MouseMirror.zip"
