#!/usr/bin/env bash
# Build the Blood CLI inside an isolated disposable Docker container using
# the pinned, checksum-verified compiler. The host compiler is never executed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/common.sh
source "$SCRIPT_DIR/common.sh"

blood_init_paths
blood_require_project
blood_require_compiler
blood_prepare_out
blood_build_args

command -v docker >/dev/null 2>&1 || die "docker is required for the isolated build"
docker image inspect "$BLOOD_DOCKER_IMAGE" >/dev/null 2>&1 || \
  die "cached Docker image '$BLOOD_DOCKER_IMAGE' not found locally; run 'make docker-image' first (image pulls are disabled; override BLOOD_DOCKER_IMAGE)"

work_base="${TMPDIR:-/tmp}"
mkdir -p "$work_base"
stage="$(mktemp -d "$work_base/blood-build.XXXXXX")"
tmp_out="${BLOOD_OUT}.tmp.$$"
cleanup() {
  rm -rf "$stage"
  rm -f "$tmp_out"
}
trap cleanup EXIT

mkdir -p "$stage/project"
# Stage one package at a time. The planner, engine, runtime and guest
# have independent entry points and must not include each other's sources.
exclude=()
if [[ "$BLOOD_PROJECT_DIR" == "$BLOOD_DIR" ]]; then
  for package in runtime client guest engine render images sandbox forward microvm network egress; do
    exclude+=("--exclude=./$package")
  done
fi
tar -C "$BLOOD_PROJECT_DIR" \
  "${exclude[@]}" \
  --exclude='./.blood' \
  --exclude='./.build' \
  --exclude='./.toolchain' \
  --exclude='./.git' \
  --exclude='./bin' \
  -cf - . | tar -C "$stage/project" -xf -

log "Building Blood $BLOOD_VERSION CLI in isolated Docker container"
log "  image:    $BLOOD_DOCKER_IMAGE"
log "  compiler: $BLOOD_HOME (read-only mount)"
log "  project:  $BLOOD_PROJECT_DIR (staged copy)"
log "  output:   $BLOOD_OUT"

docker run --rm \
  --pull=never \
  --network none \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" \
  --pids-limit 256 \
  --memory "$BLOOD_DOCKER_MEMORY" \
  --mount "type=bind,src=$stage/project,dst=/work" \
  --mount "type=bind,src=$BLOOD_HOME,dst=/opt/blood,readonly" \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m \
  --workdir /work \
  --env HOME=/tmp \
  --env BLOOD_STD_STORE=/opt/blood/std-store \
  --entrypoint /opt/blood/blood \
  "$BLOOD_DOCKER_IMAGE" \
  "${BLOOD_BUILD_ARGS[@]}" -o /work/bin/biodome

built="$stage/project/bin/biodome"
[[ -s "$built" ]] || die "container build did not produce a binary at $built"
cp "$built" "$tmp_out"
chmod 755 "$tmp_out"
mv -f "$tmp_out" "$BLOOD_OUT"
trap - EXIT
rm -rf "$stage"
log "Built $BLOOD_OUT"
