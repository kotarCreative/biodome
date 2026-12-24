#!/usr/bin/env bash
# Build the Blood CLI with the pinned local compiler. This mode executes the
# compiler on the host; use scripts/docker-build.sh for isolated builds.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/common.sh
source "$SCRIPT_DIR/common.sh"

blood_init_paths
blood_require_project
blood_require_compiler
blood_check_version "$BLOOD_HOME/blood"
blood_prepare_out
blood_build_args

tmp_out="${BLOOD_OUT}.tmp.$$"
stage=""
cleanup() {
  rm -f "$tmp_out"
  if [[ -n "$stage" ]]; then rm -rf "$stage"; fi
}
trap cleanup EXIT

# The root CLI shares a directory with several independent packages.
if [[ "$BLOOD_PROJECT_DIR" == "$BLOOD_DIR" ]]; then
  stage="$(mktemp -d "${TMPDIR:-/tmp}/blood-cli.XXXXXX")"
  cp -R "$BLOOD_DIR"/{main.blood,package.blood,core} "$stage/"
  BLOOD_PROJECT_DIR="$stage"
fi

log "Building Blood $BLOOD_VERSION CLI with local pinned compiler"
log "  compiler: $BLOOD_HOME/blood"
log "  project:  $BLOOD_PROJECT_DIR"
log "  output:   $BLOOD_OUT"
(
  cd "$BLOOD_PROJECT_DIR"
  BLOOD_STD_STORE="$BLOOD_HOME/std-store" \
    "$BLOOD_HOME/blood" "${BLOOD_BUILD_ARGS[@]}" -o "$tmp_out"
)
[[ -s "$tmp_out" ]] || die "compiler did not produce a binary at $tmp_out"
chmod 755 "$tmp_out"
mv -f "$tmp_out" "$BLOOD_OUT"
log "Built $BLOOD_OUT"
