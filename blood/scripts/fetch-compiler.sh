#!/usr/bin/env bash
# Download or copy the official Blood 0.0.19 release into an ignored local
# toolchain directory. No installer script and no global installation.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/common.sh
source "$SCRIPT_DIR/common.sh"

blood_init_paths

target="$BLOOD_HOME"
if [[ -x "$target/blood" && -d "$target/std-store" ]]; then
  actual="$(sha256_of "$target/blood")"
  [[ "$actual" == "$BLOOD_BIN_SHA256" ]] || die "existing compiler at $target does not match pinned Blood $BLOOD_VERSION ($actual)"
  log "Pinned Blood $BLOOD_VERSION compiler already present at $target"
  exit 0
fi
[[ ! -e "$target" ]] || die "destination exists but is not a valid Blood $BLOOD_VERSION tree: $target"

work_base="${TMPDIR:-/tmp}"
mkdir -p "$work_base"
stage="$(mktemp -d "$work_base/blood-toolchain.XXXXXX")"
cleanup() {
  rm -rf "$stage"
}
trap cleanup EXIT

archive="${BLOOD_ARCHIVE:-}"
if [[ -z "$archive" ]]; then
  command -v curl >/dev/null 2>&1 || die "curl is required to download the official release (or set BLOOD_ARCHIVE to a local archive)"
  archive="$stage/$BLOOD_ARCHIVE_NAME"
  log "Downloading official Blood $BLOOD_VERSION release"
  curl -fsSL --proto '=https' --tlsv1.2 --retry 2 -o "$archive" "$BLOOD_RELEASE_URL"
else
  [[ -f "$archive" ]] || die "BLOOD_ARCHIVE not found: $archive"
  log "Using local Blood $BLOOD_VERSION archive: $archive"
fi

actual_archive="$(sha256_of "$archive")"
[[ "$actual_archive" == "$BLOOD_ARCHIVE_SHA256" ]] || die "archive checksum mismatch for $archive (expected $BLOOD_ARCHIVE_SHA256, got $actual_archive)"

mkdir -p "$stage/extract"
tar -xzf "$archive" -C "$stage/extract" --no-same-owner blood std-store
[[ -x "$stage/extract/blood" ]] || die "archive did not contain executable blood"
[[ -d "$stage/extract/std-store" ]] || die "archive did not contain std-store/"
actual_bin="$(sha256_of "$stage/extract/blood")"
[[ "$actual_bin" == "$BLOOD_BIN_SHA256" ]] || die "compiler checksum mismatch after extraction (expected $BLOOD_BIN_SHA256, got $actual_bin)"

mkdir -p "$(dirname "$target")"
mv "$stage/extract" "$target"
trap - EXIT
rm -rf "$stage"
log "Extracted pinned Blood $BLOOD_VERSION compiler to $target"
