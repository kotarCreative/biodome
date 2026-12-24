#!/usr/bin/env bash
# Shared configuration and helpers for the Blood 0.0.19 build scripts.
set -euo pipefail

BLOOD_VERSION="0.0.19"
BLOOD_ARCHIVE_NAME="blood-${BLOOD_VERSION}-linux-x86_64.tar.gz"
BLOOD_RELEASE_URL="https://github.com/anomalyco/blood/releases/download/v${BLOOD_VERSION}/${BLOOD_ARCHIVE_NAME}"
BLOOD_ARCHIVE_SHA256="1ed9c1a22f26a5de04901a0cd2ac4e5dc86fc74dc1151231d30cc01f88a1b9c8"
BLOOD_BIN_SHA256="64eca06fd298496edcc7b99600f6f7dbee20939b64cfa46b2c255155e76c573d"
BLOOD_DOCKER_IMAGE_DEFAULT="biodome-blood-build:0.0.19"

log() {
  printf '==> %s\n' "$*" >&2
}

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

sha256_of() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  else
    die "sha256sum or shasum is required"
  fi
}

blood_init_paths() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  BLOOD_DIR="${BLOOD_DIR:-$(cd "$script_dir/.." && pwd -P)}"
  BLOOD_DIR="$(cd "$BLOOD_DIR" && pwd -P)"
  BLOOD_HOME="${BLOOD_HOME:-$BLOOD_DIR/.toolchain/blood-$BLOOD_VERSION}"
  case "$BLOOD_HOME" in
    /*) ;;
    *) BLOOD_HOME="$BLOOD_DIR/$BLOOD_HOME" ;;
  esac
  BLOOD_PROJECT_DIR="${BLOOD_PROJECT_DIR:-$BLOOD_DIR}"
  case "$BLOOD_PROJECT_DIR" in
    /*) ;;
    *) BLOOD_PROJECT_DIR="$BLOOD_DIR/$BLOOD_PROJECT_DIR" ;;
  esac
  BLOOD_OUT="${BLOOD_OUT:-$BLOOD_DIR/bin/biodome}"
  case "$BLOOD_OUT" in
    /*) ;;
    *) BLOOD_OUT="$BLOOD_DIR/$BLOOD_OUT" ;;
  esac
  BLOOD_ENTRY="${BLOOD_ENTRY:-}"
  BLOOD_BUILD_FLAGS="${BLOOD_BUILD_FLAGS---release}"
  BLOOD_DOCKER_IMAGE="${BLOOD_DOCKER_IMAGE:-$BLOOD_DOCKER_IMAGE_DEFAULT}"
  BLOOD_DOCKER_MEMORY="${BLOOD_DOCKER_MEMORY:-2g}"
  export BLOOD_DIR BLOOD_HOME BLOOD_PROJECT_DIR BLOOD_OUT BLOOD_ENTRY
  export BLOOD_BUILD_FLAGS BLOOD_DOCKER_IMAGE BLOOD_DOCKER_MEMORY
}

blood_require_project() {
  [[ -d "$BLOOD_PROJECT_DIR" ]] || die "project directory not found: $BLOOD_PROJECT_DIR"
  BLOOD_PROJECT_DIR="$(cd "$BLOOD_PROJECT_DIR" && pwd -P)"
  if [[ ! -f "$BLOOD_PROJECT_DIR/package.blood" && ! -f "$BLOOD_PROJECT_DIR/workspace.blood" ]]; then
    die "no package.blood or workspace.blood in $BLOOD_PROJECT_DIR (set BLOOD_PROJECT_DIR to the Blood project)"
  fi
  export BLOOD_PROJECT_DIR
}

blood_require_compiler() {
  [[ -d "$BLOOD_HOME" ]] || die "pinned Blood compiler directory not found: $BLOOD_HOME (run 'make toolchain' or set BLOOD_HOME)"
  BLOOD_HOME="$(cd "$BLOOD_HOME" && pwd -P)"
  [[ -x "$BLOOD_HOME/blood" ]] || die "Blood compiler is missing or not executable: $BLOOD_HOME/blood"
  [[ -d "$BLOOD_HOME/std-store" ]] || die "Blood std-store is missing: $BLOOD_HOME/std-store"

  local actual
  actual="$(sha256_of "$BLOOD_HOME/blood")"
  [[ "$actual" == "$BLOOD_BIN_SHA256" ]] || die "compiler checksum mismatch for $BLOOD_HOME/blood (expected Blood $BLOOD_VERSION release binary $BLOOD_BIN_SHA256, got $actual)"
  export BLOOD_HOME
}

blood_check_version() {
  local compiler="$1" output
  output="$("$compiler" --version 2>&1)" || die "failed to run $compiler --version"
  [[ "$output" == "blood $BLOOD_VERSION "* ]] || die "unexpected compiler version: $output (expected Blood $BLOOD_VERSION)"
}

blood_prepare_out() {
  local out_dir
  out_dir="$(dirname "$BLOOD_OUT")"
  mkdir -p "$out_dir"
  out_dir="$(cd "$out_dir" && pwd -P)"
  BLOOD_OUT="$out_dir/$(basename "$BLOOD_OUT")"
  export BLOOD_OUT
}

blood_build_args() {
  BLOOD_BUILD_ARGS=(build)
  if [[ -n "$BLOOD_ENTRY" ]]; then
    BLOOD_BUILD_ARGS+=("$BLOOD_ENTRY")
  fi
  if [[ -n "$BLOOD_BUILD_FLAGS" ]]; then
    local -a extra=()
    read -r -a extra <<< "$BLOOD_BUILD_FLAGS"
    if (( ${#extra[@]} > 0 )); then
      BLOOD_BUILD_ARGS+=("${extra[@]}")
    fi
  fi
}
