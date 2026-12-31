#!/usr/bin/env bash
# Build, sign, and publish the version in tauri.conf.json as a GitHub release.
#
#   ./scripts/release.sh            test, build, and publish from an up-to-date main
#   ./scripts/release.sh --dry-run  test and build only; publishes nothing, works on any branch
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
REPO="tdfleming/alfred"
SIGN_ID="${ALFRED_SIGNING_IDENTITY:-Alfred}"
UPDATE_KEY="${ALFRED_UPDATE_KEY:-$HOME/.tauri/alfred.key}"
BUNDLE_DIR="apps/desktop/src-tauri/target/release/bundle/macos"
APP="${BUNDLE_DIR}/Alfred.app"
VERSION="$(python3 -c 'import json; print(json.load(open("apps/desktop/src-tauri/tauri.conf.json"))["version"])')"
TAG="v${VERSION}"
ARCHIVE_NAME="Alfred_${VERSION}_aarch64.app.tar.gz"
DRY_RUN=false
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true

fail() { echo "Error: $*" >&2; exit 1; }

echo "== Alfred ${VERSION}: checking"
[[ -f "${UPDATE_KEY}" ]] || fail "update signing key not found at ${UPDATE_KEY}"
# Another signature would make macOS ask for Alfred's privacy permissions again.
security find-identity -p codesigning | grep -qF "\"${SIGN_ID}\"" \
  || fail "signing identity \"${SIGN_ID}\" is not in the Keychain"
if ! $DRY_RUN; then
  [[ "$(git branch --show-current)" == "main" ]] || fail "releases are made from main"
  [[ -z "$(git status --porcelain)" ]] || fail "there are uncommitted changes"
  git fetch --quiet --tags origin
  [[ "$(git rev-parse HEAD)" == "$(git rev-parse origin/main)" ]] || fail "main does not match GitHub"
  [[ -z "$(git tag --list "${TAG}")" ]] \
    || fail "${TAG} already exists; raise the version in tauri.conf.json"
  ! gh release view "${TAG}" --repo "${REPO}" >/dev/null 2>&1 || fail "a ${TAG} release already exists"
fi

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

echo "== Testing"
(cd sidecar && uv sync --quiet --locked --dev && uv run --no-sync pytest -q) >"${WORK}/sidecar.log" 2>&1 & SIDECAR=$!
(cd apps/desktop/src-tauri && cargo test --locked) >"${WORK}/shell.log" 2>&1 & SHELL_TESTS=$!
(cd apps/desktop && pnpm install --frozen-lockfile && pnpm test) >"${WORK}/frontend.log" 2>&1 & FRONTEND=$!
wait_for() { wait "$1" || { tail -40 "${WORK}/$2.log"; fail "$2 tests failed"; }; echo "   $2 tests passed"; }
wait_for "${SIDECAR}" sidecar
wait_for "${SHELL_TESTS}" shell
wait_for "${FRONTEND}" frontend

echo "== Building and signing"
(cd apps/desktop && pnpm tauri build --bundles app) >"${WORK}/build.log" 2>&1 \
  || { tail -40 "${WORK}/build.log"; fail "build failed"; }
codesign --force --deep --sign "${SIGN_ID}" "${APP}" 2>/dev/null
codesign --verify --deep --strict "${APP}"

# Package after signing: the update signature covers the whole archive.
ARCHIVE="${WORK}/${ARCHIVE_NAME}"
COPYFILE_DISABLE=1 tar -czf "${ARCHIVE}" -C "${BUNDLE_DIR}" Alfred.app
mkdir "${WORK}/unpacked"
tar -xzf "${ARCHIVE}" -C "${WORK}/unpacked"
codesign --verify --deep --strict "${WORK}/unpacked/Alfred.app"
(cd apps/desktop && pnpm tauri signer sign --private-key-path "${UPDATE_KEY}" --password "" \
  --app-version "${VERSION}" "${ARCHIVE}") \
  >"${WORK}/sign.log" 2>&1 || { tail -20 "${WORK}/sign.log"; fail "could not sign the update"; }
[[ -s "${ARCHIVE}.sig" ]] || fail "no update signature was created"

if $DRY_RUN; then
  echo "== Dry run complete: $(du -h "${ARCHIVE}" | cut -f1 | tr -d ' ') update package built and signed, nothing published"
  exit 0
fi

echo "== Publishing"
# Stay a draft, invisible to the app, until every file is in place.
gh release create "${TAG}" "${ARCHIVE}" --repo "${REPO}" --draft --generate-notes \
  --target "$(git rev-parse HEAD)" --title "Alfred ${VERSION}" >/dev/null
gh release view "${TAG}" --repo "${REPO}" --json body,assets >"${WORK}/release.json"
python3 - "${WORK}" "${VERSION}" "${ARCHIVE_NAME}" <<'PY'
import datetime, json, pathlib, sys

work, version, name = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
release = json.loads((work / "release.json").read_text())
asset = next(a for a in release["assets"] if a["name"] == name)
manifest = {
    "version": version,
    "notes": release["body"],
    "pub_date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "platforms": {
        "darwin-aarch64": {
            "signature": (work / f"{name}.sig").read_text().strip(),
            # The API address works with a sign-in header; the browser link does not.
            "url": asset["apiUrl"],
        }
    },
}
(work / "latest.json").write_text(json.dumps(manifest, indent=2))
PY
gh release upload "${TAG}" "${WORK}/latest.json" --repo "${REPO}" >/dev/null
gh release edit "${TAG}" --repo "${REPO}" --draft=false --latest >/dev/null
echo "== Published: https://github.com/${REPO}/releases/tag/${TAG}"
