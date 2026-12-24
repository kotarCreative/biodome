#!/usr/bin/env bash
# Fetch or reuse the pinned Firecracker microVM prerequisites without Go:
# Alpine minirootfs, the Firecracker CI guest kernel, and Firecracker itself.
# Existing destination files are verified and reused; unknown files are never
# overwritten or removed. See blood/ASSETS.md.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/common.sh
source "$SCRIPT_DIR/common.sh"

REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
ASSETS_DIR="${MICROVM_DOWNLOAD_DIR:-$REPO_ROOT/packages/core/runtime/microvm/assets}"
FIRECRACKER_BIN="${MICROVM_FIRECRACKER:-$REPO_ROOT/packages/core/runtime/microvm/bin/firecracker}"
GUEST_BIN_DIR="${MICROVM_GUEST_BIN:-$REPO_ROOT/blood/guest/bin}"

# See blood/ASSETS.md for upstream sources and verification instructions.
ALPINE_VERSION="3.24.3"
ALPINE_ARCHIVE="alpine-minirootfs-${ALPINE_VERSION}-x86_64.tar.gz"
ALPINE_SHA256="f8e1cafba9b1b283b5d30d06f9885c8d2bc161ffe9083ade8e2e157813a53407"
ALPINE_URL="https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/${ALPINE_ARCHIVE}"

KERNEL_VERSION="6.1.102"
KERNEL_NAME="vmlinux-${KERNEL_VERSION}"
KERNEL_SHA256="cf42303c29e8c4a02798f357ba056c5567baf074aaed4eec78c997fb9df08cf9"
KERNEL_URL="https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.11/x86_64/${KERNEL_NAME}"

FIRECRACKER_VERSION="1.17.0"
FIRECRACKER_RELEASE="v${FIRECRACKER_VERSION}"
FIRECRACKER_TARBALL="firecracker-v${FIRECRACKER_VERSION}-x86_64.tgz"
FIRECRACKER_ARCHIVE_SHA256="06094a1108ae9e82aa4c23a775aa92758f53f1175d422270d9d6162cb9ade558"
FIRECRACKER_URL="https://github.com/firecracker-microvm/firecracker/releases/download/${FIRECRACKER_RELEASE}/${FIRECRACKER_TARBALL}"
FIRECRACKER_ARCHIVE_MEMBER="release-v${FIRECRACKER_VERSION}-x86_64/firecracker-v${FIRECRACKER_VERSION}-x86_64"
FIRECRACKER_SHA256="99ad0f5cd0514a88aad0e9ae8cfdb3cc3b4ab9d190e1194602406c786b5de7a5"

ALPINE_DEST="$ASSETS_DIR/$ALPINE_ARCHIVE"
KERNEL_DEST="$ASSETS_DIR/$KERNEL_NAME"
GUEST_KERNEL_DEST="$GUEST_BIN_DIR/$KERNEL_NAME"

OFFLINE="${MICROVM_OFFLINE:-0}"
STAGE=""
CURRENT_TMP=""

usage() {
  cat <<'EOF'
Usage: blood/scripts/microvm-assets.sh [--offline]

Fetch and checksum-verify pinned Firecracker microVM prerequisites without Go,
then stage the guest kernel into blood/guest/bin/:

  packages/core/runtime/microvm/assets/alpine-minirootfs-3.24.3-x86_64.tar.gz
  packages/core/runtime/microvm/assets/vmlinux-6.1.102
  packages/core/runtime/microvm/bin/firecracker
  blood/guest/bin/vmlinux-6.1.102 (copy of the verified kernel)

Existing destination files with the pinned SHA-256 are reused untouched.
Different, unknown, non-regular, or symlinked destination files are refused
and left untouched.

Options:
  --offline    Never access the network; require verified existing assets or
               local source files supplied through the environment variables.
  -h, --help   Show this help.

Environment:
  MICROVM_OFFLINE=1    Same as --offline.
  MICROVM_DOWNLOAD_DIR Asset directory (default: packages/core/runtime/microvm/assets).
  MICROVM_FIRECRACKER  Firecracker output path (default: packages/core/runtime/microvm/bin/firecracker).
  MICROVM_GUEST_BIN    Guest bin directory for the staged kernel (default: blood/guest/bin).
  ALPINE_TGZ           Local Alpine tarball to verify/install instead of downloading.
  KERNEL_FILE          Local vmlinux-6.1.102 to verify/install instead of downloading.
  FIRECRACKER_ARCHIVE  Local firecracker-v1.17.0-x86_64.tgz instead of downloading.
  TMPDIR               Temporary staging directory (default: /tmp).
EOF
}

cleanup() {
  [[ -z "$CURRENT_TMP" ]] || rm -f "$CURRENT_TMP"
  [[ -z "$STAGE" ]] || rm -rf "$STAGE"
}
trap cleanup EXIT

while (( $# > 0 )); do
  case "$1" in
    --offline) OFFLINE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
  shift
done

case "$OFFLINE" in
  0|1) ;;
  *) die "MICROVM_OFFLINE must be 0 or 1 (got: $OFFLINE)" ;;
esac

ensure_stage() {
  if [[ -z "$STAGE" ]]; then
    local base="${TMPDIR:-/tmp}"
    mkdir -p "$base"
    STAGE="$(mktemp -d "$base/blood-microvm-assets.XXXXXX")"
  fi
}

verify_source_hash() {
  local path="$1" expected="$2" label="$3" actual
  [[ -f "$path" ]] || die "$label source not found: $path"
  actual="$(sha256_of "$path")"
  [[ "$actual" == "$expected" ]] || \
    die "$label checksum mismatch at $path (expected $expected, got $actual)"
}

verify_regular_hash() {
  local path="$1" expected="$2" label="$3" actual
  [[ -f "$path" && ! -L "$path" ]] || \
    die "$label destination is not a regular file: $path (refusing to use or overwrite)"
  actual="$(sha256_of "$path")"
  [[ "$actual" == "$expected" ]] || \
    die "$label checksum mismatch at $path (expected $expected, got $actual; leaving it untouched)"
}

download_verified() {
  local url="$1" expected="$2" label="$3" dest="$4"
  command -v curl >/dev/null 2>&1 || \
    die "curl is required to download $label (use --offline with local assets)"
  log "Downloading $label from $url"
  curl -fsSL --proto '=https' --tlsv1.2 --retry 2 --connect-timeout 20 -o "$dest" "$url" || \
    die "failed to download $label from $url"
  verify_source_hash "$dest" "$expected" "$label"
  log "Verified $label ($expected)"
}

install_new_file() {
  local src="$1" dest="$2" mode="$3" label="$4" dir
  [[ -f "$src" ]] || die "internal error: staged $label is not a regular file: $src"
  dir="$(dirname "$dest")"
  mkdir -p "$dir"
  [[ ! -e "$dest" && ! -L "$dest" ]] || \
    die "$label destination appeared before install: $dest (refusing to overwrite)"
  CURRENT_TMP="$(mktemp "$dir/.microvm-assets.XXXXXX")"
  cp "$src" "$CURRENT_TMP"
  chmod "$mode" "$CURRENT_TMP"
  if [[ -e "$dest" || -L "$dest" ]]; then
    die "$label destination appeared before install: $dest (refusing to overwrite)"
  fi
  mv -n "$CURRENT_TMP" "$dest"
  if [[ -e "$CURRENT_TMP" ]]; then
    die "$label destination already exists: $dest (refusing to overwrite)"
  fi
  CURRENT_TMP=""
  log "Installed $label at $dest"
}

# Preflight every existing destination before downloading or installing
# anything. If any existing file is unknown or corrupt, make no changes.
have_alpine=0
have_kernel=0
have_firecracker=0
have_guest_kernel=0

if [[ -e "$ALPINE_DEST" || -L "$ALPINE_DEST" ]]; then
  verify_regular_hash "$ALPINE_DEST" "$ALPINE_SHA256" "Alpine $ALPINE_VERSION minirootfs"
  have_alpine=1
  log "Reusing verified Alpine $ALPINE_VERSION minirootfs at $ALPINE_DEST"
fi
if [[ -e "$KERNEL_DEST" || -L "$KERNEL_DEST" ]]; then
  verify_regular_hash "$KERNEL_DEST" "$KERNEL_SHA256" "Linux $KERNEL_VERSION kernel"
  have_kernel=1
  log "Reusing verified Linux $KERNEL_VERSION kernel at $KERNEL_DEST"
fi
if [[ -e "$FIRECRACKER_BIN" || -L "$FIRECRACKER_BIN" ]]; then
  verify_regular_hash "$FIRECRACKER_BIN" "$FIRECRACKER_SHA256" "Firecracker $FIRECRACKER_VERSION binary"
  have_firecracker=1
  log "Reusing verified Firecracker $FIRECRACKER_VERSION at $FIRECRACKER_BIN"
fi
if [[ -e "$GUEST_KERNEL_DEST" || -L "$GUEST_KERNEL_DEST" ]]; then
  verify_regular_hash "$GUEST_KERNEL_DEST" "$KERNEL_SHA256" "staged guest kernel"
  have_guest_kernel=1
  log "Reusing verified staged guest kernel at $GUEST_KERNEL_DEST"
fi

# Verify/download and extract everything that is missing into the private
# staging directory first. Nothing is installed until all missing inputs are
# verified.
alpine_src=""
kernel_src=""
firecracker_src=""

if (( ! have_alpine )); then
  if [[ -n "${ALPINE_TGZ:-}" ]]; then
    verify_source_hash "$ALPINE_TGZ" "$ALPINE_SHA256" "Alpine $ALPINE_VERSION minirootfs"
    alpine_src="$ALPINE_TGZ"
  elif (( OFFLINE )); then
    die "Alpine $ALPINE_VERSION minirootfs missing at $ALPINE_DEST (offline mode; set ALPINE_TGZ or place the verified file there)"
  else
    ensure_stage
    alpine_src="$STAGE/$ALPINE_ARCHIVE"
    download_verified "$ALPINE_URL" "$ALPINE_SHA256" "Alpine $ALPINE_VERSION minirootfs" "$alpine_src"
  fi
fi

if (( ! have_kernel )); then
  if [[ -n "${KERNEL_FILE:-}" ]]; then
    verify_source_hash "$KERNEL_FILE" "$KERNEL_SHA256" "Linux $KERNEL_VERSION kernel"
    kernel_src="$KERNEL_FILE"
  elif (( OFFLINE )); then
    die "Linux $KERNEL_VERSION kernel missing at $KERNEL_DEST (offline mode; set KERNEL_FILE or place the verified file there)"
  else
    ensure_stage
    kernel_src="$STAGE/$KERNEL_NAME"
    download_verified "$KERNEL_URL" "$KERNEL_SHA256" "Linux $KERNEL_VERSION kernel" "$kernel_src"
  fi
fi

if (( ! have_firecracker )); then
  if [[ -n "${FIRECRACKER_ARCHIVE:-}" ]]; then
    fc_archive="$FIRECRACKER_ARCHIVE"
    verify_source_hash "$fc_archive" "$FIRECRACKER_ARCHIVE_SHA256" "Firecracker $FIRECRACKER_VERSION archive"
  elif (( OFFLINE )); then
    die "Firecracker $FIRECRACKER_VERSION missing at $FIRECRACKER_BIN (offline mode; set FIRECRACKER_ARCHIVE or place the verified binary there)"
  else
    ensure_stage
    fc_archive="$STAGE/$FIRECRACKER_TARBALL"
    download_verified "$FIRECRACKER_URL" "$FIRECRACKER_ARCHIVE_SHA256" "Firecracker $FIRECRACKER_VERSION archive" "$fc_archive"
  fi
  ensure_stage
  mkdir -p "$STAGE/firecracker-extract"
  tar -xzf "$fc_archive" -C "$STAGE/firecracker-extract" --no-same-owner "$FIRECRACKER_ARCHIVE_MEMBER"
  firecracker_src="$STAGE/firecracker-extract/$FIRECRACKER_ARCHIVE_MEMBER"
  verify_source_hash "$firecracker_src" "$FIRECRACKER_SHA256" "Firecracker $FIRECRACKER_VERSION binary"
  log "Verified Firecracker $FIRECRACKER_VERSION binary ($FIRECRACKER_SHA256)"
fi

# Install only missing destinations. Existing verified files were left alone.
if (( ! have_alpine )); then
  install_new_file "$alpine_src" "$ALPINE_DEST" 0644 "Alpine $ALPINE_VERSION minirootfs"
fi
if (( ! have_kernel )); then
  install_new_file "$kernel_src" "$KERNEL_DEST" 0644 "Linux $KERNEL_VERSION kernel"
fi
if (( ! have_firecracker )); then
  install_new_file "$firecracker_src" "$FIRECRACKER_BIN" 0755 "Firecracker $FIRECRACKER_VERSION binary"
fi
if (( ! have_guest_kernel )); then
  install_new_file "$KERNEL_DEST" "$GUEST_KERNEL_DEST" 0644 "staged guest kernel"
fi

log "MicroVM prerequisites are ready"
log "  assets:      $ASSETS_DIR"
log "  firecracker: $FIRECRACKER_BIN"
log "  guest kernel: $GUEST_KERNEL_DEST"
