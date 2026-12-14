#!/bin/sh
# Builds the macOS installer: PyInstaller JustCreate.app (signed) → component pkg → product pkg (signed)
# → notarized + stapled.   sh packaging/macos/build.sh   (from apps/worker, on a Mac)
#
# Environment:
#   CHROME_EXTENSION_ID / EDGE_EXTENSION_ID   as on Windows (build.ps1)
#   MACOS_APP_IDENTITY        "Developer ID Application: … (TEAMID)" — signs the app (hardened runtime)
#   MACOS_INSTALLER_IDENTITY  "Developer ID Installer: … (TEAMID)"   — signs the pkg
#   APPLE_ID / APPLE_TEAM_ID / APPLE_APP_PASSWORD   notarization (app-specific password)
#   (the signing identities must already be in a keychain: the release workflow imports them)
# Without them the build is unsigned / not notarized (fine locally, refused by the auto-updater).
# Output: build/installer/JustCreate-<version>.pkg and its .sha256
set -eu
cd "$(dirname "$0")/../.."
VERSION=$(uv run python -c "from worker.version import APP_VERSION; print(APP_VERSION)")
STORE_ID=${CHROME_EXTENSION_ID:-}
STORE_ID=${STORE_ID%%,*}
echo "JustCreate $VERSION"
[ -n "$STORE_ID" ] || echo "warning: CHROME_EXTENSION_ID is not set: the installed host will refuse every extension"

rm -rf build/dist build/macos-scripts build/macos-resources
# The canvas board page (apps/desktop-board → worker/ui_board_app), bundled by the spec.
(cd ../.. && npm run build -w desktop-board)
uv run --with 'pyinstaller>=6.10,<7' pyinstaller packaging/justcreate.spec --noconfirm --distpath build/dist --workpath build/work
APP=build/dist/JustCreate.app
cp packaging/macos/uninstall.sh "$APP/Contents/Resources/uninstall.sh"
chmod +x "$APP/Contents/Resources/uninstall.sh"
if [ -n "${MACOS_APP_IDENTITY:-}" ]; then
  # Re-sign the bundle after adding uninstall.sh (PyInstaller signed the binaries already).
  codesign --force --options runtime --timestamp --entitlements packaging/macos/entitlements.plist \
    --sign "$MACOS_APP_IDENTITY" "$APP"
  codesign --verify --deep --strict --verbose=2 "$APP"
fi

# The conclusion page links to the extension's Web Store page.
mkdir -p build/macos-scripts build/macos-resources build/installer
cp packaging/macos/scripts/postinstall build/macos-scripts/postinstall
chmod +x build/macos-scripts/postinstall
sed "s|@STORE_ID@|$STORE_ID|g" packaging/macos/resources/conclusion.html > build/macos-resources/conclusion.html
cp packaging/macos/resources/welcome.html build/macos-resources/

pkgbuild --component "$APP" --install-location /Applications --scripts build/macos-scripts \
  --identifier com.justcreate.app --version "$VERSION" build/JustCreate-component.pkg
sed "s|@VERSION@|$VERSION|g" packaging/macos/distribution.xml > build/distribution.xml
PKG="build/installer/JustCreate-$VERSION.pkg"
if [ -n "${MACOS_INSTALLER_IDENTITY:-}" ]; then
  productbuild --distribution build/distribution.xml --resources build/macos-resources --package-path build \
    --sign "$MACOS_INSTALLER_IDENTITY" "$PKG"
else
  echo "warning: no MACOS_INSTALLER_IDENTITY: building an unsigned pkg"
  productbuild --distribution build/distribution.xml --resources build/macos-resources --package-path build "$PKG"
fi

if [ -n "${APPLE_ID:-}" ] && [ -n "${MACOS_INSTALLER_IDENTITY:-}" ]; then
  xcrun notarytool submit "$PKG" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
    --password "$APPLE_APP_PASSWORD" --wait
  xcrun stapler staple "$PKG"
  spctl --assess --type install -v "$PKG"
else
  echo "warning: not notarized (APPLE_ID / signing not configured)"
fi

shasum -a 256 "$PKG" | cut -d' ' -f1 | tr -d '\n' > "$PKG.sha256"
echo "built $PKG ($(cat "$PKG.sha256"))"
