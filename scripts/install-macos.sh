#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DESKTOP_DIR="${REPO_ROOT}/apps/desktop"
BUILT_APP="${DESKTOP_DIR}/src-tauri/target/release/bundle/macos/Alfred.app"
DEST_APP="/Applications/Alfred.app"
SIGN_ID="${ALFRED_SIGNING_IDENTITY:-Alfred}"

echo "Building Alfred.app from ${DESKTOP_DIR}..."
(cd "${DESKTOP_DIR}" && pnpm tauri build --bundles app)

echo "Stopping any running Alfred instance..."
osascript -e 'tell application "Alfred" to quit' >/dev/null 2>&1 || pkill -f alfred-desktop >/dev/null 2>&1 || true
sleep 1

echo "Installing to ${DEST_APP}..."
rm -rf "${DEST_APP}"
cp -R "${BUILT_APP}" "${DEST_APP}"

if security find-identity -p codesigning 2>/dev/null | grep -qF "\"${SIGN_ID}\""; then
  echo "Signing ${DEST_APP} with identity \"${SIGN_ID}\"..."
  codesign --force --deep --sign "${SIGN_ID}" "${DEST_APP}"
else
  echo "Signing identity \"${SIGN_ID}\" not found in Keychain; falling back to ad-hoc signing."
  codesign --force --deep --sign - "${DEST_APP}"
fi

echo "Designated requirement:"
codesign -d -r- "${DEST_APP}" 2>&1

echo "Launching ${DEST_APP}..."
open "${DEST_APP}"
